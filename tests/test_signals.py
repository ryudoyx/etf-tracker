import unittest

from unittest.mock import patch
from etf_tracker import signals, sources


class TestCloseSignals(unittest.TestCase):
    def test_truncated_first_day(self):
        bars = [sources.Bar("sh510300", day+" "+t+":00", 1,1,1,1,100,100)
                for day,times in [("2026-10-12",["14:00","15:00"]),
                                  ("2026-10-13",["10:30","11:30","14:00","15:00"])]
                for t in times]
        with patch.object(sources, "fetch_sina", return_value=bars):
            self.assertEqual(sources.daily_amount_from_60min("sh510300"), {"2026-10-13":400})

    def test_prior_only_and_missing(self):
        days = list(range(24))
        data = {c:{t:(10 if t<20 else 20,11,9,10.5) for t in days} for c in "ab"}
        index = {t:100 if t<20 else 99 for t in days}
        r = signals.signals(days,"ab",data,index)
        self.assertEqual(r[0]["kind"],"逆势承接")
        self.assertEqual(r[1]["kind"],"持续放量")
        self.assertEqual(r[0]["ratio"],2)
        self.assertEqual(r[:1],signals.signals(days[:21],"ab",data,index))
        data["a"].pop(20)
        self.assertFalse(signals.signals(days,"ab",data,index))

    def test_no_single_fund_trigger_and_score_cap(self):
        row = signals.classify([25,1,1], -20, 1, [True])
        self.assertFalse(row["unusual"])
        self.assertEqual(row["kind"],"常态")
        self.assertEqual(signals.classify([10,10], -20, 1, [])["score"],100)

    def test_split_pending_and_gaps(self):
        flows = {"a":{1:{},2:{"flow":1e8}},"b":{1:{},2:{"flow":-1e8}}}
        self.assertEqual(signals.net_flow("ab",flows,1,2),0)
        self.assertIsNone(signals.net_flow("ab",flows,0,2))
        for flag in ("split","pending"):
            flows["b"][2] = {"flow":0,flag:True}
            self.assertIsNone(signals.net_flow("ab",flows,1,2))

    def test_later_disclosure_cannot_change_score(self):
        days = list(range(30))
        data = {c:{t:(1,11,9,10) for t in days} for c in "ab"}
        rows = signals.signals(days,"ab",data,{t:100 for t in days})
        before = [r.copy() for r in rows]
        prices = {t:100+t for t in days if t!=22}
        signals.validate(rows,days,{18:1,19:1,20:1},prices)
        self.assertTrue(rows[0]["streak"])
        self.assertIsNone(rows[1]["streak"])
        self.assertNotIn(3,rows[0]["returns"])
        self.assertEqual(signals.metrics(rows)["verified"],1)
        self.assertFalse(rows[-1]["returns"])
        for r,original in zip(rows,before):
            self.assertEqual({k:r[k] for k in original}, original)
