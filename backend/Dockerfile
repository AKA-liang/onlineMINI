FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN addgroup --system app && adduser --system --ingroup app app
WORKDIR /app

COPY pyproject.toml ./
RUN python -c "import subprocess, sys, tomllib; dependencies=tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']; subprocess.check_call([sys.executable, '-m', 'pip', 'install', '--no-cache-dir', '--retries', '10', '--timeout', '120', *dependencies])"
COPY . .
# The service runs from /app, so installing the local wheel is unnecessary and
# would make an otherwise reproducible rebuild depend on downloading the PEP517
# build backend again. Runtime dependencies were pinned and installed above.
RUN python -m compileall -q app
RUN chown -R app:app /app
USER app

EXPOSE 8000 8001
CMD ["uvicorn", "app.public_main:app", "--host", "0.0.0.0", "--port", "8000"]
