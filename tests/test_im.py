import datetime as dt
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

from etf_tracker import im
from etf_tracker.im_research import simulate, summarize


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = im.Engine(SimpleNamespace(db_path=Path(self.tmp.name)/"data"/"test.sqlite", im_strategy={"toast": False}))
        self.day = dt.date(2026, 10, 16)
        self.days = [d.date() for d in pd.bdate_range("2026-10-09", "2026-10-16")]
        rows = []
        for day in self.days:
            for stamp in im.session_grid(day):
                rows.append(dict(datetime=stamp, close=7000., open=7000., volume=130. if day==self.day else 100.))
        self.frame = pd.DataFrame(rows)

    def tearDown(self):
        self.tmp.cleanup()

    def test_same_time_ratio_no_future_bars(self):
        r=im.evaluate(self.frame,self.day,self.engine.options,"14:24",self.days)
        self.assertAlmostEqual(r["ratio"],1.3)
        altered=self.frame.copy();altered.loc[altered.datetime > pd.Timestamp('2026-10-16 14:24'),'volume']=999999
        self.assertEqual(im.evaluate(altered,self.day,self.engine.options,"14:24",self.days)["ratio"],r["ratio"])

    def test_missing_entire_previous_day_is_not_silently_skipped(self):
        older=self.frame[self.frame.datetime.dt.date!=self.days[2]]
        r=im.evaluate(older,self.day,self.engine.options,"14:24",self.days)
        self.assertFalse(r['hit']);self.assertIn('覆盖 0/',r['reason'])

    def test_duplicate_and_insufficient_history_rejected(self):
        f=pd.concat([self.frame,self.frame.iloc[:1]])
        self.assertFalse(im.evaluate(f,self.day,self.engine.options,'14:24',self.days)['hit'])
        f=self.frame[self.frame.datetime.dt.date>=self.days[2]]
        self.assertFalse(im.evaluate(f,self.day,self.engine.options,'14:24',self.days)['hit'])

    def test_exact_threshold_not_hit(self):
        f=self.frame.copy();f.loc[f.datetime.dt.date==self.day,'volume']=120
        self.assertFalse(im.evaluate(f,self.day,self.engine.options,'14:24',self.days)['hit'])

    def test_no_new_overnight_entry_on_expiry_day(self):
        self.assertTrue(im.contract_valid('IM2610',dt.date(2026,10,16)))
        self.assertFalse(im.contract_valid('IM2610',dt.date(2026,10,16),for_entry=True))
        self.assertTrue(im.contract_valid('IM2612',dt.date(2026,10,16),for_entry=True))

    def test_partial_current_day_rejected(self):
        f=self.frame[~((self.frame.datetime.dt.date==self.day)&(self.frame.datetime.dt.hour==14))]
        self.assertFalse(im.evaluate(f,self.day,self.engine.options,'14:24',self.days)['hit'])

    def signal(self):
        # Keep the simulated contract and signal date on the same historical clock.
        clock = patch.object(im, "now", return_value=dt.datetime.combine(self.day, dt.time(14, 24)))
        clock.start()
        self.addCleanup(clock.stop)
        self.engine.save(dict(contract='IM2612',signal_day=str(im.now().date()),signal_at='s1',signal_pending=True,hold=False))

    def test_actual_fill_round_trip_and_duplicate_protection(self):
        self.signal()
        st=self.engine.confirm('confirm-entry',7000,2,'s1')
        self.assertTrue(st['hold']);self.assertFalse(st['signal_pending'])
        with self.assertRaises(ValueError):self.engine.confirm('confirm-entry',7000,2,'s1')
        with self.assertRaises(ValueError):self.engine.confirm('dismiss')
        with self.assertRaises(ValueError):self.engine.confirm('confirm-exit',float('nan'))
        st=self.engine.confirm('confirm-exit',7010,expected_signal='s1')
        self.assertFalse(st['hold'])
        trade=self.engine.view()['trades'][0]
        self.assertEqual(trade['pnl'],3740)
        with self.assertRaises(ValueError):self.engine.confirm('confirm-exit',7010)

    def test_old_signal_and_stale_web_state_rejected(self):
        self.signal()
        with self.assertRaises(ValueError):self.engine.confirm('confirm-entry',7000,expected_signal='outdated')
        st=self.engine.state();st['signal_day']='2026-01-01';self.engine.save(st)
        with self.assertRaises(ValueError):self.engine.confirm('confirm-entry',7000)
        self.engine.confirm('dismiss');self.assertFalse(self.engine.state()['signal_pending'])

    def test_legacy_hold_is_preserved_and_can_be_confirmed(self):
        self.engine.save(dict(hold=True,contract='IM2612',signal_day='2026-10-12'))
        st=self.engine.confirm('confirm-entry',7000)
        self.assertEqual(st['entry_day'],'2026-10-12')

    def test_pause_does_not_clear_position(self):
        self.signal();self.engine.confirm('confirm-entry',7000)
        self.engine.confirm('pause');self.assertTrue(self.engine.state()['hold'])
        self.assertTrue(self.engine.state()['entry_paused'])

    def test_cross_process_lock_prevents_concurrent_writer(self):
        with self.engine.lock():
            with self.assertRaises((RuntimeError,BlockingIOError)):
                with self.engine.lock():pass

    def test_ingest_is_idempotent_and_rejects_invalid_volume(self):
        f=self.frame.iloc[:4]
        self.engine.ingest('IM2612',f);self.engine.ingest('IM2612',f)
        self.assertEqual(len(self.engine.frame('IM2612')),4)
        f=f.copy();f.loc[f.index[0],'volume']=-1
        with self.assertRaises(ValueError):self.engine.ingest('IM2612',f)

    def test_exit_uses_held_contract_and_retains_hold(self):
        self.signal();self.engine.confirm('confirm-entry',7000)
        st=self.engine.state();st['entry_day']='2026-10-15';self.engine.save(st)
        with patch.object(im,'now',return_value=dt.datetime(2026,10,16,9,35)),patch.object(self.engine,'fetch',return_value=self.frame[self.frame.datetime<='2026-10-16 09:34:00']) as fetch:
            self.engine.run('exit');fetch.assert_called_once_with('IM2612')
            self.engine.run('exit');self.assertEqual(fetch.call_count,1)
        self.assertTrue(self.engine.state()['hold'])

    def test_bad_exit_feed_still_warns_and_preserves_position(self):
        self.signal();self.engine.confirm('confirm-entry',7000)
        st=self.engine.state();st['entry_day']='2026-10-15';self.engine.save(st)
        with patch.object(im,'now',return_value=dt.datetime(2026,10,16,9,35)),patch.object(self.engine,'fetch',side_effect=RuntimeError('feed failed')):
            with self.assertRaises(RuntimeError):self.engine.run('exit')
        self.assertTrue(self.engine.state()['hold']);self.assertEqual(self.engine.state()['exit_warning_on'],'2026-10-16')

    def test_migration_is_idempotent(self):
        self.engine.migrate(Path(self.tmp.name)/'missing')
        before=self.engine.state();self.engine.migrate(Path(self.tmp.name)/'missing')
        self.assertEqual(self.engine.state(),before)

    def test_research_never_bridges_missing_exit_day(self):
        opts={**self.engine.options,'threshold':.9}
        # 没有紧接的下一交易日数据，不能拿更晚一天的价格代替。
        self.assertEqual(simulate(self.frame,self.days+[dt.date(2026,10,19)],opts),[])
        self.assertIsNone(summarize([])['win_rate'])


if __name__=='__main__':unittest.main()
