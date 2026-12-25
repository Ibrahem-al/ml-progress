"""The base layer (values, JSON, SQLite) against Python: prints a database and some numbers as Python writes them; tests/base_check.cpp prints the same.
    base_check.py <state.db, see sample_db.py>"""
import json
import os
import sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
from coordinator.db import DB  # noqa: E402
d=DB(sys.argv[1],_reader=True)
for t in d.q("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite%' ORDER BY name"):
    for r in d.q("SELECT * FROM %s ORDER BY rowid"%t['name']): print(json.dumps(r))
for x in (0.1,1e16,1e15,123456789.125,1e-5,0.0001,1e22,5e-324,1.7976931348623157e308,100.0,-0.0,2.5,1e100): print(repr(x))
for s in ("[1, 2.50, \"\\u00e9\\ud83d\\ude00\\n\", null, true, {\"a\": [], \"b\": {}}]","1e5","-0","12345678901234"): print(json.dumps(json.loads(s)))
print(round(2.675,2),float(round(0.5,0)),round(1.005,2))
