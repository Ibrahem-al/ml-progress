// The C++ side of jobs_check.py: Core methods over JSON lines on stdin/stdout. [fn, args...] -> {"r": value} | {"e": [status, message]}
#include "../src/core.h"
#include "../src/loop.h"
#include "../src/sys.h"
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <map>
#include <sys/event.h>
#include <unistd.h>

// Stand-ins while another module is not there yet (weak: the real one wins).
#define W __attribute__((weak))
W Conf conf;
namespace u {
W double clock_offset = 0;
W V now() { timespec t; clock_gettime(CLOCK_REALTIME, &t); return V(t.tv_sec + t.tv_nsec / 1e9 + clock_offset); }
W double mono() { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1e9 + clock_offset; }
W void log(const char* level, const str& msg) { fprintf(stderr, "%s %s\n", level, msg.c_str()); }
}
namespace sys { W V sample(bool) { V s = parse_json(str(getenv("SAMPLE"))); s.set("ts", u::now()); return s; } W V test_sample; }

using A = std::vector<V>;
static V at(const A& a, size_t n, const V& d = V()) { return n < a.size() ? a[n] : d; }

int main(int, char** v) {                          // <home> <db> <port>
  // what this program does with signals for itself must not reach the jobs it starts
  for (int g : {SIGPIPE, SIGTERM, SIGINT, SIGHUP, SIGCHLD}) signal(g, g == SIGCHLD ? SIG_DFL : SIG_IGN);
  sigset_t held;
  sigemptyset(&held); sigaddset(&held, SIGUSR1); sigaddset(&held, SIGTERM);
  sigprocmask(SIG_BLOCK, &held, nullptr);
  const char* kg = getenv("MLP_ALLOW_KAGGLE");
  conf.data = v[1]; conf.db_path = v[2]; conf.port = atoi(v[3]);
  conf.log_dir = conf.data + "/logs"; conf.run_dir = conf.data + "/run"; conf.base = conf.data + "/base"; conf.home = getenv("HOME");
  conf.isolated = conf.test = true;
  conf.allow_keychain = conf.allow_fanwatch = false;
  conf.allow_kaggle = kg && !strcmp(kg, "1");
  sys::test_sample = parse_json(str(getenv("SAMPLE")));
  DB db(v[2]); DB rdb(v[2], true);
  conf.isolated = !getenv("LEGACY");
  Core c(db, rdb);
  conf.isolated = true;
  std::map<str, std::function<V(const A&)>> f;
#define M0(n) f[#n] = [&](const A&) { return c.n(); }
#define M1(n) f[#n] = [&](const A& a) { return c.n(at(a, 0)); }
#define M2(n) f[#n] = [&](const A& a) { return c.n(at(a, 0), at(a, 1)); }
#define M3(n) f[#n] = [&](const A& a) { return c.n(at(a, 0), at(a, 1), at(a, 2)); }
#define J1(n) f[#n] = [&](const A& a) { return c.n(c.job(at(a, 0))); }                       // takes a job row
  M1(update_settings); M1(register_session); M2(heartbeat); M1(end_session); M1(create_job); M2(explain_job); M1(set_capacity);
  M1(request_lease); M0(schedule); M0(reap); M0(check_jobs); M1(cancel); M2(report_state); M2(progress); M0(on_startup);
  M1(relaunch_tick); M1(_never_fits); M1(_mac_jobs_words); M1(kaggle_target); M2(kaggle_own_output); M3(kaggle_wait);
  M2(release_job_leases); M1(_group_state); M2(_private_inputs); M1(clean_cwd); M1(reason_words); M0(archived_listen_jobs);
  M1(_stops_tick); M1(guard_tick); M0(_linger_tick);
  J1(control); J1(_authority); J1(_gone); J1(_alive); J1(_liveness); J1(_lingering); J1(_proc_stopped); J1(reporterless); J1(_kaggle_blocked);
  J1(launch_mac_job); J1(_refuse_archived);
  f["_job_update"] = [&](const A& a) { return c._job_update(c.job(at(a, 0)), at(a, 1), at(a, 2), at(a, 3, "info"), at(a, 4, "claude"), at(a, 5, false)); };
  f["_pid_fields"] = [&](const A& a) { return c._pid_fields(c.job(at(a, 0)), at(a, 1)); };
  f["_linger_fields"] = [&](const A& a) { return c._linger_fields(c.job(at(a, 0)), at(a, 1), at(a, 2)); };
  f["request_pause"] = [&](const A& a) { return c.request_pause(at(a, 0), at(a, 1, "user"), at(a, 2, false)); };
  f["request_stop"] = [&](const A& a) { return c.request_stop(at(a, 0), at(a, 1, "user")); };
  f["request_resume"] = [&](const A& a) { return c.request_resume(at(a, 0), at(a, 1, "user")); };
  f["restore_archived"] = [&](const A& a) { return c.restore_archived(at(a, 0)); };
  f["archive_orphans"] = [&](const A& a) { return c.archive_orphans(at(a, 0, false)); };
  // of this test
  f["clock"] = [&](const A& a) { u::clock_offset += a[0].d(); return V(); };
  f["sql"] = [&](const A& a) { db.x(a[0].s(), at(a, 1).items()); return V(); };
  f["guard"] = [&](const A& a) { c.guard.set("status", at(a, 0)); return V(); };
  f["heat"] = [&](const A& a) { c.heat.set("status", at(a, 0)); return V(); };
  f["stop_at"] = [&](const A& a) { V r = c._stops[at(a, 0).s()]; r.set("asked_at", r["asked_at"].d() - at(a, 1).d()); return V(); };
  f["target"] = [&](const A& a) { c._target = at(a, 0); return V(); };
  f["clear"] = [&](const A&) { c.relay_dirty = V::obj(); c.pending_kaggle = V::obj(); return V(); };
  f["mem"] = [&](const A&) {
    V o = V::obj(), g = V::obj(), me = V::obj(), k = V::arr();
    for (auto& [j, x] : c.groups.kv()) {
      V r = x.copy();
      r.set("child", x["child"].is_null() ? V() : V::arr({x["child"]["returncode"]}));
      r.set("revoked", (bool)x["revoked"]);
      r.set("adopted", (bool)x["adopted"]);
      g.set(j, r);
    }
    for (auto& [j, x] : c._self_pids.kv()) me.set(j, V::obj({{"pid", x[0]}, {"started", x[1]}}));
    for (auto& [p, x] : c.children.kv()) k.push(V::obj({{"pid", V(atoll(p.s().c_str()))}, {"returncode", x["returncode"]}}));
    auto keys = [](const V& s) { V l = V::arr(); for (auto& p : s.kv()) l.push(V(p.first)); return l; };
    o.set("groups", g); o.set("self", me); o.set("children", k); o.set("stops", c._stops); o.set("why", c._relaunch_why);
    V held = V::arr();        // (see jobs_check.py)
    for (auto& [j, f] : c._frozen.kv()) {
      bool gone = bool(Core::_stop_target_gone(V::arr({f["kind"], f["pid"]}), f["started"]));
      for (auto& e : f["extra"]) gone = gone && bool(Core::_stop_target_gone(V::arr({"pid", e[0]}), e[1]));
      if (!gone) held.push(V(j));
    }
    o.set("frozen", held); o.set("relay_dirty", keys(c.relay_dirty)); o.set("pending_kaggle", keys(c.pending_kaggle));
    o.set("throttled", keys(c._throttled)); o.set("owed", (bool)c._owed); o.set("relaunching", (bool)c._relaunching); o.set("target", c._target);
    o.set("lease_local", keys(c._lease_local));
    return o;
  };
  auto answer = [](const V& out) { puts(dumps(out).c_str()); fflush(stdout); };
  auto handle = [&](const str& line) {
    V in = parse_json(line), out = V::obj();
    A a(in.begin() + 1, in.end());
    if (in[0] == V("kaggle_push"))
      return c.kaggle_push_async(at(a, 0).s(), at(a, 1).i(), [answer](V ok, str msg) { answer(V::obj({{"r", V::arr({ok, msg})}})); });
    try {
      auto it = f.find(in[0].s());
      if (it == f.end()) throw std::runtime_error("no such function in the test: " + in[0].s());
      out.set("r", it->second(a));
    } catch (ApiError& e) { out.set("e", V::arr({e.status, e.msg})); }
    catch (BadInput& e) { out.set("e", V::arr({400, "bad input"})); }
    catch (std::exception& e) { out.set("e", V::arr({500, replace_all(e.what(), "sqlite: ", "")})); }
    answer(out);
  };
  static std::function<void(const str&)> on_line;
  on_line = handle;
  loop::Source in;
  in.fn = [](loop::Source*, const kevent64_s&) {
    static str buf;
    char b[65536];
    ssize_t n = read(0, b, sizeof b);
    if (n <= 0) return loop::stop();
    buf.append(b, n);
    for (size_t i; (i = buf.find('\n')) != str::npos;) { str l = buf.substr(0, i); buf.erase(0, i + 1); on_line(l); }
  };
  loop::ctl(&in, 0, EVFILT_READ, EV_ADD);
  return loop::run();
}
