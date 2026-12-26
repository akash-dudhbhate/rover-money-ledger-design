"""Database-speed + latency-percentile benchmark (stdlib only).

Two local models, both explicitly NOT production proof:
1. SQLite (file-backed, WAL) modelling the ledger store schema:
   accounts / entries / idempotency tables with indexes; measures
   point lookup, insert, balance update, a balanced 2-leg
   transaction, idempotency lookup, statement page via index, and
   balance rebuild (SUM) -- the operations a Postgres implementation
   would issue. SQLite numbers say nothing about Postgres/Redis/
   Kafka throughput, replication, or cross-region latency.
2. The in-process Ledger prototype: per-operation latency
   percentiles for transfer / balance / available / statement page.

Run: python3 benchmark_db_speed.py
"""
import os
import sqlite3
import tempfile
import time

from ledger import Ledger


def pct(samples_ms, q):
    s = sorted(samples_ms)
    return s[min(len(s) - 1, int(q * len(s)))]


def report(name, samples_ms, ops):
    total_s = sum(samples_ms) / 1000.0
    print(f"{name:44s} n={ops:6d}  p50={pct(samples_ms, .50):8.3f}ms "
          f"p95={pct(samples_ms, .95):8.3f}ms "
          f"p99={pct(samples_ms, .99):8.3f}ms "
          f"throughput={ops / total_s:10,.0f} ops/s")


def timed(fn, n):
    samples = []
    for i in range(n):
        t0 = time.perf_counter()
        fn(i)
        samples.append((time.perf_counter() - t0) * 1000.0)
    return samples


def sqlite_bench(n_acct=1_000, n_entries=100_000):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        con = sqlite3.connect(path)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.executescript("""
            CREATE TABLE accounts(
              account_id TEXT PRIMARY KEY, currency TEXT,
              balance INTEGER NOT NULL, frozen INTEGER NOT NULL);
            CREATE TABLE entries(
              seq INTEGER PRIMARY KEY, tx_id TEXT, account_id TEXT,
              amount INTEGER, currency TEXT, entry_hash TEXT);
            CREATE INDEX idx_entries_account_seq
              ON entries(account_id, seq);
            CREATE INDEX idx_entries_tx ON entries(tx_id);
            CREATE TABLE idempotency(
              client_id TEXT, idem_key TEXT, tx_id TEXT,
              PRIMARY KEY(client_id, idem_key));
        """)
        con.executemany(
            "INSERT INTO accounts VALUES (?,?,?,0)",
            [(f"a{i}", "INR", 10_000_000) for i in range(n_acct)])
        con.executemany(
            "INSERT INTO entries VALUES (?,?,?,?,?,?)",
            [(i + 1, f"tx-{i // 2}", f"a{i % n_acct}",
              100 if i % 2 else -100, "INR", "h" * 64)
             for i in range(n_entries)])
        con.executemany(
            "INSERT INTO idempotency VALUES ('default',?,?)",
            [(f"k{i}", f"tx-{i}") for i in range(n_entries // 2)])
        con.commit()
        print(f"SQLite model: {n_acct:,} accounts, {n_entries:,} "
              f"entries, {n_entries // 2:,} idempotency rows, "
              f"db file {os.path.getsize(path) / 1e6:.1f} MB, WAL")
        cur = con.cursor()
        report("sqlite point lookup account (PK)",
               timed(lambda i: cur.execute(
                   "SELECT balance FROM accounts WHERE account_id=?",
                   (f"a{i % n_acct}",)).fetchone(), 5_000), 5_000)
        report("sqlite idempotency lookup (PK)",
               timed(lambda i: cur.execute(
                   "SELECT tx_id FROM idempotency "
                   "WHERE client_id='default' AND idem_key=?",
                   (f"k{i}",)).fetchone(), 5_000), 5_000)
        report("sqlite statement page (index, 50 rows)",
               timed(lambda i: cur.execute(
                   "SELECT seq,amount FROM entries "
                   "WHERE account_id=? AND seq>? ORDER BY seq LIMIT 50",
                   (f"a{i % n_acct}", i)).fetchall(), 2_000), 2_000)
        report("sqlite balance rebuild SUM (index)",
               timed(lambda i: cur.execute(
                   "SELECT SUM(amount) FROM entries WHERE account_id=?",
                   (f"a{i % n_acct}",)).fetchone(), 1_000), 1_000)
        seq = [n_entries]

        def balanced_tx(i):
            seq[0] += 2
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "UPDATE accounts SET balance=balance-100 "
                "WHERE account_id=?", (f"a{i % n_acct}",))
            cur.execute(
                "UPDATE accounts SET balance=balance+100 "
                "WHERE account_id=?", (f"a{(i + 1) % n_acct}",))
            cur.executemany(
                "INSERT INTO entries VALUES (?,?,?,?,?,?)",
                [(seq[0] - 1, f"btx{i}", f"a{i % n_acct}", -100,
                  "INR", "h" * 64),
                 (seq[0], f"btx{i}", f"a{(i + 1) % n_acct}", 100,
                  "INR", "h" * 64)])
            cur.execute("INSERT INTO idempotency VALUES "
                        "('default',?,?)", (f"btx{i}", f"btx{i}"))
            con.commit()

        report("sqlite balanced 2-leg tx (update+insert+idem, commit)",
               timed(balanced_tx, 2_000), 2_000)
        con.close()
    finally:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(path + suffix)
            except OSError:
                pass


def ledger_bench(n_acct=100, n_tx=20_000):
    L = Ledger()
    for i in range(n_acct):
        L.open_account(f"a{i}")
        L.fund(f"a{i}", 10_000_000, f"fund{i}")
    print(f"In-process Ledger: {n_acct} accounts, {n_tx:,} transfers")
    report("ledger transfer (append+hash+idem)",
           timed(lambda i: L.transfer(f"a{i % n_acct}",
                                      f"a{(i + 1) % n_acct}", 100,
                                      f"tx{i}"), n_tx), n_tx)
    report("ledger balance()",
           timed(lambda i: L.balance(f"a{i % n_acct}"), 20_000), 20_000)
    report("ledger available()",
           timed(lambda i: L.available(f"a{i % n_acct}"), 20_000), 20_000)
    report("ledger statement page (50) + balance_at",
           timed(lambda i: (L.entries_for_account(
               "a0", after_seq=1_000, limit=50),
               L.balance_at("a0", 1_000)), 5_000), 5_000)
    t0 = time.perf_counter()
    ok, _ = L.reconcile()
    print(f"ledger reconcile over {len(L.entries()):,} entries: "
          f"{(time.perf_counter() - t0) * 1000:.1f}ms ok={ok}")


if __name__ == "__main__":
    sqlite_bench()
    ledger_bench()
    print("Honest label: local SQLite + in-process logic only. NOT "
          "production Postgres/Redis/Kafka proof; no replication, "
          "consensus, network, or cross-region latency is measured.")
