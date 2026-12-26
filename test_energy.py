import tempfile
import unittest
from pathlib import Path
from datetime import datetime
import sys
sys.path.insert(0,str(Path(__file__).parent))
from monitor import EnergyMeter

class EnergyTests(unittest.TestCase):
    def test_energy_midnight_restart_and_gaps(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            path=Path(folder)/'energy.json'
            meter=EnergyMeter(path)
            start=datetime(2026,10,19,23,59,50,tzinfo=meter.tz).timestamp()
            meter.sample(start,100)
            result=meter.sample(start+20,100)
            self.assertAlmostEqual(meter.days['2026-10-19']['wh'],100*10/3600)
            self.assertAlmostEqual(result['kwh'],100*10/3600/1000)
            self.assertEqual(result['measured_seconds'],10)
            meter.save()
            restored=EnergyMeter(path)
            self.assertEqual(restored.days,meter.days)
            before=restored.days['2026-10-20']['wh']
            restored.sample(start+3600,200)
            self.assertEqual(restored.days['2026-10-20']['wh'],before)
            restored.sample(start+3610,400)
            self.assertAlmostEqual(restored.days['2026-10-20']['wh']-before,300*10/3600)
            before=restored.days['2026-10-20']['wh']
            restored.sample(start+4000,400)
            restored.sample(start+4010,None)
            restored.sample(start+4020,400)
            self.assertEqual(restored.days['2026-10-20']['wh'],before)

if __name__=='__main__':unittest.main()
