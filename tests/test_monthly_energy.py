import json,sqlite3,sys,tempfile,unittest
from pathlib import Path
from datetime import datetime
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from energy import EnergyMeter
from energy_history import EnergyHistory
from storage import Store
from service import Monitor

class MonthlyEnergyTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(Path(self.tmp.name)/'history.db');self.h=EnergyHistory(self.store.db)
        self.start=datetime(2026,10,21,tzinfo=EnergyMeter.tz).timestamp()
    def tearDown(self):self.store.close();self.tmp.cleanup()
    def test_repeated_cumulative_sessions_and_restart_never_double_count(self):
        for wh,offset in [(100,3600),(150,5400),(120,4200)]:
            key=self.store.begin_session()
            self.store.save_session(key,dict(updated=self.start+offset,energy=dict(date='2026-10-21',kwh=wh/1000,measured_seconds=offset,first_sample=self.start)))
        self.h.restore_sessions();self.h.restore_sessions()
        self.h.merge({'2026-10-21':dict(wh=150,seconds=5400,first_sample=self.start)},self.start+5400)
        self.assertAlmostEqual(self.h.days()['2026-10-21']['wh'],150)
        self.store.close();self.store=Store(Path(self.tmp.name)/'history.db');self.h=EnergyHistory(self.store.db)
        self.h.restore_sessions()
        self.assertAlmostEqual(self.h.days()['2026-10-21']['wh'],150)
    def test_disjoint_counters_added_but_overlapping_archive_not_added(self):
        day='2026-10-21'
        self.h.merge({day:dict(wh=100,seconds=3600,first_sample=self.start+100,last_sample=self.start+3700)})
        self.h.merge({day:dict(wh=50,seconds=1800,first_sample=self.start+7200,last_sample=self.start+9000)})
        self.assertEqual(self.h.days()[day]['wh'],150)
        self.h.merge({day:dict(wh=200,seconds=9000,first_sample=self.start)})
        self.assertEqual(self.h.days()[day]['wh'],200)
        self.assertTrue(self.h.days()[day]['overlapping_archives'])
    def test_missing_days_are_unknown_cost_uses_current_tariff_and_moscow(self):
        self.h.merge({'2026-10-21':dict(wh=1000,seconds=3600,first_sample=self.start,last_sample=self.start+3600)})
        now=datetime(2026,10,22,12,tzinfo=EnergyMeter.tz).timestamp()
        m=self.h.month('2026-10',8.9,'₽',now)
        self.assertEqual(m['kwh'],1);self.assertAlmostEqual(m['cost'],8.9)
        self.assertEqual(m['recorded_days'],1);self.assertEqual(m['missing_days'],21)
        self.assertIsNone(m['days'][0]['cost']);self.assertTrue(m['partial'])
        self.assertEqual(m['first_recorded_day'],'2026-10-21')
        self.assertEqual(m['start'],datetime(2026,10,1,tzinfo=EnergyMeter.tz).timestamp())
        self.assertEqual(self.h.month('2026-09',9,'₽',now)['kwh'],0)
    def test_invalid_records_and_months_rejected_zero_is_valid(self):
        self.h.merge({'bad':dict(wh=10,seconds=2),'2026-10-21':dict(wh=float('nan'),seconds=2)})
        self.assertEqual(self.h.days(),{})
        self.h.merge({'2026-10-21':dict(wh=0,seconds=3600,first_sample=self.start,last_sample=self.start+3600)})
        m=self.h.month('2026-10',1,'₽',self.start+7200)
        self.assertEqual(m['recorded_days'],1);self.assertEqual(m['measured_seconds'],3600)
        for value in ['2026-13','2026-1','oops']:
            with self.assertRaises(ValueError):self.h.month(value,1,'₽')
    def test_recovered_total_is_baseline_for_new_consumption(self):
        data=Path(self.tmp.name)/'monitor';data.mkdir()
        (data/'daily-energy.json').write_text(json.dumps({'days':{'2026-10-21':dict(wh=20,seconds=60,first_sample=self.start+60)}}),encoding='utf-8')
        (data/'energy-history.json').write_text(json.dumps({'days':{'2026-10-21':dict(wh=500,seconds=3600,first_sample=self.start,last_sample=self.start+3600)}}),encoding='utf-8')
        monitor=Monitor(data)
        try:
            self.assertEqual(monitor.energy.days['2026-10-21']['wh'],500)
            monitor.energy.sample(self.start+7200,100);monitor.energy.sample(self.start+7210,100)
            monitor.energy_history.merge(monitor.energy.days)
            self.assertAlmostEqual(monitor.energy_history.days()['2026-10-21']['wh'],500+100*10/3600)
        finally:monitor.close()

if __name__=='__main__':unittest.main()
