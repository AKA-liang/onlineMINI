#!/usr/bin/env bash
set -Eeuo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.prod.yml)
timestamp="$(date +%Y%m%d-%H%M%S)"
backup_dir="${BACKUP_DIR:-backups/deploy-$timestamp}"

fatal() { echo "FATAL: $*" >&2; exit 1; }

command -v docker >/dev/null 2>&1 || fatal "docker is not installed or not in PATH"
docker compose version >/dev/null 2>&1 || fatal "Docker Compose v2 plugin is unavailable"
[ -f .env ] || fatal ".env is missing; copy .env.production.example to .env and edit it"

set -a
# shellcheck disable=SC1091
. ./.env
set +a

[ "${APP_ENV:-}" = "production" ] || fatal "APP_ENV must be production"
[ -n "${POSTGRES_PASSWORD:-}" ] || fatal "POSTGRES_PASSWORD is empty"
[ "$POSTGRES_PASSWORD" != "onlinemini" ] || fatal "default PostgreSQL password is forbidden"
[ "$POSTGRES_PASSWORD" != "change_me_to_a_long_random_password" ] || fatal "example PostgreSQL password must be changed"
case "${PUBLIC_API_BASE_URL:-}" in https://*) ;; *) fatal "PUBLIC_API_BASE_URL must use https://" ;; esac
case "${OPS_API_BASE_URL:-}" in https://*) ;; *) fatal "OPS_API_BASE_URL must use https://" ;; esac

echo "==> Validating Compose configuration"
"${COMPOSE[@]}" config --quiet

echo "==> Starting PostgreSQL and Redis"
"${COMPOSE[@]}" up -d postgres redis

echo "==> Waiting for PostgreSQL"
ready=false
for _ in $(seq 1 60); do
  if "${COMPOSE[@]}" exec -T postgres sh -c 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"' >/dev/null 2>&1; then
    ready=true
    break
  fi
  sleep 2
done
if [ "$ready" != true ]; then
  "${COMPOSE[@]}" logs --tail=100 postgres >&2 || true
  fatal "PostgreSQL did not become ready"
fi

mkdir -p "$backup_dir"
backup_file="$backup_dir/postgres-before-deploy.sql.gz"
echo "==> Backing up PostgreSQL to $backup_file"
"${COMPOSE[@]}" exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' | gzip -c > "$backup_file"
test -s "$backup_file" || fatal "database backup is empty"

echo "==> Building application image"
"${COMPOSE[@]}" build --pull migrate public-api ops-api worker scheduler

echo "==> Running database migrations"
"${COMPOSE[@]}" run --rm migrate

echo "==> Recreating runtime services"
"${COMPOSE[@]}" up -d --remove-orphans --force-recreate public-api ops-api worker scheduler

echo "==> Waiting for API health checks"
for service in public-api ops-api; do
  healthy=false
  for _ in $(seq 1 60); do
    status="$("${COMPOSE[@]}" ps --format json "$service" 2>/dev/null | grep -o '"Health":"[^"]*"' | head -n1 || true)"
    if [ "$status" = '"Health":"healthy"' ]; then healthy=true; break; fi
    sleep 2
  done
  if [ "$healthy" != true ]; then
    "${COMPOSE[@]}" logs --tail=100 "$service" >&2 || true
    fatal "$service did not become healthy"
  fi
done

"${COMPOSE[@]}" ps
echo "Deployment complete. Backup: $backup_file"
