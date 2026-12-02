"""Offline regressions for daily reruns and migration of availability triggers."""

from contextlib import nullcontext
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from etf_tracker import cli, store as store_module
from etf_tracker.sources import Bar
from etf_tracker.store import Store


class AvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "test.sqlite"
        self.store = Store(self.path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def rows(self, table):
        return [tuple(r) for r in self.store.conn.execute(f"SELECT * FROM {table} ORDER BY 1,2,3")]

    def mark_first_seen(self):
        with self.store.tx() as c:
            c.execute("UPDATE data_availability SET first_seen='2026-10-13 14:38:44'")
        return self.rows("data_availability")

    def test_share_rerun_correction_and_mixed_batch(self):
        for code in ("sz159919", "sz159915", "sh510300"):
            with self.subTest(code=code):
                row = (code, "2026-10-12", 100e8, "szse" if code.startswith("sz") else "sse")
                self.store.upsert_shares([row])
                before = self.mark_first_seen()
                self.store.upsert_shares([row, row])
                self.assertEqual(self.rows("data_availability"), before)
                self.store.upsert_shares([
                    (code, "2026-10-13", 102e8, row[3]),
                    (code, "2026-10-12", 101e8, row[3]),
                    (code, "2026-10-14", 103e8, row[3]),
                ])
                actual = list(self.store.conn.execute(
                    "SELECT date,shares,src FROM etf_shares WHERE code=? ORDER BY date", (code,)))
                self.assertEqual([tuple(r) for r in actual], [
                    ("2026-10-12", 101e8, row[3]), ("2026-10-13", 102e8, row[3]),
                    ("2026-10-14", 103e8, row[3])])
                for old in before:
                    self.assertIn(old, self.rows("data_availability"))

    def test_margin_rerun_correction_and_null_buy_policy(self):
        self.store.upsert_margin([("2026-10-12", 2e12, 1e11)], "em")
        before = self.mark_first_seen()
        self.store.upsert_margin([("2026-10-12", 2e12, 1e11)] * 2, "em")
        self.assertEqual(self.rows("data_availability"), before)
        self.store.upsert_margin([
            ("2026-10-13", 2.1e12, None), ("2026-10-12", 2.2e12, None),
            ("2026-10-14", 2.3e12, 1.1e11)], "exchange")
        self.assertEqual(tuple(self.store.conn.execute(
            "SELECT fin_balance,fin_buy,src FROM market_margin WHERE date='2026-10-12'"
        ).fetchone()), (2.2e12, 1e11, "exchange"))
        self.assertIn(before[0], self.rows("data_availability"))
        self.assertEqual(len(self.rows("data_availability")), 3)

    def test_batch_failure_rolls_back_data_and_availability(self):
        self.store.upsert_shares([("sz159919", "2026-10-12", 100., "szse")])
        before = self.rows("data_availability")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.upsert_shares([
                ("sz159919", "2026-10-13", 102., "szse"),
                ("sz159919", "2026-10-12", 101., "szse"),
                (None, "2026-10-14", 103., "szse"),
            ])
        self.assertEqual(self.rows("data_availability"), before)
        self.assertEqual(self.rows("etf_shares")[0][2], 100.)
        self.assertEqual(len(self.rows("etf_shares")), 1)

    def test_old_triggers_migrate_without_fictional_history(self):
        # Recreate the deployed schema, not just a fresh fixed database.
        for dataset, code in (("etf_shares", "NEW.code"), ("market_margin", "''")):
            for event in ("INSERT", "UPDATE"):
                name = f"availability_{dataset}_{event.lower()}"
                self.store.conn.executescript(f"""
                    DROP TRIGGER {name};
                    CREATE TRIGGER {name} AFTER {event} ON {dataset} BEGIN
                      INSERT OR IGNORE INTO data_availability VALUES
                      ('{dataset}',{code},NEW.date,strftime('%Y-%m-%d %H:%M:%S','now','+8 hours'));
                    END;
                """)
        self.store.upsert_shares([("sz159919", "2026-10-12", 100., "szse")])
        self.store.upsert_margin([("2026-10-12", 200., 10.)], "em")
        self.mark_first_seen()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "data_availability"):
            self.store.upsert_margin([("2026-10-12", 201., None)], "em")
        # Simulate pre-tracking history: opening the database must not backdate it.
        with self.store.tx() as c:
            c.execute("DELETE FROM data_availability WHERE dataset='etf_shares'")
        before = self.rows("data_availability")
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.rows("data_availability"), before)
        self.store.upsert_shares([("sz159919", "2026-10-12", 101., "szse")])
        self.store.upsert_margin([("2026-10-12", 201., None)], "em")
        self.assertIn(before[0], self.rows("data_availability"))
        after = self.rows("data_availability")
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.rows("data_availability"), after)
        # Exercise the INSERT event when availability already exists too.
        with self.store.tx() as c:
            c.execute("DELETE FROM etf_shares")
            c.execute("DELETE FROM market_margin")
        self.store.upsert_shares([("sz159919", "2026-10-12", 102., "szse")])
        self.store.upsert_margin([("2026-10-12", 202., None)], "em")
        self.assertEqual(self.rows("data_availability"), after)

    def test_failed_schema_install_keeps_previous_triggers(self):
        before = list(self.store.conn.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='trigger' ORDER BY name"))
        with patch.object(store_module, "SCHEMA", store_module.SCHEMA + "\nINVALID SQL;"):
            with self.assertRaises(sqlite3.OperationalError):
                Store(self.path)
        after = list(self.store.conn.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='trigger' ORDER BY name"))
        self.assertEqual([tuple(r) for r in after], [tuple(r) for r in before])

    def test_daily_szse_fetch_replays_overlap_and_fills_both_codes(self):
        cfg = SimpleNamespace(active=[SimpleNamespace(code=c) for c in ("sz159919", "sz159915")])
        with patch("etf_tracker.shares.fetch_szse", return_value={"2026-10-12": 100e8}), \
             patch("time.sleep"), patch.object(cli, "_log"):
            self.assertEqual(cli.cmd_fetch_shares(cfg, self.store, "2026-10-12"), 0)
        before = self.mark_first_seen()
        with patch("etf_tracker.shares.fetch_szse", return_value={
                "2026-10-12": 101e8, "2026-10-13": 102e8, "2026-10-14": 103e8}), \
             patch("time.sleep"), patch.object(cli, "_log"):
            for _ in range(2):
                self.assertEqual(cli.cmd_fetch_shares(cfg, self.store, "2026-10-12"), 0)
        self.assertEqual(len(self.rows("etf_shares")), 6)
        self.assertEqual(len(self.rows("data_availability")), 6)
        for old in before:
            self.assertIn(old, self.rows("data_availability"))
        self.assertTrue(all(r[0] == 1 for r in self.store.conn.execute("SELECT ok FROM fetch_log")))

    def test_market_daily_and_full_backfill_reruns(self):
        cfg = SimpleNamespace(req_kw={}, indexes={"HS300": "sh000300"})
        bars = [Bar("sh000300", "2026-10-13", 1., 3., 1., 2., 0., None)]
        with patch("etf_tracker.market.fetch_index_daily", return_value=bars), \
             patch("etf_tracker.tdx.connect", return_value=nullcontext(None)), \
             patch("etf_tracker.market.fetch_turnover", return_value=[("2026-10-13", 1e12, 2e12)]), \
             patch("etf_tracker.market.fetch_margin_em", return_value=[("2026-10-13", 3e12, 1e11)]), \
             patch.object(cli, "_unsettled_day", return_value=None), patch.object(cli, "_log"):
            self.assertEqual(cli.cmd_fetch_market(cfg, self.store), 0)
            before = self.mark_first_seen()
            self.assertEqual(cli.cmd_fetch_market(cfg, self.store, full=True), 0)
            self.assertEqual(cli.cmd_fetch_market(cfg, self.store), 0)
        self.assertEqual(self.rows("data_availability"), before)
        for table in ("index_daily", "market_turnover", "market_margin"):
            self.assertEqual(len(self.rows(table)), 1)
        # Exchange fallback must retain an existing EM financing-buy value.
        with patch("etf_tracker.market.fetch_index_daily", return_value=[]), \
             patch("etf_tracker.tdx.connect", return_value=nullcontext(None)), \
             patch("etf_tracker.market.fetch_turnover", return_value=[]), \
             patch("etf_tracker.market.fetch_margin_em", side_effect=RuntimeError("offline")), \
             patch("etf_tracker.market.fetch_margin_exchanges", return_value=[("2026-10-13", 3.1e12, None)]), \
             patch.object(cli, "_log"):
            self.assertEqual(cli.cmd_fetch_market(cfg, self.store), 0)
        self.assertEqual(self.rows("data_availability"), before)
        self.assertEqual(tuple(self.store.conn.execute(
            "SELECT fin_balance,fin_buy,src FROM market_margin").fetchone()),
            (3.1e12, 1e11, "exchange"))


if __name__ == "__main__":
    unittest.main()
