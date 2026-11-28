"""Run the same schema change two ways under identical live traffic and measure the damage.

  python experiments/run.py unsafe|safe|both [--rows 1000000] [--rate 300]

Timeline of one run (seconds from the start of traffic):
   0   k6 starts: RATE req/s, 70% reads / 20% updates / 10% inserts, against a seeded table
  15   an "analytics" transaction reads patients and stays open for 10 s (it holds ACCESS SHARE)
  20   the migration starts
         unsafe: alembic -n unsafe upgrade head    (one revision does everything)
         safe:   alembic upgrade 0002 -> shiftless-backfill -> alembic upgrade 0004
  ...  traffic continues until DURATION; lock waits are sampled every 100 ms throughout

Results go to experiments/results/<mode>.json and experiments/RESULTS.md.
"""

import argparse
import csv
import json
import os
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

import httpx
import psycopg

from shiftless.lockwatch import LockWatch

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "experiments" / "results"
RAW = RESULTS / "raw"
ADMIN_DSN = "postgresql://shiftless:shiftless@localhost:5548/shiftless"
DB = "shiftless_exp"
DSN = f"postgresql://shiftless:shiftless@localhost:5548/{DB}"
URL = f"postgresql+psycopg://shiftless:shiftless@localhost:5548/{DB}"
APP_PORT = 8091
ANALYTICS_AT, ANALYTICS_HOLD_S, MIGRATION_AT = 15, 10, 20
SLOW_MS, STALL_MS = 250, 1000

SEED = """
INSERT INTO patients (mrn, full_name, phone, email)
SELECT 'MRN' || g,
       'Patient ' || g,
       CASE WHEN g %% 2 = 0 THEN '98' || lpad((g %% 100000000)::text, 8, '0')
            ELSE '+91-98' || lpad((g %% 1000)::text, 3, '0') || '-' || lpad((g %% 100000)::text, 5, '0') END,
       'p' || g || '@example.com'
FROM generate_series(1, %(rows)s) g
"""


def env() -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": str(ROOT), "SHIFTLESS_DATABASE_URL": URL}


def sh(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=ROOT, env=env(), check=check, capture_output=True, text=True)


def prepare(rows: int, section: str) -> None:
    with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {DB}")
    sh(".venv/bin/alembic", "-n", section, "upgrade", "0001")
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(SEED, {"rows": rows})
        conn.execute("VACUUM ANALYZE patients")


