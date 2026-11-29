# shiftless

Zero-downtime Postgres schema changes with Alembic, and the measurements to prove it.

The same change (normalize free-text phone numbers into a new `NOT NULL phone_e164` column and
index `email`) is written two ways and run against a 1,000,000-row table while k6 sends 300 req/s
of live traffic, with a long-running report open when the migration starts:

| | unsafe (one migration) | safe (expand → backfill → constrain) |
|---|---:|---:|
| failed requests (5xx or > 10 s) | **4,767 (17.7%)** | **0** |
| requests slower than 1 s | 3,419 | 0 |
| p99 / max latency | 2,002 / 10,000 ms | 69 / 205 ms |
| longest single lock wait | 12.4 s | 0.2 s |

```
 unsafe ..........XXXXXXXo...........................     . healthy  o slow  X stalled
                  ^^^^^^^                                  ^ migration running (2 s per char)
   safe .............................................
                  ^^^^^^^^^^^
```

Full numbers and method: [experiments/RESULTS.md](experiments/RESULTS.md). Both versions pass on an
empty dev database, which is exactly why the unsafe one ships.

## What's in it

| Piece | What it does |
|---|---|
| `migrations/` | The safe Alembic chain: `0002` expand (nullable column + sync trigger), `0003` `CREATE INDEX CONCURRENTLY`, `0004` NOT NULL via `CHECK … NOT VALID` → `VALIDATE` → `SET NOT NULL`, `0005` contract (drop the old column). |
| `migrations_unsafe/` | The one-shot version: `ADD COLUMN`, `UPDATE` all rows, `SET NOT NULL`, `CREATE INDEX` in one transaction (`alembic -n unsafe …`). |
| `shiftless-lint` | Migration linter: renders each revision with `alembic upgrade --sql`, parses it with **pglast** (Postgres's own parser, via libpg_query), and applies 11 lock/rewrite rules. Fails CI, annotates PRs. On this repo: the unsafe chain gets 2 errors and 3 warnings, the safe chain 0 errors (1 expected warning on the contract step's `DROP COLUMN`). |
| `shiftless/ddl.py` | `locked_ddl()`: DDL with a 200 ms `lock_timeout` and retry/backoff, so an `ALTER` never queues behind a long transaction and stalls everyone behind it. `create_index_concurrently()`: recovers from the INVALID index a failed concurrent build leaves behind. |
| `shiftless-backfill` | Batched backfill outside the migration: keyset pagination, one short transaction per 5,000 rows, checkpointed (resumable), adaptive throttle when batches slow down. |
| `shiftless/app.py` | The patients service the traffic hits (FastAPI + asyncpg). v1 uses `phone` and keeps working through the expand phase, thanks to the trigger; v2 uses `phone_e164`. A 2 s pool timeout turns "database stuck" into fast 503s instead of an unbounded pile-up. |
| `shiftless/lockwatch.py` | Samples `pg_stat_activity` every 100 ms: sessions waiting on locks, longest wait. |
| `experiments/run.py`, `bench/traffic.js` | The experiment: seed, start the app, k6 at a constant arrival rate, open a 10 s analytics transaction at t=15 s, migrate at t=20 s, collect k6 per-request CSV and lock samples, write RESULTS.md. |

## Why the unsafe migration takes the table down

1. `ADD COLUMN` takes an **ACCESS EXCLUSIVE** lock, which blocks even `SELECT`. Because the whole
   migration is one transaction, it keeps that lock until the end.
2. It can't even get the lock at first: a report has the table open. Locks queue in order, so
   every request that arrives after the `ALTER` waits behind it (**the lock queue problem**). One
   slow report plus one fast `ALTER` equals a full stall.
3. `UPDATE patients SET phone_e164 = …` rewrites a million rows while holding the lock.
4. `SET NOT NULL` scans the table to check it, still under the lock.
5. `CREATE INDEX` builds the index, still inside the same transaction.

