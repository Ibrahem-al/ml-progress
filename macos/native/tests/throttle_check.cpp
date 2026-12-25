// Port check for proc.cpp and throttle.cpp, driven by throttle_check.py (which holds the Python side and compares).
//   throttle_check proc                 what the process functions say about every process on this Mac (read only), as JSON
//   throttle_check seq                  runs a scripted sequence (stdin) against a Core and prints its state after every step
//   throttle_check hold                 slices or freezes the given processes for real, on the event loop, until it is killed
// Built with proc.cpp compiled as -Ddiscover_agent_children=discover_real -Dcpu_seconds=cpu_seconds_real: a sequence names the
// agent children and CPU times itself, so that nothing that belongs to the user can be touched. Linked with every other module but
// main, app, http and sys (add -DHAVE_CONF, as conf.cpp is there):
//   B=$TMPDIR/tc; mkdir -p $B; F="-std=c++20 -Os -fno-rtti"
//   for f in $(cd src; ls *.cpp | grep -v 'main\|app\|http\|sys\|proc'); do clang++ $F -c src/$f -o $B/$f.o & done; wait
//   clang++ $F -Ddiscover_agent_children=discover_real -Dcpu_seconds=cpu_seconds_real -c src/proc.cpp -o $B/proc.o
//   clang++ $F -DHAVE_CONF tests/throttle_check.cpp $B/*.o -o $B/throttle_check -Wl,-dead_strip -lsqlite3 -framework CoreFoundation
#include "../src/core.h"
#include "../src/loop.h"
#include "../src/sys.h"
#include <algorithm>
#include <array>
#include <csignal>
#include <cstdio>
#include <cstring>
#include <map>
#include <time.h>
#include <unistd.h>

namespace px {
char stat_of(int pid);
bool cpu_seconds_real(int pid, double& s);
static std::map<int, std::array<double, 3>> fake_cpu;           // pid -> CPU seconds at the last look, share of a core since then, when that was
bool cpu_seconds(int pid, double& s) {
  auto it = fake_cpu.find(pid);
  if (it == fake_cpu.end() || stat_of(pid) == 0 || stat_of(pid) == 5) return cpu_seconds_real(pid, s);
  auto& f = it->second;
  double t = (double)clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1e9;
  s = f[0] += (t - f[2]) * f[1] / 100;
  f[2] = t;
  return true;
}
}
namespace heap { double trim() { return 0; } }      // (sys.heap.cpp is not linked either)
namespace sys {                                     // (not linked: no reading of the real Mac in here)
V test_sample;
V sample(bool) { return V::obj({{"cpu_pct", 0.0}, {"ts", 0.0}}); }
void prime() {}
double rss_mb() { return 0; }
void relieve() {}
}
static V agents = V::obj();
namespace u {
V discover_real(const V& exclude_pids = V::arr(), const V& exclude_pgids = V::arr());
V discover_agent_children(const V& ex_pids, const V& ex_pgids) {      // the injected ones, with the exclusions applied
  V out = V::obj();
  for (auto& a : agents.kv()) {
    int pid = (int)a.second.i();
    V st = u::proc_started(V(pid));
    if (!st.is_null() && getpgid(pid) >= 0 && !ex_pids.contains(V(pid)) && !ex_pgids.contains(V((int)getpgid(pid))) && !ex_pgids.contains(V(std::to_string(getpgid(pid)))))
      out.set(std::to_string(pid), V::arr({pid, st}));
  }
  return out;
}
}

