// Prints every row of every table as json.dumps(row) (default separators), for comparison with Python.
#include "../src/db.h"
#include <cstdio>
int main(int c, char** v) {
  DB d(v[1], true);
  for (auto& t : d.q("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite%' ORDER BY name"))
    d.each("SELECT * FROM " + t["name"].s() + " ORDER BY rowid", {}, [](V& r) { puts(dumps_db(r).c_str()); return true; });
  for (double x : {0.1, 1e16, 1e15, 123456789.125, 1e-5, 0.0001, 1e22, 5e-324, 1.7976931348623157e308, 100.0, -0.0, 2.5, 1e100}) puts(repr_double(x).c_str());
  for (auto s : {"[1, 2.50, \"\\u00e9\\ud83d\\ude00\\n\", null, true, {\"a\": [], \"b\": {}}]", "1e5", "-0", "12345678901234"}) puts(dumps_db(parse_json(s)).c_str());
  printf("%s %s %s\n", repr_double(round_nd(2.675, 2)).c_str(), repr_double(round_nd(0.5, 0)).c_str(), repr_double(round_nd(1.005, 2)).c_str());
}
