// The native half of progress_check.py: runs its scripted scenarios, each on a fresh database, and prints one JSON line per
// step (return value or exception, the database, the state in memory). progress_check.py runs the same script in Python.
//   progress_check <temp dir> <script.json>
// Build (B: the object dir of `make`): clang++ -std=c++20 -Os -o $B/progress_check tests/progress_check.cpp $(ls $B/*.o | grep -v /main.o) \
//   -lsqlite3 -framework IOKit -framework CoreFoundation
#include "../src/core.h"
#include "../src/sys.h"
#include <cerrno>
#include <csignal>
#include <cstdio>
#include <memory>
#include <fcntl.h>
#include <spawn.h>
#include <sys/time.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
extern char** environ;

static V vars;
static double vt;                                  // the scripted time, which only moves between steps...
extern "C" int gettimeofday(struct timeval* __restrict t, void* __restrict) {      // ...because these stand in for libSystem's in this program
  double s = std::floor(vt); t->tv_sec = (time_t)s; t->tv_usec = (suseconds_t)std::llround((vt - s) * 1e6);
  if (t->tv_usec >= 1000000) { t->tv_sec++; t->tv_usec -= 1000000; }
  return 0;
}
extern "C" uint64_t clock_gettime_nsec_np(clockid_t) { return (uint64_t)(vt * 1e9); }
static std::vector<pid_t> kids;

static V subst(const V& v) {
  if (v.is_str() && v.s().size() > 1 && v.s()[0] == '$') { if (!vars.has(v.s().substr(1))) throw std::runtime_error("no " + v.s()); return vars[v.s().substr(1)]; }
  if (v.is_arr()) { V o = V::arr(); for (auto& x : v) o.push(subst(x)); return o; }
  if (v.is_obj()) {
    if (v.size() == 1 && v.has("$t")) return V(vt + v["$t"].d());
    V o = V::obj(); for (auto& p : v.kv()) o.set(p.first, subst(p.second)); return o;
  }
  return v;
}
static pid_t start_sleeper(bool stubborn) {
  posix_spawnattr_t a; posix_spawnattr_init(&a); posix_spawnattr_setflags(&a, POSIX_SPAWN_SETSID);
  char* const plain[] = {(char*)"/bin/sleep", (char*)"300", nullptr};
  char* const deaf[] = {(char*)"/bin/sh", (char*)"-c", (char*)"trap \"\" TERM; while :; do /bin/sleep 300; done", nullptr};
  char* const* argv = stubborn ? deaf : plain;
  pid_t p = 0; if (posix_spawn(&p, argv[0], nullptr, &a, argv, environ)) abort();
  posix_spawnattr_destroy(&a); kids.push_back(p);
  if (stubborn) usleep(50000);                     // until its trap is set
  return p;
}
static void kill_kid(pid_t p) {
  for (size_t n = 0; n < kids.size(); n++) if (kids[n] == p) {
    if (kill(-p, SIGKILL)) kill(p, SIGKILL);
    waitpid(p, nullptr, 0); kids.erase(kids.begin() + n);
    for (int k = 0; k < 500 && (kill(-p, 0) == 0 || errno == EPERM); k++) usleep(2000);      // the rest of its group too
    return;
  }
}
static void settle() {                             // what the coordinator has signalled gets time to die; then it is reaped
  usleep(80000);
  for (size_t n = 0; n < kids.size();) if (waitpid(kids[n], nullptr, WNOHANG) == kids[n]) kids.erase(kids.begin() + n); else n++;
}
static V keys(const V& o) { V a = V::arr(); for (auto& p : o.kv()) a.push(V(p.first)); return a; }

static V step(Core& c, DB& db, std::unique_ptr<DB>& other, const V& o) {
  const str op = o["op"].s();
  auto a = [&](const char* k) { return subst(o[k]); };
  const V jid = o.has("jid") ? a("jid") : V(), b = o.has("b") ? a("b") : V(), relay = V((bool)o["relay"]);
  V r;
  if (op == "clock") { vt += o["s"].d(); return r; }
  if (op == "spawn") return V((int)start_sleeper((bool)o["stubborn"]));
  if (op == "kill") { kill_kid((pid_t)a("p").i()); return r; }
  if (op == "settle") { settle(); return r; }
  if (op == "sql") { V args = a("args"); db.x(o["sql"].s(), args.items()); return r; }
  if (op == "lock") { other = std::make_unique<DB>(db.path); other->x("BEGIN IMMEDIATE"); return r; }
  if (op == "unlock") { other->x("ROLLBACK"); other.reset(); return r; }
  if (op == "guard") { c.guard.set("status", o["status"]); return r; }
  if (op == "heat") { c.heat.set("status", o["status"]); return r; }
  if (op == "unpend") { sdel(c.pending_kaggle, jid); return r; }
  if (op == "clean") { c.relay_dirty = V::obj(); return r; }
  if (op == "session") return c.register_session(b);
  if (op == "end_session") return c.end_session(a("sid"));
  if (op == "heartbeat") return c.heartbeat(a("sid"), b);
  if (op == "tab") return c.create_tab(b);
  if (op == "create") return c.create_job(b);
  if (op == "lease") return c.request_lease(b);
  if (op == "settings") { c.update_settings(b); return r; }
  if (op == "report") return c.report_state(jid, b, relay);
  if (op == "progress") return c.progress(jid, b, relay);
  if (op == "cancel") return c.cancel(jid);
  if (op == "pause") return c.request_pause(jid, o.get("reason", "user"), V((bool)o["exit"]));
  if (op == "stop") return c.request_stop(jid, o.get("reason", "user"));
  if (op == "resume") return c.request_resume(jid, o.get("actor", "user"));
  if (op == "stop_after") return o["old"] ? c.stop_after_epoch(jid) : c.stop_after_save(jid);
  if (op == "pause_all") return c.pause_all();
  if (op == "resume_all") return c.resume_all();
  if (op == "check_jobs") return c.check_jobs();
  if (op == "check_silent") return c.check_silent();
  if (op == "stops_tick") { c._stops_tick(V(false)); return r; }
  if (op == "on_sleep") { r = c.on_sleep(); vars.set("waiting", r); return r; }
  if (op == "finish_sleep") return c.finish_sleep(vars["waiting"]);
  if (op == "check_awake") return c.check_awake();
  if (op == "on_wake") return o.has("why") ? c.on_wake(o["why"]) : c.on_wake();
  if (op == "drain") return o.has("jobs") ? c.drain_pass(o["ok"], a("jobs")) : c.drain_pass(o["ok"]);
  if (op == "final") return c.final_drained(a("jobs"));
  if (op == "relay") return c.apply_relay_items(jid, a("items"), o["which"]);
  if (op == "view") {
    const V j = c.job(jid);
    return V::obj({{"control", c.control(j)}, {"min_restore_step", c.min_restore_step(j)}, {"expected", c._expected(j)}, {"drained", c._drained_since(j)},
                   {"silent", V(!c._silent_for(j).is_null())}, {"silent_user", V(!c._silent_for(j, V(false)).is_null())}});
  }
  throw std::runtime_error("unknown op " + op);
}