static int proc_mode(const V& pids, const V& pgids) {
  V ps = V::obj(), gs = V::obj();
  V lst = u::ps_lstart(pids);
  for (auto& p : pids) {
    V d = V::obj(); double cpu = -1;
    px::cpu_seconds((int)p.i(), cpu);
    d.set("started", u::proc_started(p)); d.set("state", u::proc_state(p, V())); d.set("state0", u::proc_state(p, V(0)));
    d.set("tty", u::has_terminal(p)); d.set("bg", u::proc_backgrounded(p)); d.set("foot", u::proc_footprint(p));
    d.set("itty", u::_is_interactive_tty_child(p)); d.set("mcp", u::_is_mcp_or_lsp(p, V::arr()));
    d.set("stat", (int)px::stat_of((int)p.i())); d.set("cpu", cpu);
    d.set("lstart", lst[std::to_string(p.i())]); d.set("desc", u::job_descendants(p));
    ps.set(std::to_string(p.i()), d);
  }
  for (auto& g : pgids) gs.set(std::to_string(g.i()), u::group_members(g));
  V odd = V::arr({u::proc_state(V(-5), V()), u::proc_state(V(), V()), u::proc_state(V(99999999999LL), V()), u::proc_state(V("abc"), V()), u::proc_state(V(99998), V(1.5)),
                  u::proc_started(V(-1)), u::proc_started(V()), u::proc_started(V("1")), u::proc_state(V(1), V("x")), u::proc_state(V(1.0), V())});
  puts(dumps_db(V::obj({{"procs", ps}, {"groups", gs}, {"odd", odd}, {"agents", u::discover_real()}})).c_str());
  return 0;
}

static V names = V::obj();                          // "$name" in a step -> job id, session id, pid
static V fill(const V& x) {
  if (x.is_str() && x.size() > 1 && x.s()[0] == '$') { if (!names.has(x.s())) throw std::runtime_error("no " + x.s()); return names[x.s()]; }
  if (x.is_arr()) { V o = V::arr(); for (auto& y : x) o.push(fill(y)); return o; }
  if (x.is_obj()) { V o = V::obj(); for (auto& y : x.kv()) o.set(y.first, fill(y.second)); return o; }
  return x;
}
static V proc_states(const V& procs) {
  V o = V::obj();
  for (auto& p : procs.kv()) {
    char s = px::stat_of((int)p.second.i());
    o.set(p.first, V::arr({s == 4 ? "stopped" : s == 0 || s == 5 ? "gone" : "runs", s == 0 || s == 5 ? V() : u::proc_backgrounded(p.second)}));
  }
  return o;
}
static V sorted(const V& l) { V c = l.copy(); auto& v = c.mut(); std::sort(v.begin(), v.end(), [](auto& a, auto& b) { return lt(a, b); }); return c; }
static V keys(const V& o) { V l = V::arr(); for (auto& k : o.kv()) l.push(V(k.first)); return sorted(l); }
static V snapshot(Core& c, const V& procs, double t) {
  V th = V::obj(), t3 = V::arr(), st = V::arr(), of = V::obj();
  for (auto& x : c._throttled.kv()) {
    V r = x.second.copy();
    for (auto k : {"bg", "nobg", "was_bg", "kids"}) r.set(k, sorted(r[k]));
    th.set(x.first, r);
  }
  for (auto& x : c._tier3.kv()) t3.push(x.second);
  for (auto& x : c._stopped_now.kv()) st.push(V::arr({x.second[0], x.second[1], x.second[2]}));
  for (auto& n : names.kv()) if (starts(n.second.s(), "j")) of.set(n.first, V::arr({c.throttle_of(n.second), c.throttle_reasons(n.second)}));
  return V::obj({{"heat", c.heat}, {"_heat", c._heat}, {"cpu_cap", c.cpu_cap}, {"_cpu_cap", c._cpu_cap}, {"gpu_cap", c.gpu_cap}, {"gpu_jobs", keys(c._gpu_jobs)},
                 {"gpu_samples", c._gpu_samples}, {"gpu_adjusted", c._gpu_adjusted}, {"throttled", th}, {"plan", c.throttle_plan}, {"frozen", c._frozen},
                 {"stopped", sorted(st)}, {"tier3", t3},
                 {"wd", !c._wd.is_null()}, {"wd_sig", c._wd_sig}, {"active", c.throttle_active()}, {"of", of}, {"fans", c.fans}, {"fan_min", c.fan_min},
                 {"view", c.mac_view(t)}, {"eff", V::arr({c._effective_throttle(), c._effective_throttle(true)})}, {"procs", proc_states(procs)},
                 {"controlled", c._controlled_pids()}});
}

