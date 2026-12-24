# CareLine backend

API and workers for Dosevana CareLine: support chat for the Dosevana portal, with a team inbox and an optional AI assistant.

- **API:** FastAPI (Python 3.10+), async SQLAlchemy 2 on MySQL 8, Alembic migrations
- **Realtime:** WebSocket with one-time tickets, fanned out through Redis pub/sub
- **Background work:** a transactional outbox, plus Celery workers (queues `ai` and `general`) and Celery beat
- **Login:** Dosevana issues short-lived RS256 JWTs, which are checked against its JWKS

The frontend (customer widget and support inbox) is in the [Careline-Frontend](https://github.com/shovon-rs/Careline-Frontend) repository.

## Run locally

Needs Python 3.10+, MySQL 8 and Redis.

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements-dev.txt     # on macOS/Linux: .venv/bin/pip
cp .env.example .env                                  # then set the database and Redis URLs
.venv/Scripts/alembic upgrade head
.venv/Scripts/uvicorn app.main:get_app --factory --port 8000
```

Then open:
- **http://localhost:8000/docs:** the API reference
- **http://localhost:8000/readyz:** a health check that reports the database and Redis

Settings come from environment variables prefixed `CARELINE_` (see `.env.example`).

Before production, set real secrets. The OpenAI provider refuses to start unless `CARELINE_AI_BAA_CONFIRMED=true` is set.

## Workers

```bash
.venv/Scripts/celery -A app.workers.celery_app worker -Q ai,general
.venv/Scripts/celery -A app.workers.celery_app beat
.venv/Scripts/python -m app.workers.outbox_relay
```

By default (`CARELINE_JOB_BACKEND=inprocess`, `CARELINE_RUN_OUTBOX_RELAY_IN_PROCESS=true`) the API runs jobs, the outbox relay and periodic jobs itself, so these are only needed for production.

## Tests

```bash
.venv/Scripts/pytest                     # SQLite + fake Redis + fake Laravel
CARELINE_TEST_DATABASE_URL=mysql+asyncmy://user:pass@127.0.0.1:3307/careline_test .venv/Scripts/pytest
                                         # same tests on a throwaway MySQL (it drops tables!)
.venv/Scripts/ruff check app tests migrations
```

`tests/test_launch.py` holds the pre-launch checks, one test per item.

## Layout

| Path | What it holds |
|---|---|
| `app/core` | Settings, logging, IDs, HMAC signing, rate limits, office hours |
| `app/db` | Models and the session setup |
| `app/modules` | One folder per area: auth, conversations, inbox, realtime, files, knowledge, ai, flags, jobs |
| `app/integrations/laravel` | Signed client for Dosevana's internal API |
| `app/workers` | Celery app and the outbox relay |
| `migrations` | Alembic migrations |
| `tests` | API, realtime and rule tests |
