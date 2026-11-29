# Explaining shiftless: likely questions and answers

**What problem does this solve?**
Schema migrations that work on a dev database and take production down. The SQL is correct; the
locks are the problem. Postgres takes table locks for DDL, and the strongest one (ACCESS
EXCLUSIVE, used by most `ALTER TABLE` forms) blocks even plain `SELECT`s. A migration that holds it
for 10 seconds is a 10-second outage for everything that touches the table.

**What is the lock queue problem?**
Locks are granted in arrival order. Say a long analytics query holds ACCESS SHARE, and an
`ALTER TABLE` arrives wanting ACCESS EXCLUSIVE: the ALTER waits. Now a normal `SELECT` arrives; it
only needs ACCESS SHARE, which is compatible with the analytics query, but it queues *behind the
waiting ALTER*. So a migration that would take 5 ms can stall the table for as long as the slowest
open transaction. The fix is `lock_timeout`: the ALTER gives up after 200 ms, the queue drains, and
it retries with backoff (`shiftless/ddl.py: locked_ddl`).

**What is expand/contract?**
Splitting one breaking change into compatible steps so the old and new app versions both work at
every point:
1. *Expand*: add the new column (nullable, no default, so only the catalog changes) and a
   trigger that fills it on every write from the old app.
2. *Backfill*: fill existing rows in small batches, outside any migration.
3. *Constrain*: add the index CONCURRENTLY; add NOT NULL via a NOT VALID check plus VALIDATE.
4. *Switch*: deploy the app version that reads and writes the new column.
5. *Contract*: drop the old column and the trigger, only after no running version uses them.

**Why is a big UPDATE inside a migration bad?**
It's one transaction: it row-locks every updated row until commit (so concurrent updates of those
patients wait), creates a million dead tuples at once (bloat, vacuum pressure, replica lag), and if
it fails at 90% everything rolls back. In the unsafe migration it is worse still, because it runs
while the ADD COLUMN's ACCESS EXCLUSIVE lock is held, so even reads wait for the whole UPDATE.

**How does the backfill avoid that?**
Keyset pagination over the primary key (`WHERE id > :lo AND id <= :hi`), with no OFFSET, so each
batch is an index range scan; 5,000 rows per short transaction; the checkpoint is written in the
same transaction as the batch, so progress can never be ahead of the data; a pause between batches
that doubles when a batch is slow (it's competing with traffic) and shrinks when batches are fast.
It's resumable: kill it and rerun, and it continues from the checkpoint.

**How does NOT NULL work without a table scan?**
`SET NOT NULL` normally scans every row under ACCESS EXCLUSIVE. Instead: `ADD CONSTRAINT ...
CHECK (col IS NOT NULL) NOT VALID` (brief lock; existing rows aren't checked), then `VALIDATE
CONSTRAINT` (a full scan, but under SHARE UPDATE EXCLUSIVE, which doesn't block reads or writes).
From Postgres 12, `SET NOT NULL` uses the valid check as proof and skips its own scan. Then drop
the now-redundant check.

**Why CREATE INDEX CONCURRENTLY, and what's the catch?**
A normal index build holds a SHARE lock: reads continue, writes wait for the whole build.
CONCURRENTLY builds in several passes without blocking writes. The catches: it can't run inside a
transaction (Alembic: `autocommit_block()`), it's slower, and if it fails it leaves an INVALID
index behind, which still slows writes and which `IF NOT EXISTS` would happily skip. So
`create_index_concurrently()` drops an invalid leftover before building.

**How does the linter work?**
`alembic upgrade --sql` renders each revision to the SQL it would run (offline mode). That SQL is
parsed with pglast, which wraps libpg_query, Postgres's real parser, so the linter sees exactly the
statements Postgres will execute. It walks the statements, tracking transaction state, whether
`lock_timeout` was set, which tables this revision created (new tables are empty, so they're
exempt), and which tables have a validated constraint, and applies 11 rules. Exit status 1 fails CI;
`--format github` puts annotations on the PR.

**Why lint the SQL and not the Python migration file?**
A migration can produce SQL in many ways: `op.add_column`, `op.execute`, helpers, loops. The
rendered SQL is the one representation that covers all of them, and it's what Postgres executes.

**What did the experiment show?**
See `experiments/RESULTS.md`: the same change on a million rows under 300 req/s, unsafe vs safe,
with a long-running report open when the migration starts.

**What would you add for production?**
Run backfills as a job with metrics, and throttle on replica lag as well as batch time. Set
`statement_timeout` on the migration role. Gate deploys on the linter. For very large tables, use
`pg_repack` or a shadow-table tool for rewrites that can't be avoided. Plan for logical replicas
(DDL isn't replicated by logical replication).