static int seq_mode(const V& in) {
  V procs = in["procs"];
  for (auto& p : procs.kv()) names.set("$" + p.first.s(), p.second);
  DB db(conf.db_path);
  DB rdb(conf.db_path, true);
  Core c(db, rdb);
  double t = 0;
  for (auto& step : in["steps"]) {
    const str& op = step[0].s();
    V ret, a = fill(step[1]), b = fill(step[2]);
    try {
      if (op == "settings") c.update_settings(a);
      else if (op == "session") names.set("$" + step[1].s(), c.register_session(b)["session_id"]);
      else if (op == "job") names.set("$" + step[1].s(), c.create_job(b)["job_id"]);
      else if (op == "lease") { V l = c.request_lease(b); names.set("$" + step[1].s(), l["lease_id"]); ret = l["status"]; }
      else if (op == "release_lease") c.release_lease(a);
      else if (op == "mac") { V m = c.mac; m.update(a); }
      else if (op == "macreset") c.mac = a;
      else if (op == "awake") c.mac_awake = a;
      else if (op == "fan") ret = c.fan_sample(a, b);
      else if (op == "tick") { t = a.d(); c.heat_tick(a); }
      else if (op == "sync") { t = a.d(); c._throttle_sync(a); }
      else if (op == "set") { V d = step[1].s() == "heat" ? c.heat : step[1].s() == "_heat" ? c._heat : step[1].s() == "cpu_cap" ? c.cpu_cap : c.gpu_cap; d.update(b); }
      else if (op == "live") c.heat_live = a;
      else if (op == "tier3") { c._tier3_force = true; agents = a; }
      else if (op == "cpu") {
        for (auto& x : a.kv()) {
          int pid = (int)names["$" + x.first.s()].i();
          if (!px::fake_cpu.count(pid)) px::fake_cpu[pid] = {0, 0, (double)clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1e9};
          px::fake_cpu[pid][1] = x.second.d();
        }
      }
      else if (op == "cycle") {                     // one slice; what each process does in every part of it, and an action in the first
        ret = V::arr(); bool first = true;
        for (double w = c._slice_step(); w >= 0; w = c._slice_step()) {
          usleep(30000);
          ret.push(V::arr({round_nd(w, 6), proc_states(procs)}));
          if (first && a.s() == "pause") c.request_pause(b);
          if (first && a.s() == "tick0") { c.update_settings(V::obj({{"gpu_cap_pct", 0}, {"cpu_cap_pct", 0}})); c.heat_tick(b); }
          if (first && a.s() == "nowd") c._wd_sig = V::arr({V::arr(), V::arr(), V::arr(), V::arr()});
          first = false;
        }
      }
      else if (op == "pause") c.request_pause(a, b.or_(V("user")));
      else if (op == "resume") c.request_resume(a);
      else if (op == "freeze") { V j = c.job(a), x = c._authority(j); ret = c._freeze_job(j, x[0], x[1], x[2], x[0].s() == "pid" ? u::job_descendants(x[1]) : V::arr()); }
      else if (op == "unfreeze") ret = c._unfreeze_job(a);
      else if (op == "release_all") c.heat_release_all(a, b);
      else if (op == "release") c._throttle_release(a, b);
      else if (op == "shutdown") c.heat_shutdown();
      else if (op == "other") ret = c._stopped_by_other(a, b);
      else if (op == "leftover") { c._stopped_now.set(a[0].s() + ":" + std::to_string(a[1].i()), a); c._continue_leftovers(); }
      else if (op == "signal") kill((pid_t)a.i(), (int)b.i());
      else if (op == "db") c.db.x(a.s(), b.items());
      else if (op == "clock") u::clock_offset += a.d();
      else if (op == "wdpid") { ret = !c._wd.is_null(); if (ret) kill((pid_t)c._wd["pid"].i(), SIGKILL); }
      else if (op == "check_jobs") c.check_jobs();
      else if (op == "wait") usleep((useconds_t)(a.d() * 1e6));
      else throw std::runtime_error("unknown step " + op);
    } catch (ApiError& e) { ret = V::arr({"ApiError", e.status, e.msg}); }
    catch (BadInput& e) { ret = V::arr({"BadInput", e.msg}); }
    catch (std::exception& e) { ret = V::arr({"exception", e.what()}); }
    usleep(20000);                                  // a signal needs a moment to show
    puts(dumps_db(V::obj({{"step", step}, {"ret", ret}, {"names", names}, {"state", snapshot(c, procs, t)}})).c_str());
    fflush(stdout);
  }
  V tables = V::obj();
  for (auto q : {"SELECT msg, level, source, private, session_id, tab_id, job_id FROM events ORDER BY id", "SELECT session_id, kind, payload FROM outbox ORDER BY id",
                 "SELECT label, state, desired, reason, exited FROM jobs ORDER BY rowid", "SELECT status, reason FROM leases ORDER BY rowid",
                 "SELECT key, value FROM kv WHERE key='fan_min_rpm'"})
    tables.set(q, c.db.q(q));
  c.heat_shutdown();
  puts(dumps_db(V::obj({{"step", V::arr({"tables"})}, {"names", names}, {"state", tables}, {"ret", proc_states(procs)}})).c_str());
  return 0;
}

