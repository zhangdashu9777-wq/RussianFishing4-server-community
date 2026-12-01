"""Run via tools/run_tests.py --child go/testdata/export_sale_table.py --scratch TEMP.

Reference 22/5 discount table from the current store and travel data.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from rf4server import stores

Path(__file__).with_name("sale_table.hex").write_text(stores.sale_payload().hex() + "\n", encoding="ascii")
print(len(stores.sale_payload()))
