// The C++ side of leases_check.py: reads one operation per line (JSON) on stdin, carries it out on a fresh Core and prints
// what it returned, the in-memory state it left and every database row that changed. usage: leases_check <db path>
// leases_check --plans <copy of a big database>: runs the periodic work on it and reports what every statement costs.
#include "../src/core.h"
#include "../src/sys.h"
#include <csignal>
#include <cstdio>
#include <cstring>
#include <iostream>
#include <map>
#include <spawn.h>
#include <sqlite3.h>
#include <sys/wait.h>
#include <unistd.h>
extern char** environ;


static V vars = V::obj();
// "$name" -> a saved value; {"$t": x} -> now() + x
static V fill(const V& v) {
  if (v.is_str() && v.s().size() > 1 && v.s()[0] == '$') return vars[v.s().substr(1)];
  if (v.is_arr()) { V o = V::arr(); for (auto& x : v) o.push(fill(x)); return o; }
  if (v.is_obj()) {
    if (v.has("$t")) return V(u::now().d() + v["$t"].d());
    V o = V::obj(); for (auto& p : v.kv()) { V k = fill(V(p.first)); o.set(pstr(k), fill(p.second)); } return o;
  }
  return v;
}
static Args args(const V& a) { Args o; for (auto& x : a) o.push_back(x); return o; }
static V keys(const V& s) { std::map<str, int> m; for (auto& p : s.kv()) m[p.first.s()]; V o = V::arr(); for (auto& p : m) o.push(p.first); return o; }

static V call(Core& c, const str& f, const V& a) {
  auto b = [&](int i, V d = V(false)) { return a.size() > (size_t)i ? a.at(i) : d; };
  if (f == "register_session") return c.register_session(a[0]);
  if (f == "heartbeat") { V r = c.heartbeat(a[0], a[1]); r.pop("server_time"); return r; }
  if (f == "end_session") return c.end_session(a[0]);
  if (f == "set_priority") return c.set_priority(a[0], a[1]);
  if (f == "create_job") { V r = c.create_job(a[0]); r.pop("job_token"); return r; }
  if (f == "report_state") { V r = c.report_state(a[0], a[1]); r.pop("server_time"); return r; }
  if (f == "progress") { V r = c.progress(a[0], a[1]); return V(); }
  if (f == "request_pause") return c.request_pause(a[0], b(1, "user"), b(2));
  if (f == "request_stop") return c.request_stop(a[0], b(1, "user"));
  if (f == "request_resume") return c.request_resume(a[0], b(1, "user"));
  if (f == "cancel") return c.cancel(a[0]);
  if (f == "check_jobs") return c.check_jobs();
  if (f == "update_settings") return c.update_settings(a[0]);
  if (f == "set_capacity") return c.set_capacity(a[0]);
  if (f == "add_note") return c.add_note(a[0], a[1]);
  if (f == "inbox") return c.inbox(a[0], b(1, V(true)));
  if (f == "request_lease") return c.request_lease(a[0]);
  if (f == "claim_lease") return c.claim_lease(a[0], a[1]);
  if (f == "release_lease") return a.size() > 1 ? c.release_lease(a[0], a[1]) : c.release_lease(a[0]);
  if (f == "queue") return c.queue();
  if (f == "schedule") { c.schedule(); return V(); }
  if (f == "reap") { c.reap(); return V(); }
  if (f == "housekeeping") return c.housekeeping(b(0));
  if (f == "guard_tick") { c.guard_tick(a[0]); return V(); }
  if (f == "_can_grant") return c._can_grant(a[0], a[1], b(2, V()));
  if (f == "_admit") return c._admit(a[0], a[1], b(2, V()));
  if (f == "_promised_gb") return c._promised_gb(a[0], b(1, V(true)));
  if (f == "_job_rss_gb") return V(!c._job_rss_gb(c.job(a[0])).is_null());
  if (f == "_lease_job_alive") return c._lease_job_alive(c.db.one("SELECT * FROM leases WHERE id=?", {a[0]}));
  if (f == "_coop_running") return c._coop_running(c.job(a[0]));
  if (f == "_nobody_there") return c._nobody_there(c.job(a[0]));
  if (f == "_guard_target") return c._guard_target();
  if (f == "_signal_job") return c._signal_job(a[0], c._stops.get(a[0].s()).or_(a[1]), V(0));      // signal 0: every check, no signal
  if (f == "archive_orphans") return c.archive_orphans(b(0));
  if (f == "restore_archived") return c.restore_archived(a[0], b(1, "user"));
  if (f == "sweep_blocked") return lifecycle::sweep_blocked(c, u::now());
  if (f == "listen_jobs") { V o = V::arr(); for (auto& j : lifecycle::listen_jobs(c)) o.push(j["id"]); return o; }
  if (f == "verdicts") {
    V o = V::arr(), leased = V::obj();
    for (auto& l : c.db.q("SELECT job_id FROM leases WHERE status IN ('granted','queued') AND COALESCE(job_id,'') != ''")) sadd(leased, l["job_id"]);
    for (auto& j : c.db.q("SELECT * FROM jobs ORDER BY rowid"))
      o.push(V::arr({j["id"], lifecycle::orphan_verdict(c, j, j["session_id"] ? c.session(j["session_id"], V(false)) : V(), leased, u::now())}));
    return o;
  }
  if (f == "_ago") return lifecycle::_ago(a[0]);
  throw std::runtime_error("no such function: " + f);
}

