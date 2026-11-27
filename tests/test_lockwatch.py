import threading
import time

import psycopg

from shiftless.lockwatch import LockWatch


def test_counts_sessions_blocked_behind_a_lock(db):
    holder = psycopg.connect(db)
    holder.execute("LOCK TABLE patients IN ACCESS EXCLUSIVE MODE")

    def blocked_read():
        with psycopg.connect(db) as conn:
            conn.execute("SELECT count(*) FROM patients").fetchone()

    with LockWatch(db, interval_s=0.05) as watch:
        readers = [threading.Thread(target=blocked_read) for _ in range(3)]
        for r in readers:
            r.start()
        time.sleep(0.6)
        holder.rollback()
        for r in readers:
            r.join(5)
        time.sleep(0.1)
    holder.close()
    assert watch.max_waiting == 3
    assert watch.longest_wait_s >= 0.4
    assert watch.blocked_seconds >= 0.4
