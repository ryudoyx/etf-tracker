import unittest
from etf_tracker import config, flow_chart
from etf_tracker.store import Store


class PoolTests(unittest.TestCase):
    def test_coverage(self):
        cfg = config.load()
        codes = [e.code for e in cfg.active]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertTrue(set("sh588000 sz159915 sz159919 sh510500 sh510300 sh512100 sh563220 sz159949 sz159353 sh510330 sz159977 sh510050".split()) <= set(codes))
        self.assertEqual(cfg.index_of("sz159949"), "sz399673")
        self.assertEqual(cfg.index_of("sz159977"), "sz399006")
        self.assertTrue(all(cfg.index_of(c) for c in codes))

    def test_chart_scope(self):
        cfg = config.load()
        store = Store(":memory:")
        self.addCleanup(store.close)
        chart = flow_chart.build(cfg, store, "KC50")
        self.assertEqual(chart["benchmark"], "sh000688")
        codes = {m["code"] for m in chart["members"]}
        self.assertEqual(len(codes), 17)
        self.assertIn("sh588080", codes)
        self.assertFalse(codes.intersection({"sh588450", "sh588460", "sh588370"}))
        self.assertEqual(len(flow_chart.build(cfg, store, "original")["members"]), 10)