static V dump_db(DB& db, V& seen) {
  V out = V::obj();
  for (auto t : {"jobs", "leases", "flags", "sessions", "kv"}) out.set(t, db.q(str("SELECT * FROM ") + t + " ORDER BY rowid"));
  for (auto t : {"events", "outbox", "metrics", "quarantine"}) {
    V rows = db.q(str("SELECT * FROM ") + t + " WHERE id > ? ORDER BY id", {V(seen[t].i())});
    if (rows) { seen.set(t, rows[(int)rows.size() - 1]["id"]); out.set(t, rows); }
  }
  return out;
}
static V memory(Core& c) {
  V stops = V::obj();
  for (auto& p : c._stops.kv()) stops.set(p.first, V::arr({p.second["stage"], V((bool)p.second["force_now"]), p.second["kind"], p.second["asked_at"], p.second["at"]}));
  V self = V::arr(), exits = V::arr();
  for (auto& p : c._self_pids.kv()) self.push(V::arr({V(p.first), p.second[0]}));
  for (auto& p : c._wrapper_exits.kv()) exits.push(V::arr({V(p.first), p.second[0], p.second[1]}));
  return V::obj({{"relay_dirty", keys(c.relay_dirty)}, {"pending_kaggle", keys(c.pending_kaggle)}, {"why", keys(c._relaunch_why)},
                 {"frozen", keys(c._frozen)}, {"doc_step", c._doc_step}, {"drain_seen", c._drain_seen}, {"drains_ok", c.drains_ok()},
                 {"wrapper_exits", exits}, {"mac_awake", V((bool)c.mac_awake)}, {"stops", stops}, {"self", self},
                 {"groups", keys(c.groups)}, {"last_wake_at", c.last_wake_at}});
}

int main(int argc, char** argv) {
  if (argc != 3) return 2;
  const str dir = argv[1];
  conf.home = conf.data = dir; conf.log_dir = dir + "/logs"; conf.run_dir = dir + "/run"; conf.db_path = dir + "/state.db";
  conf.port = 7804; conf.isolated = true; conf.allow_keychain = conf.allow_kaggle = conf.allow_fanwatch = false;
  str text; { FILE* f = fopen(argv[2], "rb"); char buf[65536]; size_t n; while ((n = fread(buf, 1, sizeof buf, f)) > 0) text.append(buf, n); fclose(f); }
  const V script = parse_json(text);
  const double t0 = script["t0"].d();
  sys::test_sample = script["mac"];
  int no = 0;
  for (auto& sc : script["scenarios"]) {
    vars = V::obj(); vt = t0;
    {
      DB db(dir + "/n" + std::to_string(no) + ".db"), rdb(db.path, true);
      Core c(db, rdb);
      c.mac = script["mac"].deepcopy();
      std::unique_ptr<DB> other;
      V seen = V::obj();
      int n = 0;
      for (auto& o : sc["ops"]) {
        V line = V::obj({{"sc", no}, {"n", n++}});
        vt += 0.237;
        try {
          V r = step(c, db, other, o);
          if (o.has("as")) vars.set(o["as"].s(), r.is_obj() ? r[o["key"].s()] : r);
          line.set("ret", r);
        } catch (const ApiError& e) { line.set("err", fmt("ApiError %d ", e.status) + e.msg);
        } catch (const BadInput& e) { line.set("err", "BadInput " + e.msg);
        } catch (const std::exception& e) { line.set("err", str("Error ") + e.what()); }
        line.set("db", dump_db(db, seen));
        line.set("mem", memory(c));
        line.set("vars", vars);
        puts(dumps(line).c_str()); fflush(stdout);
      }
      for (auto& id : keys(c._frozen)) c._unfreeze_job(id);
      try { c.heat_shutdown(); } catch (const std::exception&) {}
    }
    while (!kids.empty()) kill_kid(kids[0]);
    no++;
  }
}
