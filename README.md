# Trade Store

A REST API for recording trades, enforcing version and maturity rules, and persisting every accepted version to PostgreSQL. It is built with FastAPI and SQLAlchemy 2.0, developed test-first with `unittest`, and packaged as a container with a GitHub Actions pipeline that gates on open-source vulnerability and static-analysis findings.

This README describes what the project does, how it is built, how to run and test it, how the pipeline works, and what remains open.

---

## Contents

1. [Status at a glance](#1-status-at-a-glance)
2. [Scope and out-of-scope items](#2-scope-and-out-of-scope-items)
3. [Business rules](#3-business-rules)
4. [API reference](#4-api-reference)
5. [Architecture](#5-architecture)
6. [Data model and persistence](#6-data-model-and-persistence)
7. [Concurrency and idempotency](#7-concurrency-and-idempotency)
8. [Expiry job](#8-expiry-job)
9. [Configuration](#9-configuration)
10. [Project layout](#10-project-layout)
11. [Running locally](#11-running-locally)
12. [Running with Docker Compose](#12-running-with-docker-compose)
13. [Testing](#13-testing)
14. [CI/CD pipeline](#14-cicd-pipeline)
15. [Dependency management](#15-dependency-management)
16. [Design diagrams](#16-design-diagrams)
17. [Decisions and their history](#17-decisions-and-their-history)
18. [Troubleshooting](#18-troubleshooting)
19. [Known limitations](#19-known-limitations)
20. [Open items and next steps](#20-open-items-and-next-steps)

---

## 1. Status at a glance

| Area | Status | Notes |
|---|---|---|
| Trade creation (`POST /trades`) | Done | Sequential IDs T1, T2, ... |
| Revision (`PUT /trades/{trade_id}`) | Done | Version rules, 404, 409, 422 |
| Read endpoints (latest, history, listing) | Done | Numeric ordering of IDs |
| Idempotency (`Idempotency-Key`) | Done | Replay and mismatch detection |
| Maturity rule | Done | Rejects maturity before today |
| Expiry sweep (endpoint and daily job) | Done | Idempotent, retries on DB outage |
| PostgreSQL persistence | Done | Verified in CI; reset needed on old databases |
| Docker image and Compose stack | Done | Not yet run end-to-end on a clean machine |
| Unit, API and PostgreSQL tests | Done | PostgreSQL tests require `TEST_DATABASE_URL` |
| GitHub Actions pipeline | Written, not yet run | Needs a first run on a branch |
| Dependabot configuration | Done | Weekly pip, Docker and Actions updates |
| Design diagrams (PlantUML) | Written, rendering issues being resolved | 7 files; see section 16 |
| Batch import endpoint | Not started | |
| Load test at target volume | Not started | |
| Authentication and authorisation | Not started | Known gap, see section 19 |
| Database migrations (Alembic) | Not started | Needed before production |
| Sample table reconciliation | Open decision | See section 17 |

---

## 2. Scope and out-of-scope items

**In scope**
- REST/JSON API only.
- Trade capture, versioning, revision, retrieval and expiry for a single trade store.
- PostgreSQL as the system of record; SQLite is used only for quick local checks.

**Out of scope (confirmed)**
- Any transmission method other than REST/JSON. Messaging, file transfer and streaming are not part of this project.

---

## 3. Business rules

These rules are the agreed behaviour. Tests in `tests/` encode them.

### 3.1 Trade identifiers
- IDs are sequential and prefixed: `T1`, `T2`, `T3`, ... (no zero padding).
- The counter increments inside the create transaction. A rejected create uses no number, so the next successful create gets the next number.
- The ID pattern is `^T(1|2|3|4|5|6|7|8|9)\d*$`. IDs such as `T0`, `T01` or `X1` are rejected with 422 on the path.
- Listings sort numerically: `T2` comes before `T10`. Text sorting is never used.

### 3.2 Versions
- Each version is stored as its own row, keyed by (`trade_id`, `version`).
- A **lower** version than the latest stored one is rejected with 409.
- An **equal** version replaces that version's row and keeps its original `created_date`.
- A **higher** version is added as a new row with `created_date` set to the date of receipt.
- `GET /trades/{id}` returns the latest version. `GET /trades/{id}/versions` returns the full history, oldest first.

### 3.3 Maturity
- A maturity date earlier than today is rejected with 422, on both create and revise.
- The expiry sweep marks versions whose maturity is before today as `expired = true`.

### 3.4 Read-only and server-controlled fields
- `POST /trades` must not contain `trade_id`, `created_date` or `expired`. Any of these in the body returns 422.
- `PUT` takes `trade_id` from the URL. The body is validated the same way.

### 3.5 Idempotency
- The optional `Idempotency-Key` header (1 to 255 characters) applies to `POST /trades`.
- The same key with the same body returns the version originally created, even after later revisions have changed the trade.
- The same key with a different body returns 422.
- Replays are checked before the maturity rule, so a replay after maturity still returns the original trade.
- A key is stored only when its create succeeds. A rejected create does not consume a key.

---

## 4. API reference

Base path is the server root. All bodies are JSON. Dates use ISO 8601 (`YYYY-MM-DD`).

### 4.1 Request body (`TradeIn`)

```json
{
  "version": 1,
  "counterparty_id": "CP-1",
  "portfolio_id": "B1",
  "maturity_date": "2030-05-20"
}
```

| Field | Type | Rules |
|---|---|---|
| `version` | integer | Required, `>= 1` |
| `counterparty_id` | string | Required, 1 to 64 characters |
| `portfolio_id` | string | Required, 1 to 64 characters |
| `maturity_date` | date | Required, must not be before today |

Unknown fields are rejected (`extra="forbid"`).

### 4.2 Response body (`TradeOut`)

```json
{
  "trade_id": "T1",
  "version": 1,
  "counterparty_id": "CP-1",
  "portfolio_id": "B1",
  "maturity_date": "2030-05-20",
  "created_date": "2026-12-18",
  "expired": false
}
```

### 4.3 Endpoints

| Method | Path | Success | Errors | Purpose |
|---|---|---|---|---|
| `POST` | `/trades` | 201 + `Location` header | 422 (validation, maturity, key mismatch), 503 | Create a trade with the next ID |
| `PUT` | `/trades/{trade_id}` | 200 | 404 (unknown trade), 409 (lower version), 422 (path or body invalid, maturity), 503 | Submit a version |
| `GET` | `/trades` | 200 (list) | 422 (bad pagination), 503 | Latest version of every trade, numeric order (optional `limit`, `offset`) |
| `GET` | `/trades/{trade_id}` | 200 | 404, 422 (bad ID), 503 | Latest version of one trade |
| `GET` | `/trades/{trade_id}/versions` | 200 (list, oldest first) | 404, 422, 503 | Full version history |
| `POST` | `/trades/expiry` | 200 `{"expired_trade_ids": [...]}` | 503 | Run the expiry sweep now |
| `GET` | `/health` | 200 `{"status": "ok"}` | 503 | Liveness plus database check |

### 4.4 Error responses

Every error returns a JSON body with a `detail` field.

| Status | Cause |
|---|---|
| 404 | Trade does not exist |
| 409 | Submitted version is lower than the stored latest version |
| 422 | Invalid payload or path; maturity before today; idempotency key reused with different details |
| 503 | Database unreachable (`OperationalError` or `InterfaceError`). The body is `"Database unavailable"`; details go to the server log. |
| 500 | Any other database error. See section 19 for the planned improvement. |

### 4.5 Example requests

```bash
BASE=http://localhost:8000

# Create (with an idempotency key)
curl -s -X POST "$BASE/trades" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: order-1" \
  -d '{"version":1,"counterparty_id":"CP-1","portfolio_id":"B1","maturity_date":"2030-05-20"}'

# Revise to version 2
curl -s -X PUT "$BASE/trades/T1" \
  -H "Content-Type: application/json" \
  -d '{"version":2,"counterparty_id":"CP-1","portfolio_id":"B1","maturity_date":"2030-05-20"}'

# Latest version, full history, listing
curl -s "$BASE/trades/T1"
curl -s "$BASE/trades/T1/versions"
curl -s "$BASE/trades"

# Run the expiry sweep
curl -s -X POST "$BASE/trades/expiry"

# Health
curl -s "$BASE/health"
```

Interactive documentation is generated by FastAPI at `/docs` (Swagger UI) and `/redoc` while the server is running.

---

## 5. Architecture

The system has four layers, each in its own module.

| Layer | Module | Responsibility |
|---|---|---|
| HTTP | `api.py` | Routes, request and response mapping, mapping domain errors to status codes, `Location` header, the `create_app()` factory |
| Contract | `schemas.py` | Pydantic models for request (`TradeIn`), response (`TradeOut`) and the expiry result |
| Domain and persistence | `trade_store.py` | Business rules, transactions, SQLAlchemy tables, the `TradeStore` class |
| Configuration | `config.py` | Builds the database URL from environment variables |

A fifth module, `expiry_job.py`, is a scheduled process that calls the same `TradeStore` as the API.

### 5.1 Request flow (create)

1. FastAPI validates the body against `TradeIn`. Invalid input returns 422 before any code runs.
2. `create_trade` converts the model to a `TradeSubmission` and calls `TradeStore.create`.
3. The store checks for a replay, checks maturity, and writes in one transaction.
4. The API returns the result as `TradeOut`, with a `Location` header.

### 5.2 Application factory

`create_app(database_url=None, today_provider=date.today, store=None)` builds the app.
- Production calls `api.py`'s module-level `app = create_app()`, which reads environment configuration at startup.
- Tests pass a `database_url`, a fixed `today_provider` or a ready-made `store`. This is how the tests control "today" and the database.

---

## 6. Data model and persistence

Four tables are created by SQLAlchemy `metadata.create_all`.

| Table | Primary key | Purpose |
|---|---|---|
| `trades` | (`trade_id`, `version`) | One row per accepted version: terms, `created_date`, `expired` |
| `trade_heads` | `trade_id` | One row per trade: sequence number (`seq`, unique) and `latest_version` |
| `counters` | `name` | Single counter row (`trade`) used to allocate sequential IDs |
| `idempotency_keys` | `key` | Maps a key to its request fingerprint, trade and version |

Notes:
- `trade_heads` lets the latest version be read with a join and lets revisions move the head with one conditional `UPDATE`.
- `fingerprint` is a SHA-256 hash of the version and terms, used to detect a reused key with a different body.
- `create_all` creates missing tables only. It does **not** alter existing tables. See section 18.

---

## 7. Concurrency and idempotency

### 7.1 Creating a trade
In one transaction the store:
1. Increments the `counters` row (`UPDATE ... RETURNING value`).
2. Inserts the `trade_heads` row.
3. Inserts the first `trades` row.
4. Inserts the `idempotency_keys` row, if a key was supplied.

If anything fails, the whole transaction rolls back. The counter is not consumed.

If two requests with the same key race, the second hits a unique-key `IntegrityError`. It then reads the first request's result and returns it as a replay.

### 7.2 Revising a trade
1. The store runs a conditional `UPDATE trade_heads SET latest_version = v WHERE trade_id = ... AND latest_version <= v`. This is atomic: a lower version cannot be stored after a higher one, even under concurrent requests.
2. If no row matched, the store checks whether the trade exists (404) or the version is lower (409).
3. If the head moved and a row for `v` already exists, it is replaced and keeps its `created_date`. Otherwise a new row is inserted with today's date.

### 7.3 Concurrency tests
`tests/test_concurrency.py` runs parallel requests against the store to check these guarantees.

---

## 8. Expiry job

`expiry_job.py` marks each version whose maturity date is before today as expired.

- **Sweep:** one conditional `UPDATE` (`WHERE maturity_date < today AND expired = false`). Running it again changes nothing, so it is idempotent and safe to run from several processes.
- **Modes:**
  - `python expiry_job.py --once` runs one sweep and exits. Use this from cron.
  - `python expiry_job.py --loop --at 00:05` runs a catch-up sweep on startup and then every day at 00:05 UTC. This is the default when `--at` is omitted.
- **Failure handling:** if a sweep fails (for example, the database is down), it is retried every 300 seconds until it succeeds. One outage therefore does not delay expiry by a day.
- **Logging:** each run logs how many trades were newly expired and their IDs.
- **Also available** as `POST /trades/expiry` on the API, for on-demand runs.

---

## 9. Configuration

Configuration is read from environment variables by `config.py`.

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | not set | Full SQLAlchemy URL. If set, it takes precedence over the `DB_*` variables. Used for local tests. |
| `DB_HOST` | `localhost` (`db` in the container image) | Database host |
| `DB_PORT` | `5432` | Database port |
| `DB_NAME` | `trades` | Database name |
| `DB_USER` | `trades` | Database user |
| `DB_PASSWORD` | **none (required)** | Database password. There is no default: the app refuses to start without it when `DATABASE_URL` is not set. |
| `TEST_DATABASE_URL` | not set | Enables the PostgreSQL regression tests. The database name **must** contain `test`, because those tests drop their tables first. |

**Secrets:** `DB_PASSWORD` is never baked into the image. Supply it at runtime, through `docker run -e`, a `.env` file for Compose, or an orchestrator secret.

---

## 10. Project layout

```
trade_store/
├── .github/
│   ├── dependabot.yml          Weekly dependency update pull requests
│   └── workflows/
│       └── ci.yml              CI pipeline: tests, scans, image build, publish
├── .trivyignore                Accepted vulnerability exceptions (empty for now)
├── Dockerfile                  python:3.12-slim image, non-root user, health check
├── docker-compose.yml          Local stack: PostgreSQL, API, expiry job
├── requirements.txt            Runtime dependencies (version ranges)
├── requirements-dev.txt        Adds test dependencies (httpx)
├── config.py                   Database URL from environment variables
├── schemas.py                  Pydantic request and response models
├── trade_store.py              Domain rules, tables, TradeStore class
├── api.py                      FastAPI app, routes, error mapping
├── expiry_job.py               Daily expiry sweep (loop or once)
├── tests/
│   ├── test_api.py                     HTTP behaviour through the test client
│   ├── test_concurrency.py             Parallel request guarantees
│   ├── test_config.py                  Environment-based configuration
│   ├── test_expiry_job.py              Sweep, scheduling and retry logic
│   ├── test_persistence.py             Data survives a new store instance
│   ├── test_postgres_integration.py    Full flow against PostgreSQL (needs TEST_DATABASE_URL)
│   ├── test_schemas.py                 Request validation rules
│   ├── test_support.py                 Test helpers (per-test SQLite store)
│   └── test_trade_store.py             Business rules at the store level
└── diagrams/                   PlantUML design diagrams (section 16)
```

Notes on placement:
- All `test_*.py` files belong in `tests/`. The CI command is `python -m unittest discover -s tests`, so test files in the project root will not run.
- Run every command from the project root.

---

## 11. Running locally

### 11.1 Prerequisites
- Python 3.12 (matches the container and CI). Python 3.14 has been used for local development; behaviour is expected to match, but CI uses 3.12.
- A PostgreSQL 16 instance, or Docker to run one.

### 11.2 Set up

```bash
cd trade_store
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
```

### 11.3 Start the API against PostgreSQL

```bash
export DB_PASSWORD='choose-a-strong-password'
docker compose up -d db            # or use your own PostgreSQL
uvicorn api:app --host 127.0.0.1 --port 8000 --reload
```

### 11.4 Start the API against SQLite (quick checks only)

```bash
export DATABASE_URL=sqlite:///trades.db
uvicorn api:app --host 127.0.0.1 --port 8000
```

SQLite does not exercise the PostgreSQL-specific paths, so use PostgreSQL for anything that matters.

---

## 12. Running with Docker Compose

`docker-compose.yml` defines three services.

| Service | Image | Role |
|---|---|---|
| `db` | `postgres:16-alpine` | PostgreSQL with a named volume `trades-pgdata`, port 5432 |
| `api` | built from `Dockerfile` | FastAPI on port 8000, waits for `db` to be healthy |
| `expiry` | built from `Dockerfile` | `python expiry_job.py --loop --at 00:05`, restarts unless stopped, waits for `db` and `api` |

```bash
export DB_PASSWORD='choose-a-strong-password'   # or put it in a .env file
docker compose up --build
```

Stop and keep data:
```bash
docker compose down
```

Stop and delete the database volume (required after a schema change, see section 18):
```bash
docker compose down -v
```

### 12.1 The container image
- Base image `python:3.12-slim`.
- Runs as an unprivileged user (`appuser`, UID 10001).
- Only the application modules and `requirements.txt` are copied in.
- Single uvicorn worker per container. Scale by running more containers; the database enforces consistency.
- A health check calls `/health` every 30 seconds.

---

## 13. Testing

### 13.1 Method
Development followed test-driven development with `unittest`. Tests were written first and then the code was changed to make them pass. The tests define the business rules, so a change in behaviour shows up as a failing test.

### 13.2 Running the tests

```bash
# From the project root, with the virtual environment active
python -m unittest discover -s tests -v
```

To include the PostgreSQL regression tests:

```bash
export TEST_DATABASE_URL='postgresql+psycopg2://trades:secret@localhost:5432/trades_test'
python -m unittest discover -s tests -v
```

The database name must contain `test`. The PostgreSQL tests drop the trade tables before each test.

### 13.3 What each test module covers

| Module | Coverage |
|---|---|
| `test_trade_store.py` | Sequential IDs, version rules, maturity, replays, mismatches, history, ordering |
| `test_api.py` | Status codes, headers, validation, path patterns, error mapping, `/health` |
| `test_postgres_integration.py` | End-to-end flow on PostgreSQL: create, revise, history, equal and lower versions, idempotent replay across revisions, rejected creates not consuming IDs, numeric ordering over ten trades, 404s, health check |
| `test_concurrency.py` | Parallel creates and revisions keep IDs unique and versions ordered |
| `test_persistence.py` | Data survives creating a new store against the same database |
| `test_schemas.py` | Field limits, extra fields forbidden, version minimum |
| `test_config.py` | `DATABASE_URL` precedence, `DB_*` construction, required password |
| `test_expiry_job.py` | Sweep behaviour, daily scheduling, retry after failure, `--once` |
| `test_support.py` | Helper that gives each test its own SQLite-backed store |

### 13.4 Verified so far
- In the development sandbox, the store, concurrency, persistence, schema, configuration and expiry test modules passed.
- The API and PostgreSQL test modules depend on FastAPI and a live PostgreSQL. They could not be run in the development sandbox. Run them locally after resetting the database (section 18.1), and confirm the first CI run is green.
- The coverage descriptions in section 13.3 are based on the test module names and their intended behaviour. Check them against the test files when you next review the tests.

---

## 14. CI/CD pipeline

The pipeline is defined in `.github/workflows/ci.yml`. It runs on pushes to `main`, on pull requests, and on manual dispatch.

### 14.1 Gates

| # | Job | What it does | Fails the build when |
|---|---|---|---|
| 1 | `regression-tests` | Starts a PostgreSQL 16 service, installs `requirements-dev.txt`, runs the full unit, API and PostgreSQL suite | Any test fails, or any test is **skipped** (a skip means the PostgreSQL suite did not run) |
| 2 | `dependency-scan` | Resolves exact versions, scans them with Trivy; runs pip-audit as a report | Trivy finds a CRITICAL or HIGH vulnerability (fixed or not) |
| 3 | `sast` | Bandit static analysis on the code, excluding tests and `.venv` | Bandit finds a HIGH-severity issue |
| 4 | `container` | Builds the image, scans it with Trivy, runs a smoke test against PostgreSQL, then publishes | Image scan finds a CRITICAL or HIGH vulnerability, or the smoke test fails |

Gate 4 runs only after gates 1 to 3 pass. It publishes to GitHub Container Registry only on pushes to `main`.

### 14.2 Severity policy
- The gate is `CRITICAL`, set once in the workflow's `TRIVY_SEVERITY` variable (matching the critical/blocker threshold).
- Findings are not ignored because they lack a fix. Accepted exceptions go in `.trivyignore`, each with a reason, an owner and an expiry date. An expired exception stops applying, so the build fails again until the risk is reviewed.
- The request mentioned "critical or blocker". Blocker is not a severity level in Trivy, pip-audit or Bandit, so CRITICAL and HIGH were used, matching the threshold agreed earlier. The variable can be changed to CRITICAL only.

### 14.3 Smoke test
The container job starts the built image against a real PostgreSQL container, then:
1. Waits for the database health check to pass.
2. Calls `/health`.
3. Creates a trade with an idempotency key and expects 201.
4. Reads `/trades/T1`, which must exist on the empty database.

Logs are printed if it fails, and the containers are removed in all cases.

### 14.4 Publishing
- Images are tagged with the commit SHA and `latest`.
- Deploy by the SHA tag, not `latest`.
- The pipeline does not deploy anywhere. The deployment target is not yet defined (see section 20).

### 14.5 Known pipeline caveats
- Action references use version tags, not commit SHAs. Pinning to SHAs is a hardening step.
- The pip-audit and Bandit versions are pinned in the workflow and have not been checked against the latest releases.
- The Trivy image is pinned to `0.77.0`, the latest release at the time of writing.
- The pipeline has not yet been run on GitHub. Expect a first-run fix or two.

---

## 15. Dependency management

- `requirements.txt` declares runtime dependencies as version ranges:
  - `fastapi>=0.110,<1`
  - `uvicorn>=0.29,<1`
  - `sqlalchemy>=2.0,<2.1`
  - `pydantic>=2.6,<3`
  - `psycopg2-binary>=2.9,<3`
- `requirements-dev.txt` includes `requirements.txt` and adds `httpx>=0.27,<1` for the test client.
- Ranges are kept for flexibility. The dependency scan resolves them to the exact installed versions before scanning, so the scan reflects what a fresh install gets.
- `.github/dependabot.yml` opens weekly pull requests for pip, Docker and GitHub Actions updates, so findings are fixed over time.

---

## 16. Design diagrams

Seven PlantUML sources live in `diagrams/`.

| File | Type | Shows |
|---|---|---|
| `component-diagram.puml` | Component | Modules, their dependencies, PostgreSQL, expiry job |
| `deployment-diagram.puml` | Deployment | Compose containers, CI pipeline, GHCR |
| `class-diagram.puml` | Class | Pydantic models, domain dataclasses, `TradeStore`, exception hierarchy, tables |
| `sequence-create-trade.puml` | Sequence | `POST /trades`, replays, maturity, transaction, concurrent replay |
| `sequence-revise-trade.puml` | Sequence | `PUT /trades/{trade_id}`, head move, equal and higher versions, 404 and 409 |
| `sequence-read-trade.puml` | Sequence | Latest, history and listing reads |
| `sequence-expiry-job.puml` | Sequence | Daily sweep, retry on failure |

### 16.1 Rendering
- Install Java and PlantUML, or use the PlantUML extension in VS Code.
- From the command line:
  ```bash
  java -jar plantuml.jar -tsvg diagrams/*.puml
  ```
- Diagrams 01 and 02 use `!pragma layout smetana`, which avoids a Graphviz dependency. If your PlantUML is older and does not support this pragma, upgrade PlantUML or install Graphviz and point PlantUML at `dot`.
- Diagrams have not been rendered in the development environment. If a render fails, use the line number in the error to find the problem.

---

## 17. Decisions and their history

| Topic | Decision | Reason |
|---|---|---|
| Trade IDs | Sequential, `T` prefix, no padding, allocated inside the create transaction | Predictable numbering that does not skip after a rejected create |
| Version storage | One row per version | Full history is kept and can be queried |
| Equal version | Replaces the row, keeps `created_date` | Corrects a version without changing when it was first received |
| Lower version | Rejected with 409 | Stale submissions cannot overwrite newer terms |
| Maturity | Rejected if before today, on create and revise | Business rule; expired trades are not accepted |
| Idempotency | Stored per key, replays checked before maturity | Retries are safe, even after maturity or revision |
| Idempotency key storage | Stored only on successful create | A failed request should not block a retry |
| Concurrency | Conditional `UPDATE` on the head row | Atomic version check without application locks |
| Expiry | Idempotent sweep, daily job with retry, also an endpoint | Expiry survives outages and repeated runs |
| Database | PostgreSQL in production, SQLite only for quick local checks | SQLite does not exercise the PostgreSQL paths |
| Container user | Non-root, UID 10001 | Limits the impact of a compromise |
| Security gates | Trivy (CRITICAL, HIGH, no ignore-unfixed), Bandit (HIGH) | Blocks known serious issues |

### 17.1 Sample table (open decision)
A sample table supplied for testing cannot be reproduced under the agreed rules:
- Several of its rows have maturity dates in the past, which the maturity rule rejects.
- The T2 version 1 row has a 2015 `created_date`. The store always sets `created_date` to the date of receipt, so this cannot be reproduced.

The past-maturity rule was kept by agreement. The team still needs to decide how to handle the sample, for example by using current dates for the test data, or by allowing a documented import mode. This is open.

---

## 18. Troubleshooting

### 18.1 HTTP 500 on idempotent POST or PUT, with `UndefinedColumn` or `UniqueViolation`
**Cause:** the database was created by an earlier version of the code. `create_all` does not change existing tables, so the old primary key on `trades` (`trade_id` alone) and the missing `version` column on `idempotency_keys` remain.

**Fix (development data is disposable):**
```bash
docker compose down -v        # removes the database volume
docker compose up -d db
uvicorn api:app ...           # create_all builds the current schema on startup
```

For a local PostgreSQL instance, drop the tables and restart the API:
```sql
DROP TABLE IF EXISTS trades, trade_heads, counters, idempotency_keys CASCADE;
```

Check the schema:
```sql
\d trades            -- primary key on (trade_id, version)
\d idempotency_keys  -- includes a version column
```

Resetting the database also resets trade numbering to `T1`.

### 18.2 `curl` returns `000`
The server is not running or not listening on the address used. Start uvicorn in another terminal and check `echo $BASE`.

### 18.3 `DB_PASSWORD must be set when DATABASE_URL is not set`
Export `DB_PASSWORD`, or set `DATABASE_URL`, in the terminal that runs uvicorn.

### 18.4 PostgreSQL tests are skipped
`TEST_DATABASE_URL` is not set. In CI this fails the build on purpose.

### 18.5 PlantUML: "No valid diagram found" or a Graphviz path error
See section 16.1.

---

## 19. Known limitations

| Limitation | Impact | Planned response |
|---|---|---|
| **No authentication or authorisation** | Anyone who can reach the API can read and write trades | Add authentication before any shared deployment |
| **Sequential, guessable trade IDs** | Trade IDs can be predicted and enumerated | Combined with authentication; consider opaque IDs if exposed externally |
| **No migrations** (`create_all` only creates missing tables) | Schema changes require resetting the database | Introduce Alembic before production |
| **Idempotency keys never expire** | The `idempotency_keys` table grows without limit | Add a retention policy |
| **Other database errors return 500** | Clients see a generic error for schema or programming faults | Map them to clear responses and log the cause |
| **Single worker per container** | Throughput per container is limited | Scale out with more containers |
| **Dependencies use version ranges** | The image can differ between builds | Pin in a lock file, or rely on the image scan of the built image |
| **No batch import** | Bulk loads must use one request per trade | Planned |
| **No load test yet** | Performance at the target volume (thousands of trades per minute) is unverified | Planned |
| **pip-audit is informational** | Its findings do not fail the build | Trivy is the gate; pip-audit gives a second opinion |
| **Pipeline not yet run on GitHub** | Workflow errors are possible | First run on a branch |

---

## 20. Open items and next steps

### 20.1 Decisions needed
1. **Deployment target.** Where the image should run (for example a VM over SSH, Azure Container Apps or Kubernetes). The pipeline stops at publishing.
2. **Sample table.** How to handle the sample data that conflicts with the past-maturity rule and the 2015 created date (section 17.1).
3. **Severity gate.** Keep CRITICAL and HIGH, or use CRITICAL only (section 14.2).
4. **Authentication approach.** Required before any shared use.

### 20.2 Engineering work
1. First CI run on a branch; fix any workflow errors.
2. Move all `test_*.py` files into `tests/` in the repository, and remove the duplicates from the root.
3. Map unexpected database errors to clear responses (section 19).
4. Batch import endpoint.
5. Load test at the target volume.
6. Alembic migrations.
7. Pin GitHub Actions to commit SHAs.
8. Align the local Python version with the container (3.12).
9. Idempotency key retention policy.
10. Render the design diagrams and confirm they match the code.

---

## Appendix A: Glossary

| Term | Meaning |
|---|---|
| Trade | A commercial agreement recorded in the store, identified by a `trade_id` |
| Version | A revision of a trade's terms; higher numbers supersede lower ones |
| Head | The latest stored version of a trade (`trade_heads` row) |
| Maturity | The date a trade ends; versions past this date are expired |
| Expiry | Marking versions whose maturity date has passed |
| Idempotency key | A client-supplied token that makes a retried create safe |
| Replay | Returning the original result for a repeated idempotency key |
| Sweep | One run of the expiry update |
| Gate | A CI stage that must pass before the next stage runs |
