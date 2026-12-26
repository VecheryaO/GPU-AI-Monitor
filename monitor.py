"""Compatibility entry point. GPU Monitor 1.0 lives in service.py."""
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parent))
from energy import EnergyMeter
from service import run

if __name__=='__main__': run()