static V memory(Core& c) {
  V stops = V::obj(), groups = V::obj();
  for (auto& p : c._stops.kv()) stops.set(p.first, p.second);
  for (auto& p : c.groups.kv())
    groups.set(p.first, V::arr({p.second["pgid"], p.second["started"], V((bool)p.second["revoked"]), V(!p.second["child"].is_null())}));
  V m = V::obj({{"guard", c.guard}, {"stops", stops}, {"groups", groups}, {"target", c._target}, {"asked", keys(c._guard_asked)},
                {"owed", c._owed}, {"bad", c._guard_bad}, {"good", c._guard_good}, {"ram", c._guard_ram}, {"local", keys(c._lease_local)},
                {"why", keys(c._relaunch_why)}, {"kaggle", keys(c.pending_kaggle)}, {"frozen", keys(c._frozen)}, {"self", keys(c._self_pids)},
                {"rss", keys(c._rss)}, {"doc_step", keys(c._doc_step)}, {"flag_last", keys(c._flag_last)}, {"relay", keys(c.relay_dirty)},
                {"history", c.mac_history}, {"dirty", V(c.dirty)}});
  c.dirty = false;
  return m;
}

struct Cost { long long runs = 0, scanned = 0, steps = 0; };
static std::map<str, Cost> costs;
static int profile(unsigned, void*, void* st, void*) {
  auto* q = (sqlite3_stmt*)st; Cost& c = costs[sqlite3_sql(q)];
  c.runs++; c.scanned += sqlite3_stmt_status(q, SQLITE_STMTSTATUS_FULLSCAN_STEP, 1); c.steps += sqlite3_stmt_status(q, SQLITE_STMTSTATUS_VM_STEP, 1);
  return 0;
}
static int plans(const char* path) {
  sys::test_sample = V::obj({{"cores", 10}, {"ram_total_gb", 64.0}, {"ram_available_gb", 40.0}, {"swap_used_mb", 100.0}, {"pressure", "normal"}});
  DB db(path), rdb(path, true);
  Core c(db, rdb);
  c.ensure_indexes();
  c.started_at = c.last_wake_at = V(u::now().d() - 3600);
  sqlite3_trace_v2(db.h, SQLITE_TRACE_PROFILE, profile, nullptr);
  auto run = [&](const char* name, int n, const std::function<void()>& f) {
    costs.clear();
    auto cpu = [] { return clock_gettime_nsec_np(CLOCK_PROCESS_CPUTIME_ID) / 1e3; };
    double t = cpu();
    for (int i = 0; i < n; i++) f();
    t = (cpu() - t) / n;
    long long st = 0; for (auto& p : costs) st += p.second.runs;
    printf("%-14s %9.1f us CPU, %.1f statements\n", name, t, (double)st / n);
    for (auto& p : costs) if (p.second.scanned / p.second.runs > 500)
      printf("   scans %lld rows each time, %lld x: %.150s\n", p.second.scanned / p.second.runs, p.second.runs, p.first.c_str());
  };
  run("first reap", 1, [&] { c.reap(); });
  run("guard_tick", 100, [&] { c.guard_tick(sys::sample()); });
  run("schedule", 100, [&] { c.schedule(); });
  run("reap", 20, [&] { c.reap(); });
  run("reap + sweep", 5, [&] { c._archive_at = V(0); c.reap(); });
  run("check_jobs", 20, [&] { c.check_jobs(); });
  run("heat_tick", 20, [&] { c.heat_tick(); });
  run("periodic", 5, [&] { c.periodic_checks(); });
  run("housekeeping", 1, [&] { c.housekeeping(V(true)); });
  run("housekeeping", 3, [&] { c.housekeeping(V(true)); });
  return 0;
}

