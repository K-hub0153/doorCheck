import sys
from pathlib import Path


def aging_apk_path():
    root = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[2]))
    return root / 'assets' / 'pos_aging' / 'pos-aging.apk'
