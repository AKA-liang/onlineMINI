# PostgreSQL integration tests

`test_postgres_api_only_integration.py` exercises the API-only cooperation flow
against PostgreSQL rather than SQLite or ORM fakes. It is skipped unless
`TEST_DATABASE_URL` is set.

The safety guard only accepts a database whose name starts with
`onlinemini_test_`. Never point the variable at the deployment database. The
fixture runs `alembic upgrade head` against that isolated database and wraps
each test in a transaction that is rolled back.

Example with a disposable Docker container:

```powershell
docker run --rm --name onlinemini-postgres-integration `
  -e POSTGRES_USER=onlinemini_test `
  -e POSTGRES_PASSWORD=onlinemini_test `
  -e POSTGRES_DB=onlinemini_test_component `
  -p 55439:5432 postgres:16-alpine

$env:TEST_DATABASE_URL = `
  'postgresql+asyncpg://onlinemini_test:onlinemini_test@127.0.0.1:55439/onlinemini_test_component'
python -m pytest -m integration tests/test_postgres_api_only_integration.py -q
```

The 2,000-task capacity case is intentionally excluded from ordinary integration
runs. With the same disposable database still available, opt in explicitly:

```powershell
$env:RUN_LOAD_TEST = '1'
python -m pytest -m "integration and load" `
  tests/test_postgres_api_only_integration.py -q
```

It creates 20 activities with the same 100 influencers (2,000 cooperation
tasks), verifies that they collapse to 100 date-window scans and 2,000 scan
consumers, then persists 100 completed and 1,900 not-completed results and
claims all 2,000 callback deliveries in one batch. The surrounding transaction
is rolled back when the test ends.

Without `TEST_DATABASE_URL`, the normal unit suite remains self-contained and
reports these tests as skipped.
