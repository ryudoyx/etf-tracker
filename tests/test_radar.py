import unittest

from etf_tracker import config, radar, research


class WindowTests(unittest.TestCase):
    def test_no_lunch_or_missing(self):
        self.assertIsNone(radar.window({t: 1 for t in range(775, 783)}, 782, 5, 1))
        self.assertIsNone(radar.window({575: 2}, 575, 5, 1))
        self.assertEqual(radar.window({897: 1, 900: 6}, 900, 1, 1), 6)
        self.assertIsNone(radar.window({900: 6}, 900, 5, 1))

    def test_cumulative(self):
        data = radar.live_bars([("09:30", 3), ("09:31", 8), ("11:30", 100),
                                ("13:01", 109), ("13:02", 101), ("13:04", 120)])
        self.assertEqual(data, {571: 8, 781: 9})

    def test_alignment(self):
        h = {5: [{575: 4}, {575: 10}, {575: 6}], 1: []}
        v = radar.compare({}, h, 575, 5, {575: 12})
        self.assertEqual(v, (12, 2, 3))
        stats = radar.aggregate([v, None, (2, None, 1)])
        self.assertEqual((stats["covered"],stats["count"],stats["hot"]), (2,1,1))
        self.assertIsNone(radar.compare({576: 3}, h, 576, 1)[1])


class ResearchTests(unittest.TestCase):
    def test_complete_trailing_and_horizon(self):
        series = {d: (2 if d == 20 else 1) for d in range(31)}
        prices = {d: 100+d for d in range(31) if d != 22}
        report = research.study(list(series), [series, series], prices)
        self.assertEqual(len(report["events"]), 1)
        self.assertAlmostEqual(report["stats"][0]["avg"], 100/120)
        self.assertEqual(report["stats"][1]["count"], 0)
        self.assertFalse(research.study(list(series), [series, {}], prices)["events"])
        self.assertFalse(research.study(list(series), [series], prices)["events"])

    def test_review(self):
        records = [["588000", "", "科创50ETF华夏"], ["159001", "", "科创50增强ETF"],
                   ["159002", "", "科创50ETF联接"], ["159003", "", "科创50ETF甲"]]
        self.assertEqual([r["code"] for r in research.candidates(config.load(), records)], ["159003"])

    def test_basis(self):
        f, s = ["0"]*38, ["0"]*32
        f[3], s[3] = "102", "100"
        f[36], s[30] = "2026-12-14", "2026-12-14"
        f[37], s[31] = "10:00:00", "10:01:00"
        raw = 'var hq_str_nf_IM0="'+','.join(f)+'";var hq_str_sh000852="'+','.join(s)+'";'
        self.assertEqual(research.parse_basis(raw, f[36])[0]["points"], 2)
        self.assertFalse(research.parse_basis(raw, "2026-12-15"))
        self.assertFalse(research.parse_basis(raw.replace("10:01", "10:03"), f[36]))