The app's 20 connections fill up within milliseconds, and requests then fail after the 2 s pool
timeout (or after k6's 10 s timeout).

## How the safe chain avoids each lock

| Step | Lock held, and for how long |
|---|---|
| `0002` `ADD COLUMN phone_e164 text` (nullable, no default) + trigger | ACCESS EXCLUSIVE for milliseconds: catalog only. Behind the report it gives up after 200 ms and retries, so the queue never builds. |
| `shiftless-backfill` | Row locks on 5,000 rows for a few ms per batch; a pause between batches. |
| `0003` `CREATE INDEX CONCURRENTLY` | SHARE UPDATE EXCLUSIVE: reads and writes continue. |
| `0004` `ADD CONSTRAINT … CHECK (…) NOT VALID` | Brief; existing rows aren't checked. |
| `0004` `VALIDATE CONSTRAINT` | Full scan, but under SHARE UPDATE EXCLUSIVE: no blocking. |
| `0004` `SET NOT NULL` | Brief: Postgres 12+ uses the valid CHECK as proof and skips the scan. |
| `0005` `DROP COLUMN phone` | Brief; only after app v2 is deployed everywhere. |

It takes longer (20 s vs 13 s of wall time), but the 20 s are invisible to users.

## Linter rules

| Code | Severity | Catches |
|---|---|---|
| SL001 | error | `CREATE INDEX` without `CONCURRENTLY` on an existing table |
| SL002 | error | `CONCURRENTLY` inside a transaction (Postgres rejects it at runtime) |
| SL003 | error | `SET NOT NULL` without a previously validated CHECK |
| SL004 | error | `ADD COLUMN` with a volatile default (rewrite) or `NOT NULL` without a default |
| SL005 | error | CHECK / FOREIGN KEY added without `NOT VALID` |
| SL006 | error | column type change (rewrite) |
| SL007 | error | column or table rename (breaks the running app) |
| SL008 | warning | `UPDATE`/`DELETE` backfill inside a migration |
| SL009 | warning | DDL without a `lock_timeout` set first |
| SL010 | warning | `DROP COLUMN` (OK only in the contract step) |
| SL011 | error | `UNIQUE`/`PRIMARY KEY` built under lock instead of `USING INDEX` |

Tables created earlier in the same revision are exempt (new, empty, nobody waiting on them).

```console
$ shiftless-lint -n unsafe
migrations_unsafe/versions/0002_normalize_phones.py [0002]
  SL003 error: SET NOT NULL without a validated CHECK
    ALTER TABLE patients ALTER COLUMN phone_e164 SET NOT NULL
    fix: scans the whole table under ACCESS EXCLUSIVE. First ADD CONSTRAINT ... CHECK (col IS NOT NULL) NOT VALID, ...
...
shiftless-lint: 2 migration(s), 2 error(s), 3 warning(s)
```

## Running it

```bash
make install
make up                   # Postgres 16 on :5548
make test                 # 44 tests
make lint-migrations      # what CI runs (.github/workflows/ci.yml, with --format github)
make experiment           # unsafe then safe, 1M rows, ~5 min, needs k6 (brew install k6)
.venv/bin/python experiments/run.py safe --rows 200000 --rate 500   # other sizes / rates
```

## Tests

- `test_lint_rules.py`: every rule, both directions; exemptions; the CLI fails the unsafe chain and passes the safe one
- `test_migrations.py`: the full safe chain and downgrade; 0004 refuses to run before the backfill; the trigger syncs writes during expand; SQL and Python normalisation agree; backfill resumes and is idempotent; **a migration behind a long transaction retries without stalling reads** (reads stay < 0.6 s); an INVALID index is rebuilt
- `test_app.py`: v1 through the expand phase, v2 after contract
- `test_lockwatch.py`: blocked sessions are counted

See [docs/INTERVIEW_NOTES.md](docs/INTERVIEW_NOTES.md) for the concepts behind each step.