def start_app() -> subprocess.Popen:
    app = subprocess.Popen(
        [
            ".venv/bin/uvicorn",
            "shiftless.app:app",
            "--port",
            str(APP_PORT),
            "--no-access-log",
            "--log-level",
            "warning",
        ],
        cwd=ROOT,
        env=env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(100):
        try:
            if httpx.get(f"http://localhost:{APP_PORT}/healthz", timeout=1).status_code == 200:
                return app
        except httpx.HTTPError:
            time.sleep(0.1)
    app.kill()
    raise RuntimeError("app did not start")


def analytics_transaction() -> None:
    """A long report: reads the table, then keeps its transaction (and ACCESS SHARE lock) open."""
    with psycopg.connect(DSN) as conn:
        conn.execute("SELECT count(*), avg(length(full_name)) FROM patients").fetchone()
        conn.execute("SELECT pg_sleep(%s)", (ANALYTICS_HOLD_S,))
        conn.commit()


def migrate(mode: str) -> list[tuple[str, float]]:
    steps = (
        [("alembic -n unsafe upgrade head", [".venv/bin/alembic", "-n", "unsafe", "upgrade", "head"])]
        if mode == "unsafe"
        else [
            ("alembic upgrade 0002 (expand)", [".venv/bin/alembic", "upgrade", "0002"]),
            ("shiftless-backfill phone_e164", [sys.executable, "-m", "shiftless.backfill", "phone_e164"]),
            ("alembic upgrade 0004 (index + NOT NULL)", [".venv/bin/alembic", "upgrade", "0004"]),
        ]
    )
    timings = []
    for label, cmd in steps:
        t0 = time.monotonic()
        result = sh(*cmd, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"{label} failed:\n{result.stderr[-2000:]}")
        timings.append((label, time.monotonic() - t0))
    return timings


def per_second(csv_path: Path, t0: float) -> dict[int, dict]:
    buckets: dict[int, dict] = defaultdict(lambda: {"n": 0, "failed": 0, "max_ms": 0.0, "durations": []})
    with csv_path.open() as f:
        for row in csv.DictReader(f):
            sec = int(float(row["timestamp"]) - t0)
            if row["metric_name"] == "http_req_duration":
                b = buckets[sec]
                ms = float(row["metric_value"])
                b["n"] += 1
                b["max_ms"] = max(b["max_ms"], ms)
                b["durations"].append(ms)
            elif row["metric_name"] == "http_req_failed" and row["metric_value"] == "1":
                buckets[sec]["failed"] += 1
    return buckets


def timeline(buckets: dict[int, dict], seconds: int, step: int = 2) -> str:
    """One character per `step` seconds: . healthy, o slow (p99 > 250 ms), X stalled/failing."""
    chars = []
    for start in range(0, seconds, step):
        window = [buckets[s] for s in range(start, start + step) if s in buckets]
        durations = sorted(d for b in window for d in b["durations"])
        failed = sum(b["failed"] for b in window)
        p99 = durations[int(len(durations) * 0.99) - 1] if durations else 0
        worst = max((b["max_ms"] for b in window), default=0)
        chars.append("X" if failed or worst > STALL_MS or not durations else "o" if p99 > SLOW_MS else ".")
    return "".join(chars)


def run(mode: str, rows: int, rate: int, duration: int) -> dict:
    print(f"[{mode}] seeding {rows:,} patients")
    prepare(rows, "unsafe" if mode == "unsafe" else "alembic")
    RAW.mkdir(parents=True, exist_ok=True)
    csv_path, summary_path = RAW / f"{mode}.csv", RAW / f"{mode}-summary.json"
    app = start_app()
    try:
        with LockWatch(DSN) as watch:
            t0 = time.time()
            k6 = subprocess.Popen(
                [
                    "k6",
                    "run",
                    "--quiet",
                    "--out",
                    f"csv={csv_path}",
                    "-e",
                    f"RATE={rate}",
                    "-e",
                    f"DURATION={duration}s",
                    "-e",
                    f"PATIENTS={rows}",
                    "-e",
                    f"OUT={summary_path}",
                    "bench/traffic.js",
                ],
                cwd=ROOT,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(ANALYTICS_AT)
            analytics = threading.Thread(target=analytics_transaction, daemon=True)
            analytics.start()
            time.sleep(MIGRATION_AT - ANALYTICS_AT)
            print(f"[{mode}] migrating under load")
            m0 = time.time()
            steps = migrate(mode)
            m1 = time.time()
            k6.wait()
            analytics.join(30)
    finally:
        app.terminate()
        app.wait(10)

    metrics = json.loads(summary_path.read_text())["metrics"]
    dur = metrics["http_req_duration"]["values"]
    buckets = per_second(csv_path, t0)
    durations = [d for b in buckets.values() for d in b["durations"]]
    result = {
        "mode": mode,
        "rows": rows,
        "rate": rate,
        "duration_s": duration,
        "requests": int(metrics["http_reqs"]["values"]["count"]),
        "failed": int(metrics["http_req_failed"]["values"]["passes"]),
        "dropped": int(metrics.get("dropped_iterations", {}).get("values", {}).get("count", 0)),
        "p50_ms": dur["med"],
        "p99_ms": dur["p(99)"],
        "max_ms": dur["max"],
        "over_1s": sum(d > STALL_MS for d in durations),
        "max_sessions_waiting_on_locks": watch.max_waiting,
        "longest_lock_wait_s": watch.longest_wait_s,
        "seconds_with_lock_waits": round(watch.blocked_seconds, 1),
        "migration_s": round(m1 - m0, 1),
        "migration_window": [int(m0 - t0), int(m1 - t0)],
        "steps": [(label, round(s, 1)) for label, s in steps],
        "timeline": timeline(buckets, duration),
    }
    (RESULTS / f"{mode}.json").write_text(json.dumps(result, indent=2))
    print(json.dumps({k: v for k, v in result.items() if k != "steps"}, indent=2))
    return result


def write_report() -> None:
    runs = {
        m: json.loads((RESULTS / f"{m}.json").read_text())
        for m in ("unsafe", "safe")
        if (RESULTS / f"{m}.json").exists()
    }
    if not runs:
        return
    any_run = next(iter(runs.values()))
    rows = [
        ("requests sent", lambda r: f"{r['requests']:,}"),
        (
            "failed (5xx, timeouts > 10 s)",
            lambda r: f"{r['failed']:,} ({r['failed'] / max(r['requests'], 1):.1%})",
        ),
        ("not sent: k6 ran out of VUs (600)", lambda r: f"{r['dropped']:,}"),
        ("requests slower than 1 s", lambda r: f"{r['over_1s']:,}"),
        (
            "p50 / p99 / max latency",
            lambda r: f"{r['p50_ms']:.0f} / {r['p99_ms']:,.0f} / {r['max_ms']:,.0f} ms",
        ),
        ("max sessions waiting on a lock", lambda r: f"{r['max_sessions_waiting_on_locks']}"),
        ("longest single lock wait", lambda r: f"{r['longest_lock_wait_s']:.1f} s"),
        ("seconds with any lock wait", lambda r: f"{r['seconds_with_lock_waits']} s"),
        ("migration wall time", lambda r: f"{r['migration_s']} s"),
    ]
    modes = [m for m in ("unsafe", "safe") if m in runs]
    lines = [
        "# Experiment results",
        "",
        f"Same schema change (normalize phone numbers into a new NOT NULL `phone_e164` column, and index `email`) "
        f"on {any_run['rows']:,} patients, under {any_run['rate']} req/s for {any_run['duration_s']} s "
        "(70% reads, 20% updates, 10% inserts). At t=15 s an analytics transaction opens and holds "
        f"its lock for {ANALYTICS_HOLD_S} s; at t=20 s the migration starts. Generated by "
        "`experiments/run.py`; single laptop, Postgres 16 in Docker.",
        "",
        "| | " + " | ".join(modes) + " |",
        "|---|" + "---:|" * len(modes),
        *[f"| {label} | " + " | ".join(fn(runs[m]) for m in modes) + " |" for label, fn in rows],
        "",
        "## Timeline",
        "",
        "One character per 2 s of traffic: `.` healthy, `o` slow (p99 > 250 ms), `X` stalled (a request "
        "over 1 s, a failure, or no completions at all). `^` marks the migration window.",
        "",
        "```",
    ]
    for m in modes:
        r = runs[m]
        start, end = (x // 2 for x in r["migration_window"])
        lines += [f"{m:>7} {r['timeline']}", " " * 8 + " " * start + "^" * max(end - start + 1, 1)]
    lines += ["```", ""]
    for m in modes:
        lines += [f"**{m} steps:** " + "; ".join(f"`{label}` {s} s" for label, s in runs[m]["steps"]), ""]
    (ROOT / "experiments" / "RESULTS.md").write_text("\n".join(lines))
    print(f"wrote {ROOT / 'experiments' / 'RESULTS.md'}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["unsafe", "safe", "both", "report"])
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--rate", type=int, default=300)
    parser.add_argument("--duration", type=int, default=90)
    args = parser.parse_args()
    for mode in ["unsafe", "safe"] if args.mode == "both" else [] if args.mode == "report" else [args.mode]:
        run(mode, args.rows, args.rate, args.duration)
    write_report()


if __name__ == "__main__":
    main()