static Core* held;
static int hold_mode(const V& in) {                 // jobs sliced by the real timers, one more frozen; dies by kill -9 or by "stop" on stdin
  static DB db(conf.db_path); static DB rdb(conf.db_path, true);
  static Core c(db, rdb);
  held = &c;
  for (auto& p : in["procs"].kv()) names.set("$" + p.first.s(), p.second);
  c.heat_live = true;
  V sid = c.register_session(V::obj({{"name", "hold"}}))["session_id"];
  for (auto& j : in["jobs"]) {
    V b = fill(j[1]); b.set("session_id", sid);
    names.set("$" + j[0].s(), c.create_job(b)["job_id"]);
  }
  c.heat.set("level", in["level"]);
  for (auto& f : in["freeze"]) { V j = c.job(names["$" + f.s()]), x = c._authority(j); if (!c._freeze_job(j, x[0], x[1], x[2])) puts("not frozen"); }
  static std::function<void()> tick = [] {
    try { held->_throttle_sync(); held->throttle_kick(); } catch (...) { puts("error"); }
    printf("%s\n", dumps_db(V::arr({held->_wd["pid"], held->_stopped_now ? 1 : 0, held->_slice.running})).c_str());
    fflush(stdout);
    loop::after(1, tick);
  };
  loop::post(tick);
  if (in["child"]) loop::after(1.5, [] {            // another child, started while a watchdog is there: it must not keep its pipe open
    int pid = fork();
    if (pid == 0) { close(1); execl("/bin/sleep", "sleep", "300", nullptr); _exit(1); }
    printf("{\"child\": %d}\n", pid); fflush(stdout);
  });
  if (in["plan_off_after"]) loop::after(in["plan_off_after"].d(), [] { held->heat.set("level", 0); });
  if (in["shutdown_after"]) loop::after(in["shutdown_after"].d(), [] { held->heat_shutdown(); loop::stop(); });
  int r = loop::run();
  puts(dumps_db(V::obj({{"end", V::arr({c._stopped_now, c._frozen, c._throttled})}})).c_str());
  return r;
}

#ifndef HAVE_CONF
Conf conf;
#endif
int main(int c, char** v) {
  str mode = c > 1 ? v[1] : "", in; char b[65536]; ssize_t n;
  while ((n = read(0, b, sizeof b)) > 0) in.append(b, n);
  V a = parse_json(in);
  conf.home = getenv("HOME");
  if (mode == "proc") return proc_mode(a["pids"], a["pgids"]);
  conf.base = conf.data = a["home"].s(); conf.log_dir = conf.data + "/logs"; conf.run_dir = conf.data + "/run"; conf.db_path = conf.data + "/state.db";
  conf.port = 7806; conf.isolated = true; conf.allow_keychain = conf.allow_kaggle = conf.allow_fanwatch = false;
  try { return mode == "seq" ? seq_mode(a) : mode == "hold" ? hold_mode(a) : 2; }
  catch (std::exception& e) { fprintf(stderr, "%s\n", e.what()); }
  catch (ApiError& e) { fprintf(stderr, "ApiError %d %s\n", e.status, e.msg.c_str()); }
  catch (BadInput& e) { fprintf(stderr, "BadInput %s\n", e.msg.c_str()); }
  return 3;
}
