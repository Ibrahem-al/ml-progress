// Runs a script of Core calls (JSON lines: [op, args...]) on a database and prints one JSON answer per line; see records_check.py.
#include "../src/core.h"
#include "../src/sys.h"
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <map>
#include <sstream>

using A = std::vector<V>;
static V at(const A& a, size_t n, const V& d = V()) { return n < a.size() ? a[n] : d; }
static Args list(const V& v) { return v.items(); }

int main(int n, char** v) {                        // <db> <script> [only these tables]
  conf.port = 7802; conf.db_path = v[1]; conf.isolated = conf.test = true;
  conf.allow_keychain = conf.allow_kaggle = conf.allow_fanwatch = false;
  conf.home = getenv("HOME"); conf.data = getenv("MLP_HOME");
  sys::test_sample = V::obj({{"ts", 0}});           // (no real sample: nothing here compares it)
  DB db(v[1]); DB rdb(v[1], true);
  Core c(db, rdb);
  std::map<str, std::function<V(const A&)>> f;
#define M0(n) f[#n] = [&](const A&) { return c.n(); }
#define M1(n) f[#n] = [&](const A& a) { return c.n(at(a, 0)); }
#define M2(n) f[#n] = [&](const A& a) { return c.n(at(a, 0), at(a, 1)); }
  M0(settings); M1(update_settings); M1(register_session); M2(heartbeat); M2(inbox); M1(_superseded); M0(public_settings_for_sessions);
  M1(end_session); M2(set_priority); M2(add_note); M2(add_command); M1(resume_session); M1(set_capacity); M1(create_tab);
  M2(set_idea); M2(set_plan); M2(set_health); M2(set_facts); M2(add_recap); M1(add_decision); M1(add_event); M1(add_metrics);
  M1(add_version); M1(add_baseline); M1(upsert_panel); M0(periodic_checks); M0(metric_series); M0(public_metric_series);
  M1(session); M1(tab); M1(job); M0(_guard_target); M0(drains_ok);
  f["_private_owner"] = [&](const A& a) { return c._private_owner(at(a, 0), at(a, 1), at(a, 2)); };
  f["active_jobs"] = [&](const A& a) { return c.active_jobs(at(a, 0), at(a, 1), at(a, 2, false)); };
  f["resolve_flags"] = [&](const A& a) { return c.resolve_flags(at(a, 0), at(a, 1), at(a, 2)); };
  f["outbox"] = [&](const A& a) { return c.outbox(at(a, 0), at(a, 1), at(a, 2)); };
  f["event"] = [&](const A& a) { return c.event(at(a, 0), at(a, 1, "info"), at(a, 2, "claude"), at(a, 3), at(a, 4), at(a, 5, false), at(a, 6), at(a, 7)); };
  f["flag"] = [&](const A& a) { return c.flag(at(a, 0), at(a, 1), at(a, 2), at(a, 3), at(a, 4), at(a, 5), at(a, 6, 600), at(a, 7, false), at(a, 8, "warn"), at(a, 9)); };
  f["_inputs_public"] = [&](const A& a) { return c._inputs_public(at(a, 0), at(a, 1), at(a, 2)); };
  f["_visible_sql"] = [&](const A&) { return c._visible_sql(); };
  // of this test
  f["clock"] = [&](const A& a) { u::clock_offset += a[0].d(); return V(); };
  f["sql"] = [&](const A& a) { db.x(a[0].s(), list(at(a, 1))); return V(); };
  f["q"] = [&](const A& a) { return db.q(a[0].s(), list(at(a, 1))); };
  f["keys_since"] = [&](const A& a) { int64_t top; V k = c.metric_keys_since(a[0].i(), top); return V::arr({k, (long long)top}); };
  f["one"] = [&](const A& a) { V r; for (int64_t i = 0; i < a[2].i(); i++) r = c.metric_one(a[0].s(), a[1].s()); return r; };
  f["attr"] = [&](const A& a) {
    const str& n = a[0].s();
    V keys = V::arr();
    if (n == "heat") return c.heat; if (n == "cpu_cap") return c.cpu_cap; if (n == "gpu_cap") return c.gpu_cap; if (n == "guard") return c.guard;
    auto line = [](int64_t last) { return last < INT64_MAX ? V((long long)last + 1) : V(9223372036854775808.0); };      // (kept as the last old id)
    if (n == "boundary") { V b = c.boundary.copy(); for (auto k : {"metrics", "recaps"}) b.set(k, line(b[k].i())); return b; } if (n == "fan_min") return c.fan_min; if (n == "publish") return c.publish; if (n == "_process_db") return c._process_db;
    if (n == "lines") return V::arr({line(c.legacy_events), c.legacy_rows_before, line(c.legacy_metrics), line(c.quoted_events), c.last_wake_at});
    if (n == "_drain_seen") return c._drain_seen;
    if (n == "relay_dirty") { for (auto& p : c.relay_dirty.kv()) keys.push(V(p.first)); std::sort(keys.mut().begin(), keys.mut().end(), lt); return keys; }
    throw std::runtime_error("no such attribute: " + n);
  };
  f["set_attr"] = [&](const A& a) {
    const str& n = a[0].s();
    if (n == "fan_min") c.fan_min = a[1]; else if (n == "_stops") c._stops = a[1]; else if (n == "_guard_target") c.set__guard_target(a[1]);
    else if (n == "_drain_seen") c._drain_seen = a[1]; else if (n == "drains_ok") c.set_drains_ok(a[1]); else throw std::runtime_error("no such attribute: " + n);
    return V();
  };
  std::vector<str> ids;                            // "@0" in a script: the first id register_session or create_tab gave
  std::function<V(const V&)> sub = [&](const V& x) -> V {
    if (x.is_str() && x.s().size() > 1 && x.s()[0] == '@' && isdigit((unsigned char)x.s()[1])) return ids.at(atoi(x.c() + 1));
    if (x.is_arr()) { V o = V::arr(); for (auto& y : x) o.push(sub(y)); return o; }
    if (x.is_obj()) { V o = V::obj(); for (auto& p : x.kv()) o.set(p.first, sub(p.second)); return o; }
    return x;
  };
  std::ifstream in(v[2]);
  str line;
  while (std::getline(in, line)) {
    V op = sub(parse_json(line)), r;
    A a(op.begin() + 1, op.end());
    double t = u::mono();
    try {
      V x = f.at(op[0].s())(a);
      if (op[0].s() == "register_session") ids.push_back(x["session_id"].s());
      if (op[0].s() == "create_tab") ids.push_back(x["tab_id"].s());
      r = V::obj({{"ok", x}});
    }
    catch (const ApiError& e) { r = V::obj({{"api", V::arr({e.status, e.msg})}}); }
    catch (const BadInput& e) { r = V::obj({{"bad", e.msg}}); }
    catch (const std::exception& e) { r = V::obj({{"err", e.what()}}); }
    if (u::mono() - t > 0.005 && op[0].s() != "clock") fprintf(stderr, "%.1f ms %s\n", (u::mono() - t) * 1000, op[0].c());
    puts(dumps_ascii(r).c_str());
  }
  for (auto& t : db.q("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite%' ORDER BY name"))
    if (n < 4 || has_sub(v[3], t["name"].s()))
    db.each("SELECT * FROM " + t["name"].s() + " ORDER BY rowid", {}, [&](V& r) { puts(dumps_ascii(V::arr({t["name"], r})).c_str()); return true; });
}
