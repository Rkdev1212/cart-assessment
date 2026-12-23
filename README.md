# Checkout Hold & Return-Risk Service

Django + Django REST Framework + PostgreSQL + scikit-learn service implementing:
- **Part A**: Cart management, 15-minute inventory holds, immutable payment snapshots, idempotent/concurrency-safe order completion, and hold expiry.
- **Part B**: Streaming CSV historical order importer (`import_history`), versioned return-risk `LogisticRegression` training with an AUC activation gate (`train_return_model`), and live prediction logging (`PredictionLog`).

## Environment & Time
- **Python**: 3.12+ (developed and tested on Python `3.12.6`)
- **Database**: PostgreSQL (via Docker Compose or local PostgreSQL 15+)
- **Actual time spent**: ~2.5 hours

## Setup (from a clean clone)

1. Start PostgreSQL:
   ```bash
   docker compose up -d
   ```
   *(If using an older Docker Compose binary, `docker-compose up -d` works identically. The default settings connect to `localhost:5432` with `POSTGRES_DB=shop`, `POSTGRES_USER=shop`, `POSTGRES_PASSWORD=shop`.)*

2. Create a virtual environment and install dependencies:
   ```bash
   python3.12 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

3. Apply migrations (also seeds `lamp` and `bulb` catalog items):
   ```bash
   python manage.py migrate
   ```

4. Import historical orders and train the initial return-risk model:
   ```bash
   python manage.py import_history order_history.csv
   python manage.py train_return_model
   ```

## Running the Dev Server
```bash
python manage.py runserver
```

## Running Tests (against PostgreSQL)
```bash
python manage.py test -v 2
```

## API Summary
- `POST /api/carts/` — create a cart
- `PUT /api/carts/<id>/lines/` — upsert or remove (`qty: 0`) a cart line
- `GET /api/catalog/<sku>` — fetch catalog item & live stock
- `POST /api/payments/begin/` — freeze cart into a 15-minute `PaymentAttempt`
- `POST /api/payments/<attemptId>/complete/` — idempotently complete an attempt from its snapshot
- `POST /api/payments/expire/` — expire pending holds at or before `now` and restore stock
- `GET /api/models/active` — inspect active `ModelVersion`
- `POST /api/predictions/return-risk` — score return probability and log to `PredictionLog`

## AI tools
- **Tools used**: Antigravity (Gemini) for scaffolding the Django project, drafting the `services.py` / `importer.py` / `ml.py` modules, writing the `TransactionTestCase` Postgres test suite, and drafting `DESIGN.md`.
- **Where I disagreed with the output and why**:
  1. Initial test scaffolding suggested Django's `TestCase` for the concurrency test; because `TestCase` wraps each test in an uncommitted transaction, worker threads on separate database connections cannot see the test's `PaymentAttempt` row. Switched to `TransactionTestCase` with explicit `connections.close_all()` around threads and `CatalogItem.objects.update_or_create` in `setUp()`.
  2. When constructing `order_history.csv`, Markdown auto-linking had wrapped email addresses in `[email](mailto:email)` syntax; stripped the Markdown link wrappers so the CSV matches the raw `email` format expected by the validator.