int main(int argc, char** argv) {
  if (argc > 2 && !strcmp(argv[1], "--plans")) return plans(argv[2]);
  setvbuf(stdout, nullptr, _IOLBF, 0);
  conf.db_path = argv[1];
  conf.home = conf.data = str(argv[1]) + ".home";
  conf.log_dir = conf.data + "/logs"; conf.run_dir = conf.data + "/run";
  conf.port = 7805; conf.isolated = true;
  conf.allow_keychain = conf.allow_kaggle = conf.allow_fanwatch = false;
  sys::test_sample = V::obj({{"cores", 1}});      // (every sample here is a scripted one)
  DB db(argv[1]), rdb(argv[1], true);
  Core c(db, rdb);
  c.ensure_indexes();
  vars.set("me", V((int)getpid())); vars.set("parent", V((int)getppid())); vars.set("mygroup", V((int)getpgrp()));
  printf("%s\n", dumps_db(V::obj({{"t0", u::now()}, {"pids", V::arr({vars["me"], vars["parent"], vars["mygroup"]})}})).c_str());
  std::map<str, str> was;
  const char* tables[] = {"sessions", "jobs", "leases", "flags", "outbox", "events", "capacity", "settings", "kv", "quarantine"};
  str line;
  while (std::getline(std::cin, line)) {
    V op = parse_json(line), res;
    const str& kind = op["op"].s();
    try {
      if (kind == "call") {
        res = call(c, op["f"].s(), fill(op["a"]));
        if (op["save"]) vars.set(op["save"].s(), res[op["path"].s()]);
      } else if (kind == "sql") {
        V a = fill(op["a"]);
        db.x(op["q"].s(), args(a));
      } else if (kind == "clock") u::clock_offset += op["s"].d();
      else if (kind == "mac") { V m = c.mac.copy(); m.update(op["v"]); c.mac = m; }
      else if (kind == "set") {
        const str& k = op["k"].s(); V v = fill(op["v"]);
        if (k == "mac_awake") c.mac_awake = v; else if (k == "last_wake_at") c.last_wake_at = v; else if (k == "started_at") c.started_at = v;
        else if (k == "auto_archive") c.auto_archive = v; else if (k == "heat") c.heat.set("status", v); else if (k == "guard") c.guard.set("status", v);
        else if (k == "pending_kaggle") sadd(c.pending_kaggle, v); else if (k == "frozen") c._frozen.set(v.s(), V::obj());
        else if (k == "unfrozen") c._frozen.pop(v.s());
        else if (k == "rss") c._rss.set(v[0].s(), V::arr({u::now(), v[1]})); else if (k == "doc_step") c._doc_step.set(v[0].s(), V::arr({1, v[1]}));
        else if (k == "flag_last") c._flag_last.set(v[0].s(), v[1]); else if (k == "drains") { c._drains_ok = v[0]; c._drain_seen.set(v[1].s(), V::arr({v[2], v[3]})); }
        else if (k == "why") c._relaunch_why.set(v.s(), V::obj({{"actor", ""}, {"src", "claude"}, {"key", V()}}));
        else if (k == "stop") { V r = c._stops.get(v[0].s()); r.update(v[1]); } else if (k == "self") c._self_pids.set(v[0].s(), v[1]);
        else if (k == "fans") c.fans = v; else throw std::runtime_error("no such attribute: " + k);
      } else if (kind == "spawn") {
        std::vector<char*> av; for (auto& x : op["cmd"]) av.push_back((char*)x.c()); av.push_back(nullptr);
        posix_spawnattr_t at; posix_spawnattr_init(&at);
        if (op["group"]) { posix_spawnattr_setflags(&at, POSIX_SPAWN_SETPGROUP); posix_spawnattr_setpgroup(&at, 0); }
        pid_t p = 0; if (posix_spawnp(&p, av[0], nullptr, &at, av.data(), environ)) throw std::runtime_error("spawn failed");
        usleep(80000);
        vars.set(op["as"].s(), V((int)p)); vars.set(op["as"].s() + "_t", u::proc_started(V((int)p)));
      } else if (kind == "kill") kill((pid_t)vars[op["p"].s()].i(), (int)op["sig"].i());
      else if (kind == "wait") {                        // up to 5 s for a process of ours to end -> how it ended
        int st = 0; pid_t p = (pid_t)vars[op["p"].s()].i(), r = 0;
        for (int i = 0; i < 100 && r == 0; i++) { r = waitpid(p, &st, WNOHANG); if (!r) usleep(50000); }
        res = r == p ? V(WIFSIGNALED(st) ? -WTERMSIG(st) : WEXITSTATUS(st)) : V("still there");
      } else if (kind == "wait_group") {                // ...for every member of a job's group
        V g = c.groups.get(fill(op["j"]).s())["pgid"];
        int i = 0; for (; i < 100 && u::group_members(g); i++) usleep(50000);
        res = V(i < 100);
      } else if (kind == "members") res = V(!!u::group_members(c.groups.get(fill(op["j"]).s())["pgid"]));
      else if (kind == "var") vars.set(op["k"].s(), fill(op["v"]));
      else if (kind == "varq") vars.set(op["k"].s(), db.count(op["q"].s(), args(fill(op["a"]))));
      else throw std::runtime_error("no such op: " + kind);
      res = V::obj({{"r", res}});
    } catch (ApiError& e) { res = V::obj({{"err", V::arr({e.status, e.msg})}});
    } catch (BadInput& e) { res = V::obj({{"err", "bad input"}});
    } catch (std::exception& e) { res = V::obj({{"err", str("exception: ") + e.what()}}); }
    V changed = V::arr();
    std::map<str, str> is;
    for (auto t : tables) db.each(str("SELECT rowid AS rid, * FROM ") + t + " ORDER BY rowid", {}, [&](V& r) {
      str k = str(t) + " " + pstr(r.pop("rid")), s = dumps_db(r);
      if (was[k] != s) changed.push(V::arr({t, r}));
      was.erase(k); is[k] = s; return true;
    });
    for (auto& p : was) changed.push(V::arr({p.first.substr(0, p.first.find(' ')), "deleted"}));
    was.swap(is);
    V vs = kind == "spawn" ? V::obj({{"pid", vars[op["as"].s()]}}) : V();
    printf("%s\n", dumps_db(V::obj({{"op", res}, {"mem", memory(c)}, {"db", changed}, {"pids", vs}})).c_str());
  }
}
