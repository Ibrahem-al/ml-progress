// Jobs: records, process identity and signal authority, pause/stop/resume, relaunch admission, Kaggle re-pushes.
#include "core.h"
#include "loop.h"
#include <CommonCrypto/CommonDigest.h>
#include <Availability.h>
#include <cerrno>
#include <climits>
#include <csignal>
#include <cstdlib>
#include <cstring>
#include <algorithm>
#include <fcntl.h>
#include <pwd.h>
#include <spawn.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

extern char** environ;
using Fields = std::initializer_list<std::pair<const char*, V>>;

namespace {
bool is(const V& v, const char* s) { return v.is_str() && v.s() == s; }
bool is_true(const V& v) { return v.is_bool() && v.b_; }                  // "v is True"
V with(const V& base, Fields l) {                                         // dict(base, k=v, ...)
  V f = base.copy();
  for (auto& p : l) f.set(p.first, p.second);
  return f;
}
void hashable(const V& v) { if (v.is_arr() || v.is_obj()) throw BadInput{v.is_arr() ? "unhashable type: 'list'" : "unhashable type: 'dict'"}; }
str usub_tail(const str& s, size_t n) { size_t k = ulen(s); return k > n ? usub(s, k - n) : s; }     // s[-n:]

V py_int(const V& v) {                                                    // int(v)
  if (!v.is_str()) {
    if (v.is_num() || v.is_bool()) return V((long long)v.i());
    throw BadInput{"int() argument must be a string, a bytes-like object or a number"};
  }
  str s = strip(v.s()), d;
  size_t i = !s.empty() && (s[0] == '+' || s[0] == '-');
  bool ok = i < s.size(), digit = false;
  for (size_t k = i; ok && k < s.size(); k++) {
    if (s[k] >= '0' && s[k] <= '9') { d += s[k]; digit = true; }
    else if (s[k] == '_' && digit && k + 1 < s.size()) digit = false;     // single underscores between digits
    else ok = false;
  }
  if (!ok) throw BadInput{"invalid literal for int() with base 10: " + prepr(v)};
  errno = 0;
  long long n = strtoll(((s[0] == '-' ? "-" : "") + d).c_str(), nullptr, 10);
  if (errno == ERANGE) throw BadInput{"Python int too large to convert to SQLite INTEGER"};
  return V(n);
}

// os.getpgid(pid); -1 = OSError
int64_t pgid_of(const V& pid) {
  int64_t p = pid.i();
  if (p > INT_MAX) throw BadInput{"signed integer is greater than maximum"};
  if (p < INT_MIN) throw BadInput{"signed integer is less than minimum"};
  return getpgid((pid_t)p);
}
// The process called setsid() and leads its own group, which is not the coordinator's or its parent's.
bool own_group(const V& pid) {
  int64_t pg = pgid_of(pid), p = pid.i();
  return pg != -1 && pg == p && p != getpgrp() && p != getpid() && p != getppid();
}

bool isdir(const str& p) {
  struct stat st;
  return p.find('\0') == str::npos && stat(p.c_str(), &st) == 0 && S_ISDIR(st.st_mode);
}
str real_path(const str& p) { char b[PATH_MAX]; return realpath(p.c_str(), b) ? str(b) : p; }
str oserr(int e, const str& path) { return fmt("[Errno %d] %s: ", e, strerror(e)) + prepr(V(path)); }
void makedirs(const str& p) {                                             // os.makedirs(p, exist_ok=True)
  if (isdir(p)) return;
  size_t cut = p.find_last_of('/');
  if (cut != str::npos && cut > 0) makedirs(p.substr(0, cut));
  if (mkdir(p.c_str(), 0777) != 0) { int e = errno; if (!isdir(p)) throw std::runtime_error(oserr(e, p)); }
}
str expanduser(const str& p) {
  if (p.empty() || p[0] != '~') return p;
  size_t cut = std::min(p.find('/'), p.size());
  str home;
  if (cut == 1) {
    if (const char* h = getenv("HOME")) home = h;
    else if (passwd* pw = getpwuid(getuid())) home = pw->pw_dir; else return p;
  } else if (passwd* pw = getpwnam(p.substr(1, cut - 1).c_str())) home = pw->pw_dir; else return p;
  while (!home.empty() && home.back() == '/') home.pop_back();
  home += p.substr(cut);
  return home.empty() ? "/" : home;
}

// shlex.split(s); false = ValueError (unbalanced quotes, or a backslash at the end)
bool shlex_split(const str& s, std::vector<str>& out) {
  str tok; bool have = false;
  for (size_t i = 0; i < s.size(); i++) {
    char c = s[i];
    if (c == ' ' || c == '\t' || c == '\r' || c == '\n') { if (have) out.push_back(tok); tok.clear(); have = false; continue; }
    have = true;
    if (c == '\\') { if (++i >= s.size()) return false; tok += s[i]; }
    else if (c == '\'' || c == '"') {
      for (i++;; i++) {
        if (i >= s.size()) return false;
        if (s[i] == c) break;
        if (c == '"' && s[i] == '\\') {
          if (++i >= s.size()) return false;
          if (s[i] != '\\' && s[i] != '"') tok += '\\';
        }
        tok += s[i];
      }
    } else tok += c;
  }
  if (have) out.push_back(tok);
  return true;
}
bool is_slug(const str& s) {                                              // ^[\w.-]+/[\w.-]+$
  size_t n = s.size() - (!s.empty() && s.back() == '\n'), slash = 0, at = 0;
  for (size_t i = 0; i < n; i++) {
    unsigned char c = s[i];
    if (c == '/') { slash++; at = i; }
    else if (!(isalnum(c) || c == '_' || c == '.' || c == '-' || c >= 0x80)) return false;
  }
  return slash == 1 && at > 0 && at + 1 < n;
}
void dump_indent(str& o, const V& v, int level) {                         // json.dump(v, f, indent=2)
  bool d = v.is_obj();
  if ((!d && !v.is_arr()) || v.empty()) { o += dumps_db(v); return; }
  str pad(2 * (level + 1), ' ');
  o += d ? "{" : "[";
  bool first = true;
  auto next = [&] { o += first ? "\n" : ",\n"; o += pad; first = false; };
  if (d) for (auto& p : v.kv()) { next(); o += dumps_db(V(p.first)) + ": "; dump_indent(o, p.second, level + 1); }
  else for (auto& x : v) { next(); dump_indent(o, x, level + 1); }
  o += "\n" + str(2 * level, ' ') + (d ? "}" : "]");
}
}  // namespace

// ------------------------------------------------------------------ records
V Core::create_job(const V& b) {
  V sid = b["session_id"];
  if (sid) session(sid);
  V backend = b["backend"].or_("mac");
  if (!is(backend, "mac") && !is(backend, "colab") && !is(backend, "kaggle"))
    throw ApiError{400, "backend must be mac, colab or kaggle"};
  bool mac_job = is(backend, "mac");
  V jid = u::new_id("j");
  V label = V(strip(u::text(b["label"].or_(jid), 200).s())).or_(jid);
  V explanation = u::job_explanation(b["explanation"], is_true(b["label_from_explanation"]) ? V() : label);
  V pid = u::fnum(b["pid"]) ? py_int(b["pid"]) : V();
  V started = pid ? u::proc_started(pid) : V();
  // "self_pid": true = mlp.py (or `mlp run`) reporting its own process (see _authority).
  // "self_pgid": true = the process called setsid() and owns its own isolated process group.
  bool is_self = pid && is_true(b["self_pid"]) && mac_job;
  bool is_pgid = is_self && is_true(b["self_pgid"]) && !started.is_null() && own_group(pid);
  V token, th;
  if (!mac_job) {
    unsigned char r[24], md[CC_SHA256_DIGEST_LENGTH];
    arc4random_buf(r, sizeof r);
    static const char A[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    str t, h;                                       // secrets.token_urlsafe(24)
    for (int i = 0; i < 24; i += 3) {
      unsigned x = r[i] << 16 | r[i + 1] << 8 | r[i + 2];
      for (int s = 18; s >= 0; s -= 6) t += A[x >> s & 63];
    }
    CC_SHA256(t.data(), (CC_LONG)t.size(), md);
    for (unsigned char c : md) h += fmt("%02x", c);
    token = t; th = h;
  }
  V total = u::fnum(b["total_steps"]);
  db.insert("jobs", V::obj({
      {"id", jid}, {"session_id", sid}, {"tab_id", b["tab_id"]}, {"backend", backend},
      {"label", label}, {"explanation", explanation}, {"state", "running"}, {"desired", "running"},
      {"managed_command", mac_job && is_true(b["managed_command"])},
      {"needs_mac", mac_job ? true : (bool)b["needs_mac"]},
      {"resume_cmd", b["resume_cmd"]}, {"checkpoint_dir", b["checkpoint_dir"]}, {"cwd", clean_cwd(b["cwd"])},
      {"pid", pid}, {"pid_started", started}, {"pid_self", is_self && !is_pgid},
      {"process_db", is_self ? _process_db : V()},
      {"launch_pgid", is_pgid ? pid : V()}, {"launch_started", is_pgid ? started : V()},
      {"job_token", token}, {"token_hash", th},
      {"total_steps", total ? V((long long)total.i()) : V()},
      {"step", 0}, {"compute_s", 0}, {"created_at", u::now()}, {"updated_at", u::now()}, {"running_since", u::now()},
      {"last_progress_at", u::now()}, {"source", u::src(b["source"])}, {"private", (bool)b["private"]}}));
  if (token) sadd(relay_dirty, jid);
  if (is_pgid) {
    groups.set(jid.s(), V::obj({{"pgid", pid}, {"started", started}, {"child", V()}, {"adopted", true}}));
  } else if (is_self && !started.is_null()) {
    _self_pids.set(jid.s(), V::arr({pid, started}));
    _attached(jid, pid, started);
  }
  event("Job '" + label.s() + "' started on " + backend.s(), "info", "claude", sid, b["tab_id"], (bool)b["private"], jid);
  V out = V::obj({{"job_id", jid}, {"state", "running"}});
  if (!explanation) out.set("explanation_needed", "Explain the purpose of this run in one sentence via PUT /jobs/" + jid.s() + "/explanation");
  if (token) out.set("job_token", token);
  return out;
}

V Core::explain_job(const V& jid, const V& b) {
  V j = job(jid);
  if (b.has("session_id") && b["session_id"] != j["session_id"]) throw ApiError{400, "job does not belong to this session"};
  V why = u::job_explanation(b["explanation"], j["label"]);
  if (!why) throw ApiError{400, "Explain why the job is running in your own words, separately from its label."};
  // Editing context is not evidence of liveness, a state transition or a new report.
  db.update("jobs", "id", jid, V::obj({{"explanation", why}}));
  changed();
  return V::obj({{"ok", true}, {"job_id", jid}, {"explanation", why}});
}

// A job's launch directory as it is recorded: an absolute path, or nothing.
V Core::clean_cwd(const V& v) {
  return v.is_str() && !v.empty() && (long long)ulen(v.s()) <= MAX_CWD && v.s()[0] == '/' ? v : V();
}

V Core::control(const V& j) {
  // expected_step: the last step the coordinator knows of. A process that starts and finds no checkpoint although
  // this is above 0 reports resumed_from_step 0 and waits (progress holds the job) until the user's Resume sets
  // fresh_start. One that resumes from a checkpoint far behind it is held the same way until Resume sets
  // accept_older (_check_resume). throttle: how far the fan limit slows the job right now (0-5): mlp.py leaves the
  // time it spent slowed out of its step timing.
  return V::obj({{"job_id", j["id"]}, {"state", j["state"]}, {"desired", j["desired"].or_("running")},
                 {"reason", j["reason"]}, {"exit_after_save", (bool)j["exit_after_save"]},
                 {"stop_after_epoch", (bool)j["stop_after_epoch"]}, {"stop_after_save", (bool)j["stop_after_epoch"]},
                 {"cancel", (bool)j["cancel_requested"]},
                 {"expected_step", (long long)j["step"].near()}, {"fresh_start", (bool)j["fresh_start"]},
                 {"accept_older", (bool)j["accept_older"]}, {"throttle", throttle_of(j["id"])},
                 {"min_restore_step", min_restore_step(j)}});
}

V Core::_job_update(const V& j, const V& fields_, const V& note, const V& level, const V& source, const V& private_) {
  V fields = fields_;
  fields.set("updated_at", u::now());
  if (is(fields["state"], "paused") || is(fields["state"], "needs_relaunch")) resolve_flags(j["id"], "checkpoint");
  // (for the dashboard: when it finished, and since when its relaunch has been waiting for admission)
  if (is(fields["state"], "finished") && !is(j["state"], "finished")) {
    fields.set("ended_at", u::now());
    // Process and checkpoint alerts are actionable only while work is outstanding.
    db.x("UPDATE flags SET resolved_at=? WHERE job_id=? AND resolved_at IS NULL "
         "AND rule IN ('checkpoint','unconfirmed','silent')", {fields["ended_at"], j["id"]});
    // what the relay still holds for it (reports it accepted before the end) is collected and applied until a
    // drain finds its lists empty (app.cloud_jobs_live, final_drained)
    if (!is(j["backend"], "mac")) fields.set("final_drain", 1);
  } else if (fields.has("state") && !is(fields["state"], "finished") && is(j["state"], "finished")) {
    fields.set("ended_at", V());
  }
  if (fields.has("relaunch_wait")) {
    if (!fields["relaunch_wait"]) fields.set("waiting_since", V());
    else if (!j["relaunch_wait"] || !j["waiting_since"]) fields.set("waiting_since", u::now());
  }
  db.update("jobs", "id", j["id"], fields);
  V nj = job(j["id"]);
  if (!is(nj["backend"], "mac")) sadd(relay_dirty, nj["id"]);
  if ((fields.has("state") && fields["state"] != j["state"]) || (fields.has("desired") && fields["desired"] != j["desired"]))
    outbox(nj["session_id"], "job_change", V::obj({
        {"job_id", nj["id"]}, {"label", nj["label"]}, {"backend", nj["backend"]}, {"state", nj["state"]},
        {"desired", nj["desired"]}, {"reason", nj["reason"]}, {"at", u::now()}}));
  // (a line about a pause for the fan limit says so: it stays on the Mac, like everything about the limit)
  if (note)
    event(note, level, source, nj["session_id"], nj["tab_id"],
          (bool)nj["private"] || (bool)private_ || is(j["reason"], "heat") || is(nj["reason"], "heat"), nj["id"]);
  if (shas(_throttled, nj["id"]) && !_throttle_ok(nj))
    _throttle_release(nj["id"]);     // paused, cancelled, stopped, finished: never left slowed or stopped
  changed();
  return nj;
}

// ------------------------------------------------------------------ processes: liveness and authority
// "alive" / "dead" / "unknown" for the process on record for a Mac job (see proc_state), or None when there is none.
// The same pid with another creation time is another process: the job's own is gone and the pid was given out again.
V Core::_liveness(const V& j) {
  if (!is(j["backend"], "mac") || !j["pid"]) return V();
  return u::proc_state(j["pid"], j["pid_started"]);
}

// True / False for a Mac job's process. None: no pid on record, or the process could not be inspected. Unknown is
// not dead: nothing marks a job as stopped or releases its lease on None.
V Core::_alive(const V& j) {
  V l = _liveness(j);
  return is(l, "alive") ? V(true) : is(l, "dead") ? V(false) : V();
}

// Re-adopt live coordinator-launched process groups and mlp.py self-reported pids from state.db after a coordinator
// restart (verified by creation time so reused pids are never adopted).
V Core::_adopt_running_jobs() {
  int64_t my_pg = getpgrp();
  V rows = db.q("SELECT id, pid, pid_started, pid_self, launch_pgid, launch_started, process_db FROM jobs "
                "WHERE backend='mac' AND state IN ('running','pausing','resuming','paused') AND COALESCE(exited,0)=0 "
                "AND archived_at IS NULL");
  for (auto& j : rows) {
    V jid = j["id"];
    if (j["process_db"] != _process_db) {
      if (j["process_db"] || conf.isolated || real_path(db.path) != real_path(conf.db_path)) continue;
      // First upgrade of the installed database. Legacy records still have to pass the same pid and
      // creation-time checks below.
      db.update("jobs", "id", jid, V::obj({{"process_db", _process_db}}));
    }
    V lpg = j["launch_pgid"], lst = j["launch_started"];
    if (lpg && !lst.is_null() && lpg.i() > 1 && lpg.i() != my_pg) {
      lpg = V((long long)lpg.i());
      V st = u::proc_state(lpg, lst);
      V left = u::group_members(lpg);
      if (is(st, "alive") && left && !left.contains(getpid())) {
        groups.set(jid.s(), V::obj({{"pgid", lpg}, {"started", lst}, {"child", V()}, {"adopted", true}}));
        u::log("INFO", "adopted live process group " + pstr(lpg) + " for job " + jid.s());
        continue;
      }
      // A vanished leader may leave live workers. Keep accounting for their lease without signalling an
      // unverified group.
      if (left.is_null() || left)
        groups.set(jid.s(), V::obj({{"pgid", lpg}, {"started", lst}, {"child", V()}, {"adopted", true}, {"revoked", true}}));
    }
    V pid = j["pid"], pst = j["pid_started"];
    if (j["pid_self"] && pid && !pst.is_null() && is(u::proc_state(pid, pst), "alive")) {
      _self_pids.set(jid.s(), V::arr({V((long long)pid.i()), pst}));
      u::log("INFO", "adopted live mlp.py pid " + pstr(pid) + " for job " + jid.s());
    }
  }
  return V();
}

// Popen.poll()
V Core::child_poll(const V& child_) {
  V child = child_;
  if (child["returncode"].is_null()) {
    int st = 0;
    pid_t pid = (pid_t)child["pid"].i(), r;
    do r = waitpid(pid, &st, WNOHANG); while (r == -1 && errno == EINTR);
    if (r == pid && (WIFEXITED(st) || WIFSIGNALED(st))) child.set("returncode", WIFSIGNALED(st) ? -WTERMSIG(st) : WEXITSTATUS(st));
    else if (r == -1 && errno == ECHILD) child.set("returncode", 0);
  }
  return child["returncode"];
}

// The process group this coordinator started (or adopted via setsid/restart) for the job: "alive" while any member
// still runs, "unknown" if the process table cannot be read, "dead" when no member is left, None if there is no
// such group.
V Core::_group_state(const V& jid) {
  V g = groups[ks(jid)];
  if (g.is_null()) return V();
  V left = u::group_members(g["pgid"]);
  if (left.is_null()) return "unknown";
  // child_poll() reaps a zombie leader. Keep it until every descendant has left, preserving the original process
  // group identity for the guard.
  if (left || (!g["child"].is_null() && child_poll(g["child"]).is_null())) return "alive";
  sdel(groups, jid);
  sdel(children, g["pgid"]);
  db.x("UPDATE jobs SET launch_pgid=NULL, launch_started=NULL WHERE id=? AND launch_pgid=?", {jid, g["pgid"]});
  return "dead";
}

// The job's process is verifiably gone. For a group the coordinator started: no member is left (not just its
// leader). Otherwise: the job said it exited, or its process is dead. Unknown is not gone.
V Core::_gone(const V& j) {
  V gs = _group_state(j["id"]);
  if (!gs.is_null()) return is(gs, "dead");
  return (j["exited"] && !_lingering(j)) || is(_liveness(j), "dead");
}

// The job said that it exited (its training loop has stopped) while its process, the one on record by pid and start
// time, was still there: in a notebook the kernel is that process, and it keeps the model in memory after the cell
// has ended. Until that process has gone (check_jobs) the job's lease stays, a stop request for it is not complete,
// and a Resume waits.
V Core::_lingering(const V& j) {
  return j["linger_since"] && is(j["backend"], "mac") && j["pid"] && !is(_liveness(j), "dead");
}

// Fields for a report that says the job exited (`exited`): is its process verifiably gone? Looked at when the
// coordinator can tell: the pid on record is mlp.py's own ("self_pid"), or the report says itself that the process
// stays ("process_alive": true, a notebook kernel). A pid registered by hand may be anything (a shell that runs on):
// an exit report about it is taken as it is.
V Core::_linger_fields(const V& j, const V& b, const V& f) {
  if (!is(j["backend"], "mac") || !b["exited"]) return V::obj();
  V pid = f.get("pid", j["pid"]), started = f.get("pid_started", j["pid_started"]);
  V own = f.get("pid_self", j["pid_self"]);
  if (!pid || started.is_null() || !(own || is_true(b["process_alive"]))) return V::obj();
  if (is(u::proc_state(pid, started), "dead")) return V::obj({{"linger_since", V()}});
  return V::obj({{"linger_since", j["linger_since"].or_(u::now())}});
}

V Core::_linger_flag(const V& j) {
  flag("lingering", j["id"].s() + "|lingering",
       "'" + pstr(j["label"]) + "': the job's process is still alive after it reported exiting, e.g. a notebook kernel; its memory "
       "stays reserved, and a Resume waits, until that process ends", j["session_id"], j["id"], j["tab_id"], 0);
  return V();
}

// check_jobs: a job whose process stayed after it said it exited. Gone now: the lease goes and the flag is resolved.
// Still there LINGER_FLAG_S later: flagged (at once when the job said so itself).
V Core::_linger_tick() {
  V rows = db.q("SELECT * FROM jobs WHERE linger_since IS NOT NULL AND archived_at IS NULL");
  for (auto& j : rows) {
    if (is(j["backend"], "mac") && j["pid"] && !is(_liveness(j), "dead")) {
      if (u::now().d() - j["linger_since"].d() >= LINGER_FLAG_S) _linger_flag(j);
      continue;
    }
    db.update("jobs", "id", j["id"], V::obj({{"linger_since", V()}}));
    resolve_flags(j["id"], "lingering");
    if (j["exited"] || is(j["state"], "finished") || is(j["state"], "needs_relaunch")) release_job_leases(j["id"], "job stopped");
    changed();
  }
  return V();
}

// The job's process is verifiably gone and no group the coordinator started for it still runs (a wrapper that started
// its worker in its group and exited: the worker holds the job's memory).
V Core::_proc_stopped(const V& j) {
  V a = _alive(j);
  if (!a.is_bool() || a.b_) return false;
  V gs = _group_state(j["id"]);
  return !is(gs, "alive") && !is(gs, "unknown");
}

// Fields that record the pid in report `b` as the job's process, with that process's creation time. The time is read
// when the pid is first recorded for the job: a new pid, a process attaching to a job whose process had stopped, or a
// row from before the column existed. Later reports with the same pid leave it alone, unless the report is mlp.py's
// own ("self_pid": true): that process is the one reporting, so its creation time is read every time and remembered in
// this coordinator's memory (see _authority).
V Core::_pid_fields(const V& j, const V& b) {
  V pid = V((long long)u::fnum(b["pid"], 0).i()).or_(V());
  bool is_self = pid && is_true(b["self_pid"]) && is(j["backend"], "mac");
  bool is_pgid = is_self && is_true(b["self_pgid"]) && own_group(pid);
  V f = V::obj({{"pid", pid}, {"pid_self", is_self && !is_pgid}});
  if (is_self) f.set("process_db", _process_db);
  if (pid.is_null()) f.set("pid_started", V());
  else if (is_self || pid != j["pid"] || j["pid_started"].is_null() || j["exited"]) f.set("pid_started", u::proc_started(pid));
  V started = f.get("pid_started", j["pid_started"]);
  const str jid = j["id"].s();
  if (is_pgid && !started.is_null()) {
    f.set("launch_pgid", pid);
    f.set("launch_started", started);
    groups.set(jid, V::obj({{"pgid", pid}, {"started", started}, {"child", V()}, {"adopted", true}}));
    _self_pids.pop(jid);
  } else if (is_self && !started.is_null()) {
    V me = V::arr({pid, started});
    bool fresh = _self_pids[jid] != me;
    _self_pids.set(jid, me);
    if (fresh) _attached(j["id"], pid, started);
  } else {
    _self_pids.pop(jid);
  }
  if (j["resume_owed"] && is(j["desired"], "running") && (pid != j["pid"] || started != j["pid_started"]))
    f.set("resume_owed", 0);        // another process: the relaunch owed to the one that got the SIGTERM is void
  return f;
}

// mlp.py's own process (pid, creation time) reports for job `jid`: from now on that process is this job's and nobody
// else's. A notebook kernel that calls mlp.init() again for another job keeps its pid, and the first job's poller is
// gone: every other job that still holds that identity (it reported the same process as its own, has it on record, or
// was launched as the group the process is in) is detached, so that a guard stop or the fan limit can never reach this
// job's process through the other job's record.
V Core::_attached(const V& jid, const V& pid, const V& started) {
  int64_t pg = pgid_of(pid);
  auto same = [&](const V& p, const V& s) { return p == pid && !s.is_null() && std::fabs(s.d() - started.d()) <= PID_START_TOLERANCE_S; };
  std::vector<str> others;
  for (auto& [o, me] : _self_pids.kv()) if (o.s() != jid.s() && same(me[0], me[1])) others.push_back(o);
  for (auto& [o, g] : groups.kv()) if (o.s() != jid.s() && pg != -1 && g["pgid"] == V((long long)pg)) others.push_back(o);
  for (auto& r : db.q("SELECT id, pid_started FROM jobs WHERE id != ? AND backend='mac' AND pid=?", {jid, pid}))
    if (same(pid, r["pid_started"])) others.push_back(r["id"].s());
  std::sort(others.begin(), others.end());
  others.erase(std::unique(others.begin(), others.end()), others.end());
  for (auto& other : others) _detach(other, jid, pid);
  return V();
}

// Job `other` no longer has the process that now runs job `jid`: its signal and throttle authority go, what the fan
// limit did to the process under its record is undone, a stop request bound to the process through it is void, and the
// job is marked as what it is: stopped (its leases released), to be relaunched by Resume. A finished job only loses the
// authority.
V Core::_detach(const V& other, const V& jid, const V& pid) {
  sdel(_self_pids, other);
  V g = groups[ks(other)];
  if (!g.is_null()) g.set("revoked", true);      // (still tracked until its last member is gone, see _group_state)
  _throttle_release(other);
  sdel(_stops, other);
  if (_target == other) _target = V();           // the guard asks again, this time the job the process belongs to
  V j = job(other, false), by = job(jid, false);
  if (j.is_null() || is(j["state"], "finished")) return V();
  V f = V::obj({{"pid", V()}, {"pid_started", V()}, {"pid_self", 0}, {"exited", 1}, {"relaunch_wait", 0}, {"relaunch_lease", V()},
                {"linger_since", V()}, {"resume_owed", 0}, {"exit_after_save", 0}});
  if (is(j["desired"], "paused") && is(j["reason"], "user")) {
    // held by the user: it stays held (and is not relaunched by anything but the user's Resume)
    f.set("state", "paused");
    f.set("paused_at", is(j["state"], "paused") ? j["paused_at"] : u::now());
  } else {
    // running, or paused by the coordinator (sleep, guard, fan limit), which would resume it by itself later:
    // nothing starts it again but Resume
    f.set("state", "needs_relaunch");
    f.set("desired", "running");
    f.set("reason", DETACHED_REASON);
  }
  sdel(_relaunch_why, other);
  str label = pstr(j["label"]);
  _job_update(j, f, "'" + label + "' detached: the process that ran it (pid " + pstr(pid) + ") now reports as '" +
                        pstr(by["label"].or_(jid)) + "'. Nothing is signalled or slowed for '" + label +
                        "' through that process any more; Resume relaunches it",
              "warn", "claude", by["private"] ? V(true) : _private_owner(V(), V(), jid));
  release_job_leases(other, "job stopped");
  return V();
}

// What the coordinator may signal for this job, as [kind, pid, start time]. There are exactly two cases.
// ["group", pgid, leader's start time]: a process group this running coordinator created for the job in launch_mac_job
// and has tracked ever since. ["pid", pid, start time]: a process that mlp.py reported as its own ("self_pid": true) to
// this running coordinator, and that is still the pid and creation time on record for the job. Anything else (a pid
// registered by hand or reported by a session, a job read from a database this process never heard from) is
// [None, 0, None]: cooperative only, never signalled.
V Core::_authority(const V& j) {
  V me = _self_pids[ks(j["id"])];
  if (!(me && j["pid"] && j["pid_self"] && me == V::arr({V((long long)j["pid"].i()), j["pid_started"]}))) me = V();
  V g = groups[ks(j["id"])];
  if (!g.is_null() && (g["child"].is_null() || g["child"]["returncode"].is_null()) && !g["revoked"]) {
    int64_t pg = me.is_null() ? -1 : pgid_of(me[0]);
    bool moved = pg != -1 && V((long long)pg) != g["pgid"];
    // (mlp.py started somewhere else has taken the job over: then only that process)
    if (!moved && (!g["child"].is_null() || is(u::proc_state(g["pgid"], g["started"]), "alive")))
      return V::arr({"group", g["pgid"], g["started"]});
  }
  return me ? V::arr({"pid", me[0], me[1]}) : V::arr({V(), 0, V()});
}

// No mlp.py process (no pid) and nothing has ever reported progress/state for it: the coordinator can't wait for a
// confirmation, so pause/resume take effect immediately and the owning session is told via its heartbeat (job_changes).
V Core::reporterless(const V& j) { return !j["pid"] && !j["reported"]; }

// ------------------------------------------------------------------ orphan archive (see lifecycle.cpp)
V Core::archive_orphans(const V& dry_run) { return lifecycle::archive_orphans(*this, dry_run); }
V Core::restore_archived(const V& jid, const V& actor) { return lifecycle::restore_archived(*this, jid, actor); }
V Core::archived_listen_jobs() { return lifecycle::listen_jobs(*this); }

V Core::_refuse_archived(const V& j) {
  if (j["archived_at"])
    throw ApiError{409, "job " + j["id"].s() + " is archived (" + pstr(j["archive_reason"].or_("orphaned")) + "); restore it first"};
  return V();
}

// ------------------------------------------------------------------ pause / stop / resume
V Core::request_pause(const V& jid, const V& reason_, const V& exit_after_save) {
  V j = job(jid);
  _refuse_archived(j);
  hashable(reason_);
  V reason = reason_.is_str() && in_set(PAUSE_REASONS, reason_.s()) ? reason_ : V("user");
  bool user = is(reason, "user");
  V src_ = user ? "user" : "claude";
  if (is(j["state"], "finished")) throw ApiError{409, "job already finished"};
  sdel(pending_kaggle, jid);       // a queued Kaggle re-push must not start it again
  // the user wants it stopped after all; or a relaunch owed after a SIGTERM (desired was running) is overtaken by a
  // new pause. A Resume kept during a guard trip (desired is paused) stays through the guard's own requests.
  if (j["resume_owed"] && (user || !is(j["desired"], "paused"))) db.update("jobs", "id", jid, V::obj({{"resume_owed", 0}}));
  if (user && !is(j["state"], "needs_relaunch") && !j["exited"] && _nobody_there(j) &&
      (!is(j["state"], "paused") || _stops[ks(jid)]["unconfirmed"])) {
    // No process on record and a session that has gone quiet or ended: nothing would ever confirm this Pause (it used
    // to hang in 'pausing', and a job the guard had asked kept the guard tripped). It completes at once; the job is
    // taken to be stopped, as check_silent does. If it reports after all, it is asked to pause properly (_heard, progress).
    j = _job_update(j, V::obj({{"state", "paused"}, {"desired", "paused"}, {"reason", "user"}, {"paused_at", u::now()},
                               {"exited", 1}, {"presumed_gone", 1}, {"relaunch_wait", 0}, {"relaunch_lease", V()}}),
                    "'" + pstr(j["label"]) + "' marked paused (requested by you); it has no process on record and its session has "
                    "gone quiet, so it is taken to be stopped", "info", src_);
    sdel(_relaunch_why, jid);
    release_job_leases(jid, "job stopped");
    return control(j);
  }
  if (is(j["state"], "paused") || is(j["state"], "needs_relaunch") || is(j["state"], "pausing")) {
    V f = V::obj();
    if (user && !is(j["reason"], "user")) f.set("reason", "user");   // a user pause overrides sleep/guard: won't auto-resume
    // e.g. a Colab job waiting to be relaunched, or a cloud job that paused itself for sleep: without this it starts
    // again as soon as it reports in
    if (user && !is(j["desired"], "paused")) f.set("desired", "paused");
    if (exit_after_save && !j["exit_after_save"]) f.set("exit_after_save", 1);
    if (f) j = _job_update(j, f, "Job '" + pstr(j["label"]) + "' now held paused by " + reason.s(), "info", src_);
    return control(j);
  }
  if (reporterless(j)) {
    j = _job_update(j, V::obj({{"state", "paused"}, {"desired", "paused"}, {"reason", reason}, {"paused_at", u::now()},
                               {"exit_after_save", exit_after_save ? 1 : 0}}),
                    "'" + pstr(j["label"]) + "' marked paused (" + pstr(reason_words(reason)) + "); its session was told to stop it", "info", src_);
    // A grant the launcher has not picked up yet is safe to put back into the queue. Preserve its original priority
    // and request time.
    for (auto& l : db.q("SELECT id,session_id FROM leases WHERE job_id=? AND status='granted' "
                        "AND claim_required=1 AND claimed_at IS NULL", {jid})) {
      db.update("leases", "id", l["id"], V::obj({{"status", "queued"}, {"granted_at", V()}, {"reason", "paused while waiting"}}));
      outbox(l["session_id"], "lease_change", V::obj({{"lease_id", l["id"]}, {"status", "queued"},
                                                      {"reason", "paused while waiting"}, {"at", u::now()}}));
    }
    return control(j);
  }
  if (_proc_stopped(j) || (j["exited"] && !_lingering(j)) || j["released"]) {
    // nothing is running that could confirm (process gone, or a cloud runtime that was released and is only now being
    // relaunched)
    j = _job_update(j, V::obj({{"state", "paused"}, {"desired", "paused"}, {"reason", reason},
                               {"exited", 1}, {"paused_at", u::now()}, {"relaunch_wait", 0}, {"relaunch_lease", V()}}),
                    "Job '" + pstr(j["label"]) + "' marked paused (" + reason.s() + "); its process had already stopped", "info", src_);
    sdel(_relaunch_why, jid);
    release_job_leases(jid, "job stopped");
    return control(j);
  }
  // Coordinator-owned non-mlp.py process groups (e.g. run.sh, `mlp run`): freeze in place with SIGSTOP on Pause
  // so CPU drops to 0 immediately with 0 work lost (RAM stays held; Resume continues instantly with SIGCONT; Stop or
  // memory guard escalates to SIGTERM + SIGCONT).
  V auth = _authority(j);
  if (!exit_after_save && (user || is(reason, "heat")) && is(auth[0], "group") && !j["pid_self"]) {
    if (_freeze_job(j, auth[0], auth[1], auth[2])) {
      j = _job_update(j, V::obj({{"state", "paused"}, {"desired", "paused"}, {"reason", reason},
                                 {"paused_at", u::now()}, {"exit_after_save", 0}}),
                      "Paused '" + pstr(j["label"]) + "' (" + pstr(reason_words(reason)) + "; frozen in place \xE2\x80\x94 0 work lost, Resume continues instantly)",
                      "info", src_);
      return control(j);
    }
  }
  j = _job_update(j, V::obj({{"state", "pausing"}, {"desired", "paused"}, {"reason", reason},
                             {"exit_after_save", exit_after_save ? 1 : 0}}),
                  "Pausing '" + pstr(j["label"]) + "' (" + pstr(reason_words(reason)) + ")" + (exit_after_save ? ", will save and stop" : ""),
                  "info", src_);
  return control(j);
}

// Stop a Mac job cleanly and release its RAM (SIGTERM, then SIGCONT if frozen; SIGKILL after STOP_TERM_GRACE_S if it
// doesn't exit). Distinct from Pause, which freezes non-mlp.py jobs in place.
V Core::request_stop(const V& jid, const V& reason) {
  V j = job(jid);
  _refuse_archived(j);
  if (is(j["state"], "finished")) throw ApiError{409, "job already finished"};
  if (!is(j["backend"], "mac")) return request_pause(jid, reason, true);
  if ((j["exited"] && !_lingering(j)) || is(j["state"], "needs_relaunch")) return request_pause(jid, reason);
  V prev = j.copy();
  j = _job_update(j, V::obj({{"state", "pausing"}, {"desired", "paused"}, {"reason", reason}, {"exit_after_save", 1}}),
                  "Stopping '" + pstr(j["label"]) + "' (" + pstr(reason_words(reason)) + "; releasing RAM)",
                  "info", is(reason, "user") ? "user" : "claude");
  V r = _stop_open(j, prev);
  r.set("force_now", true);
  _stops_tick(false);
  return control(job(jid));
}

V Core::reason_words(const V& r) {
  hashable(r);
  if (is(r, "user")) return "requested by you";
  if (is(r, "sleep")) return "Mac going to sleep";
  if (is(r, "guard")) return "swap/RAM guard";
  if (is(r, "quota")) return "out of quota";
  if (is(r, "heat")) return "fans over your limit";
  return r.or_("");
}

V Core::request_resume(const V& jid, const V& actor) {
  V j = job(jid);
  _refuse_archived(j);        // (restore_archived never resumes: a Resume after it is a separate, explicit act)
  bool user = is(actor, "user");
  V src_ = user ? "user" : "claude";
  if (is(j["state"], "finished")) throw ApiError{409, "job already finished"};
  str why = user ? str() : " (" + pstr(actor) + ")";
  V r = _stops[ks(jid)];
  if (!r.is_null() && is(guard["status"], "tripped") && !j["exited"] && j["exit_after_save"] && is(j["desired"], "paused")) {
    // The guard asked this job to stop and memory is still short: the Resume does not cancel that (it used to, and the
    // job then ran on through the rest of the trip, never asked again). It is kept and carried out when the trip is
    // over (_owed_resumes). The job stays the guard's target, with its deadlines.
    if (!j["resume_owed"])
      j = _job_update(j, V::obj({{"resume_owed", 1}}),
                      "Resume of '" + pstr(j["label"]) + "' noted" + why + ": the swap/RAM guard still needs it stopped; it will resume "
                      "when memory is free", "info", src_);
    _owed = true;
    return control(j);
  }
  if (is(j["state"], "running") || is(j["state"], "resuming")) return control(j);
  V base = V::obj({{"desired", "running"}, {"exit_after_save", 0}});
  // held because its relaunch found no checkpoint (progress): this Resume is the user's word that it may start from
  // step 0. fresh_start goes out with the control doc.
  if (j["fresh_pending"]) { base.set("fresh_pending", 0); base.set("fresh_start", 1); }
  if (j["older_pending"]) {
    // held because its relaunch resumed from a checkpoint far behind the last known step: this Resume is the user's
    // word that it may go on from there. accept_older goes out with the control doc, and only now does the older step
    // replace the last known one.
    base.set("older_pending", 0);
    base.set("accept_older", 1);
    if (!j["older_step"].is_null()) base.set("step", V((long long)j["older_step"].i()));
  }
  // The process has already had its SIGTERM and mlp.py will save and exit on it whatever is asked now. The Resume is not
  // lost: when that process is gone the job is relaunched, once (report_state, check_jobs, _stops_tick).
  if (!r.is_null() && (is(r["stage"], "term") || is(r["stage"], "kill")) && !j["exited"]) base.set("resume_owed", 1);
  if (j["exited"] || j["released"] || is(j["state"], "needs_relaunch")) {
    // A Mac job that was only taken to be gone (silent, no process on record): nothing proves that its first copy has
    // stopped, and resume_cmd would start a second one beside it. With its session there, the session is asked to
    // relaunch it (it can look). With nobody there, the first Resume only asks; the second one is the user's word that
    // the old run is gone.
    bool ghost = is(j["backend"], "mac") && j["presumed_gone"] && !j["pid"] && _group_state(jid).is_null();
    V ses = j["session_id"] ? session(j["session_id"], false) : V();
    bool live = !ses.is_null() && is(ses["status"], "active");
    if (ghost && j["resume_cmd"] && !live && !j["relaunch_confirm"]) {
      j = _job_update(j, V::obj({{"relaunch_confirm", 1}, {"reason", CONFIRM_STOPPED}}),
                      "'" + pstr(j["label"]) + "' was taken to be gone because it went silent; nothing confirms that it has stopped, "
                      "and its session is not there to ask. Check that the old run is not still going, then "
                      "press Resume again to relaunch it", "warn", src_);
      return control(j);
    }
    base.set("relaunch_confirm", 0);
    if (is(j["backend"], "mac") && j["resume_cmd"] && !(ghost && live)) {
      // Never started from here: the relaunch waits (state resuming) until relaunch_tick admits it, which it tries at once.
      base.set("presumed_gone", 0);
      bool heat_ = is(j["reason"], "heat");    // (its lines stay on the Mac, also the ones written after it has waited)
      j = _job_update(j, with(base, {{"state", "resuming"}, {"relaunch_wait", 1}, {"relaunch_lease", V()}, {"resume_owed", 0}}));
      _relaunch_why.set(ks(jid), V::obj({{"actor", why}, {"src", src_}, {"key", V()}, {"private", heat_}}));
      relaunch_tick(jid);
      j = job(jid);
    } else if (is(j["backend"], "kaggle") && j["resume_cmd"]) {
      // every Resume that queues a push is a launch of its own (durable): the push checks, right before it goes out, that
      // it still is the latest one (kaggle_push). It is queued by relaunch_tick, once the Kaggle backend is on and (if the
      // job had a GPU lease) a lease of the same size is granted again.
      j = _job_update(j, with(base, {{"state", "resuming"}, {"reason", V()}, {"relaunch_wait", 1}, {"relaunch_lease", V()},
                                     {"resume_owed", 0}, {"launch_gen", (long long)j["launch_gen"].i() + 1}}));
      _relaunch_why.set(ks(jid), V::obj({{"actor", why}, {"src", src_}, {"key", V()}}));
      relaunch_tick(jid);
      j = job(jid);
    } else {
      // (every such Resume is a launch of its own, as for Kaggle: a command that an older one left in the outbox is not
      // delivered any more, see _superseded)
      const char* what = is(j["backend"], "colab") ? "Colab notebook"
                         : ghost && j["resume_cmd"] ? "it was only taken to be gone: its session has to check that the old run has stopped"
                                                    : "no resume command";
      j = _job_update(j, with(base, {{"state", "needs_relaunch"}, {"launch_gen", (long long)j["launch_gen"].i() + 1},
                                     {"relaunches", (long long)j["relaunches"].near() + 1}}),
                      "'" + pstr(j["label"]) + "' needs a Claude session to relaunch it (" + what + ")", "info", src_);
      outbox(j["session_id"], "command", V::obj({{"kind", "relaunch"}, {"job_id", j["id"]}, {"label", j["label"]},
                                                 {"backend", j["backend"]}, {"launch_gen", j["launch_gen"]}, {"at", u::now()}}));
      release_job_leases(jid, "job stopped");     // nothing runs until a session relaunches it
    }
    return control(j);
  }
  if (shas(_frozen, jid)) {
    _unfreeze_job(jid);
    j = _job_update(j, with(base, {{"state", "running"}, {"reason", V()}, {"running_since", u::now()}}),
                    "Resuming '" + pstr(j["label"]) + "' (unfrozen)" + why, "info", src_);
    return control(j);
  }
  j = _job_update(j, with(base, {{"state", reporterless(j) ? "running" : "resuming"}, {"reason", V()}, {"running_since", u::now()}}),
                  "Resuming '" + pstr(j["label"]) + "'" + why, "info", src_);
  return control(j);
}

// ------------------------------------------------------------------ relaunch
// Start the Mac jobs whose relaunch waits for admission (Resume of an exited job, a crash relaunch, the 'paused, exited'
// path, a Resume that arrived after a SIGTERM), and queue the Kaggle re-pushes that wait for theirs. Called from
// request_resume and after every scheduling round.
V Core::relaunch_tick(const V& only) {
  if (_relaunching) return V();
  _relaunching = true;
  struct Done { V& v; ~Done() { v = false; } } done{_relaunching};
  V rows = db.q(str("SELECT * FROM jobs WHERE relaunch_wait=1 AND archived_at IS NULL") + (only ? " AND id=?" : ""),
                only ? Args{only} : Args{});
  for (auto& j : rows) {
    if ((!is(j["backend"], "mac") && !is(j["backend"], "kaggle")) || !is(j["state"], "resuming") || !is(j["desired"], "running") ||
        j["cancel_requested"] || !j["resume_cmd"]) {
      // paused, cancelled or running again meanwhile: out of the line, with the lease it queued for
      db.update("jobs", "id", j["id"], V::obj({{"relaunch_wait", 0}, {"relaunch_lease", V()}, {"waiting_since", V()}}));
      sdel(_relaunch_why, j["id"]);
      V l = j["relaunch_lease"] ? db.one("SELECT status FROM leases WHERE id=?", {j["relaunch_lease"]}) : V();
      if (l && is(l["status"], "queued")) release_lease(j["relaunch_lease"], "relaunch called off");
      continue;
    }
    _relaunch(j);
  }
  return V();
}

V Core::_relaunch(const V& j_) {
  V j = j_, jid = j["id"];
  if (!shas(_relaunch_why, jid)) _relaunch_why.set(ks(jid), V::obj({{"actor", ""}, {"src", "claude"}, {"key", V()}}));
  V note = _relaunch_why[ks(jid)];
  V adm = _relaunch_admit(j);
  V verdict = adm[0], key = adm[1], msg = adm[2];
  bool hide = (bool)adm[3];
  str label = pstr(j["label"]), actor = pstr(note["actor"]);
  if (is(verdict, "wait")) {
    if (note["key"] != key) {      // one event per reason, not one per tick
      note.set("key", key);
      // What it waits for can quote a private capacity report or reservation, the fan limit or a cap: then the line that
      // follows the job's own visibility says only that it waits, and the details go into a private line.
      str head = "'" + label + "' will be relaunched from its last checkpoint" + actor;
      bool generic = hide && !note["private"];      // (a line that is private anyway says it all)
      // (what it waits for is in the reason when it is something the user can see to: the old process, or a resource
      // declaration; the public snapshot shows only WAITING, see _public_reason)
      _job_update(job(jid), V::obj({{"reason", is(key, "old") || is(key, "declare") ? str(WAITING) + ": " + pstr(msg) : str(WAITING)}}),
                  head + (generic ? str("; waiting for resources") : "; waiting: " + pstr(msg)), "info", note["src"], note["private"]);
      if (generic) event(head + "; waiting: " + pstr(msg), "info", note["src"], j["session_id"], j["tab_id"], true, jid);
    }
    return V();
  }
  if (is(verdict, "go") && is(j["backend"], "kaggle")) {
    // admitted: the push itself runs in the background (kaggle_push_async) and checks again right before it goes out
    sdel(_relaunch_why, jid);
    _job_update(job(jid), V::obj({{"state", "resuming"}, {"reason", V()}, {"relaunch_wait", 0}}),
                "Re-pushing Kaggle notebook for '" + label + "'" + actor, "info", note["src"], note["private"]);
    sadd(pending_kaggle, jid);
    return V();
  }
  if (is(verdict, "go")) {
    V res = launch_mac_job(job(jid));
    msg = res[1];
    verdict = res[0] ? "go" : "fail";
  }
  sdel(_relaunch_why, jid);
  j = job(jid);
  label = pstr(j["label"]);
  if (is(verdict, "go")) {
    _job_update(j, V::obj({{"state", "resuming"}, {"reason", V()}, {"relaunch_wait", 0}}),
                "Relaunching '" + label + "' from its last checkpoint" + actor, "info", note["src"], note["private"]);
  } else {
    // (the reason stays on the job, where the dashboard shows it, until the next Resume)
    str shown = hide ? str("its lease was refused") : pstr(msg);
    _job_update(j, V::obj({{"state", "needs_relaunch"}, {"relaunch_wait", 0}, {"relaunch_lease", V()},
                           {"reason", usub("could not relaunch: " + shown, 0, 300)}}),
                "Could not relaunch '" + label + "': " + shown, "warn", note["src"], note["private"]);
    if (hide) event("Could not relaunch '" + label + "': " + pstr(msg), "warn", note["src"], j["session_id"], j["tab_id"], true, jid);
    release_job_leases(jid, "job stopped");
  }
  return V();
}

// {k: last[k] for the sizes}, private, session_id: what a job's lease asked for, as kept in jobs.resources
static V sizes_of(const V& last) {
  V r = V::obj();
  for (auto k : {"cpu_cores", "ram_gb", "gpu", "vram_gb", "est_minutes"}) r.set(k, last[k]);
  r.set("private", (bool)last["private"]);
  r.set("session_id", last["session_id"]);
  return r;
}

// May this job be started again now? -> ["go" | "wait" | "fail", reason key, words, hide]. hide: the words quote
// something that is not for the public site (see _relaunch).
// A Mac job: never while the Mac backend is off or the guard is tripped, never before the old process (or the group the
// coordinator started for it) has verifiably exited, and, if the job had a lease, only once a lease of the same sizes is
// granted again. A Kaggle job (its re-push): never while the Kaggle backend is off, and, if it had a GPU lease, only with
// a new one. The sizes come from the job itself (jobs.resources, written when its lease was requested), not from old
// lease rows, which housekeeping deletes.
V Core::_relaunch_admit(const V& j) {
  V jid = j["id"], b = j["backend"];
  bool on_mac = is(b, "mac");
  V st = settings();
  if (!st["backends"].get(b.c(), true))
    return V::arr({"wait", "off", "the " + (on_mac ? str("Mac") : is(b, "kaggle") ? str("Kaggle") : pstr(b)) + " backend is switched off", false});
  if (on_mac) {
    if (is(guard["status"], "tripped")) return V::arr({"wait", "guard", "the swap/RAM guard is active", false});
    if (is(heat["status"], "over")) return V::arr({"wait", "heat", "fans over your limit", true});
    V gs = _group_state(jid);
    bool still = is(gs, "alive") || is(gs, "unknown");
    if (!still && j["pid"] && !j["pid_started"].is_null()) still = !is(u::proc_state(j["pid"], j["pid_started"]), "dead");
    if (still) return V::arr({"wait", "old", OLD_RUNNING, false});
  }
  V lid = j["relaunch_lease"];
  if (!lid) {
    V held = db.one("SELECT id FROM leases WHERE job_id=? AND status IN ('granted','queued') "
                    "ORDER BY created_at DESC, rowid DESC LIMIT 1", {jid});
    V res = j["resources"].is_obj() ? j["resources"] : V();
    if (res.is_null() && !held) {
      // Sizes that were never kept on the job (a row from before they were): its last lease row that says anything,
      // whatever its status, if housekeeping has not deleted it; kept on the job from now on. (Not the slot of 0 cores and
      // 0 GB an earlier relaunch was given below: that declares nothing.)
      V last;
      db.each("SELECT * FROM leases WHERE job_id=? ORDER BY created_at DESC, rowid DESC", {jid},
              [&](V& l) { if (!u::lease_sized(l)) return true; last = l; return false; });
      if (last) {
        res = sizes_of(last);
        db.update("jobs", "id", jid, V::obj({{"resources", res}}));
      }
    }
    if (held) {
      lid = held["id"];
    } else if (!on_mac && (res.is_null() || !res["gpu"])) {
      return V::arr({"go", "", "", false});      // a Kaggle job that never held a GPU lease
    } else if (on_mac && res.is_null() && (st["max_ram_gb"] || st["max_cpu_cores"] || st["mac_gpu_slots"].i() <= 0)) {
      // Nothing says what it needs, and a cap is set: a lease of 0 cores and 0 GB would let it past the RAM and core caps
      // and, if it trains on the GPU, past a GPU cap of 0. It waits until its session declares what it needs (POST /leases
      // with its job_id), which it then waits for like any lease. (A cap that is a matter of the user's settings: the line
      // that may be published says only that it waits.)
      return V::arr({"wait", "declare", DECLARE, true});
    } else {
      // Released when the job stopped: ask again, same sizes. A Mac job that never had a lease (no resource record) gets
      // one of 0 cores and 0 GB: every Mac job the coordinator starts holds a slot that max_mac_jobs counts (two such jobs
      // used to start side by side with the cap at one, each seeing no granted lease). The slot goes when the job stops.
      V r_ = res.or_(V::obj());
      lid = u::new_id("l");
      db.insert("leases", V::obj({
          {"id", lid}, {"session_id", j["session_id"].or_(r_["session_id"])}, {"job_id", jid}, {"backend", b},
          {"cpu_cores", u::fnum(r_["cpu_cores"], 0)}, {"ram_gb", u::fnum(r_["ram_gb"], 0)}, {"gpu", (bool)r_["gpu"]},
          {"vram_gb", u::fnum(r_["vram_gb"], 0)}, {"est_minutes", u::fnum(r_["est_minutes"])}, {"status", "queued"},
          {"reason", "waiting"}, {"private", !res.is_null() ? (bool)r_["private"] : (bool)j["private"]},
          {"created_at", u::now()}}));
    }
    db.update("jobs", "id", jid, V::obj({{"relaunch_lease", lid}}));
    schedule();
  }
  V l = db.one("SELECT status, reason, backend FROM leases WHERE id=?", {lid});
  if (l.is_null() || (!is(l["status"], "granted") && !is(l["status"], "queued")))
    return V::arr({"fail", "", "the lease it was waiting for was " +
                   (l.is_null() ? str("removed") : pstr(l["status"]) + " (" + pstr(l["reason"]) + ")"), (bool)_lease_local[ks(lid)]});
  if (is(l["status"], "queued"))
    return V::arr({"wait", "lease", "its lease is queued (" + pstr(l["reason"]) + ")",
                   _lease_local[ks(lid)] ? true : (bool)_private_inputs(l["backend"], lid)});
  return V::arr({"go", "", "", false});
}

V Core::_mac_jobs_words(const V& n) {
  return n == V(1) ? V(ONE_AT_A_TIME) : V("at most " + pstr(V((long long)n.i())) + " Mac jobs at a time (your setting)");
}

// Does anything private count in the admission of a lease on this backend: a capacity report that is private (itself or
// through its session), or a granted lease that is? Then what admission says about it (a quota figure, RAM left to spare)
// is not quoted in a line that may be published.
V Core::_private_inputs(const V& backend, const V& skip) {
  V cap = db.one("SELECT session_id, private FROM capacity WHERE backend=?", {backend});
  if (cap && (cap["private"] || _private_owner(cap["session_id"]))) return true;
  for (auto& g : db.q("SELECT id, session_id, job_id, private FROM leases WHERE backend=? AND status='granted'", {backend}))
    if (g["id"] != skip && (g["private"] || _private_owner(g["session_id"], V(), g["job_id"]))) return true;
  return false;
}

// Why a Mac lease can never be granted under the caps as they are set now, or None.
V Core::_never_fits(const V& l) {
  if (!is(l["backend"], "mac")) return V();
  V st = settings();
  if (st["max_cpu_cores"] && l["cpu_cores"].d() > st["max_cpu_cores"].d())
    return fmt("asks for %g CPU cores, more than your cap of %lld", l["cpu_cores"].d(), (long long)st["max_cpu_cores"].i());
  if (st["max_ram_gb"] && l["ram_gb"].d() > st["max_ram_gb"].d())
    return fmt("asks for %.1f GB RAM, more than your cap of %g GB", l["ram_gb"].d(), st["max_ram_gb"].d());
  if (l["gpu"] && st["mac_gpu_slots"].i() <= 0) return "Mac GPU jobs are switched off (your cap is 0)";
  return V();
}

// subprocess.Popen(cmd, shell=True, cwd, env, stdout=stderr=log, stdin=/dev/null, start_new_session=True) -> pid
static pid_t popen_session(const str& cmd, const str& cwd, const std::vector<str>& env, int log) {
  if (cmd.find('\0') != str::npos) throw BadInput{"embedded null byte"};
  std::vector<char*> envp;
  for (auto& e : env) envp.push_back(const_cast<char*>(e.c_str()));
  envp.push_back(nullptr);
  char* const argv[] = {const_cast<char*>("/bin/sh"), const_cast<char*>("-c"), const_cast<char*>(cmd.c_str()), nullptr};
  struct Attr {
    posix_spawnattr_t a; posix_spawn_file_actions_t f; int rc;
    Attr() { if ((rc = posix_spawnattr_init(&a))) a = nullptr; if (int e = posix_spawn_file_actions_init(&f)) f = nullptr, rc = e; }
    ~Attr() { if (a) posix_spawnattr_destroy(&a); if (f) posix_spawn_file_actions_destroy(&f); }
  } s;
  // Every signal back to its default and none blocked: what this process ignores or blocks for itself (SIGPIPE, and
  // SIGTERM/SIGINT when they are read through kqueue) must not make the job deaf to them.
  sigset_t all, none;
  sigfillset(&all);
  sigemptyset(&none);
  int rc = s.rc;
  if (!rc) rc = posix_spawnattr_setsigdefault(&s.a, &all);
  if (!rc) rc = posix_spawnattr_setsigmask(&s.a, &none);
  if (!rc) rc = posix_spawnattr_setflags(&s.a, POSIX_SPAWN_SETSID | POSIX_SPAWN_CLOEXEC_DEFAULT | POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETSIGMASK);
  if (!rc) rc = posix_spawn_file_actions_addopen(&s.f, 0, "/dev/null", O_RDWR, 0);
  if (!rc) rc = posix_spawn_file_actions_adddup2(&s.f, log, 1);
  if (!rc) rc = posix_spawn_file_actions_adddup2(&s.f, log, 2);
#if __MAC_OS_X_VERSION_MIN_REQUIRED >= 260000
  if (!rc) rc = posix_spawn_file_actions_addchdir(&s.f, cwd.c_str());
#else
  if (!rc) rc = posix_spawn_file_actions_addchdir_np(&s.f, cwd.c_str());
#endif
  pid_t pid = 0;
  if (!rc) rc = posix_spawn(&pid, "/bin/sh", &s.f, &s.a, argv, envp.data());
  if (rc) throw std::runtime_error(oserr(rc, cwd));
  return pid;
}

// Start resume_cmd as the leader of a new session and process group. That group is the one thing besides mlp.py's own pid
// that the guard may signal for this job (see _authority). -> [ok, words]
V Core::launch_mac_job(const V& j) {
  V gs = _group_state(j["id"]);
  if (is(gs, "alive") || is(gs, "unknown")) return V::arr({false, "the process group of its previous launch is still running"});
  struct Fd { int fd = -1; ~Fd() { if (fd >= 0) close(fd); } } log;
  try {
    makedirs(conf.log_dir);
    str path = conf.log_dir + "/job_" + j["id"].s() + ".log";
    while ((log.fd = open(path.c_str(), O_WRONLY | O_APPEND | O_CREAT | O_NONBLOCK | O_CLOEXEC, 0666)) < 0 && errno == EINTR) {}      // (never waiting for a reader)
    if (log.fd < 0 || fcntl(log.fd, F_SETFL, O_APPEND) < 0) throw std::runtime_error(oserr(errno, path));
    if (log.fd < 3) {               // (never one of the descriptors that the file actions replace)
      int up = fcntl(log.fd, F_DUPFD_CLOEXEC, 3);
      if (up < 0) throw std::runtime_error(oserr(errno, path));
      close(log.fd);
      log.fd = up;
    }
    V s = j["session_id"] ? session(j["session_id"], false) : V();
    // Where the job was started: the launch directory recorded for the job itself (mlp.py sends it), else its session's
    // folder. If neither is on record, or the one that is has gone, nothing is started: from another folder (it used to
    // be the checkpoint folder, or the home folder) a relative command finds no script, or a different one.
    V cwd = j["cwd"].or_(s["cwd"]);
    if (!cwd)
      return V::arr({false, "no working directory is on record for it; start it once more from its project folder "
                            "(a current mlp.py records the folder)"});
    if (!isdir(cwd.s())) return V::arr({false, "its working directory no longer exists (" + pstr(cwd) + ")"});
    const char* old = getenv("PATH");
    std::vector<std::pair<str, str>> set = {
        {"MLP_JOB_ID", j["id"].s()}, {"MLP_SESSION_ID", j["session_id"].s()}, {"MLP_URL", fmt("http://127.0.0.1:%d", conf.port)},
        {"PATH", "/opt/homebrew/bin:/usr/local/bin:" + conf.home + "/.local/bin:" + (old ? old : "/usr/bin:/bin")}};
    std::vector<str> env;
    for (char** e = environ; *e; e++) {
      const char* eq = strchr(*e, '=');
      str k = eq ? str(*e, eq - *e) : str(*e);
      if (k == "MLP_PUBLISH_TOKEN") continue;               // (nobody's business but the coordinator's)
      if (std::none_of(set.begin(), set.end(), [&](auto& p) { return p.first == k; })) env.push_back(*e);
    }
    for (auto& p : set) env.push_back(p.first + "=" + p.second);
    V pid((long long)popen_session(j["resume_cmd"].s(), cwd.s(), env, log.fd));
    V started = u::proc_started(pid);
    V p = V::obj({{"pid", pid}, {"returncode", V()}});
    children.set(ks(pid), p);
    groups.set(j["id"].s(), V::obj({{"pgid", pid}, {"started", started}, {"child", p}}));
    sdel(_self_pids, j["id"]);
    db.update("jobs", "id", j["id"], V::obj({{"pid", pid}, {"pid_started", started}, {"pid_self", 0},
                                             {"process_db", _process_db},
                                             {"launch_pgid", pid}, {"launch_started", started}, {"exited", 0}, {"linger_since", V()},
                                             {"released", 0}, {"last_progress_at", u::now()},
                                             {"relaunches", (long long)j["relaunches"].near() + 1}}));
    return V::arr({true, "pid " + pstr(pid)});
  } catch (ApiError& e) { return V::arr({false, e.msg}); }
  catch (BadInput& e) { return V::arr({false, e.msg}); }
  catch (std::exception& e) { return V::arr({false, e.what()}); }
}

// ------------------------------------------------------------------ Kaggle
// What a Kaggle job's resume_cmd points at: ["folder", path] for a notebook folder (pushed as it is), ["slug",
// "user/notebook"] for a notebook that is pulled first, or [None, why]. Accepts the bare folder or slug and the full
// `kaggle kernels push -p <folder>` command.
V Core::kaggle_target(const V& cmd_) {
  str cmd = strip(cmd_.s());
  if (!cmd.empty() && isdir(expanduser(cmd))) return V::arr({"folder", expanduser(cmd)});
  std::vector<str> parts;
  if (!shlex_split(cmd, parts)) parts = split_ws(cmd);
  bool explicit_ = false;        // -p / --path names a folder: if it is missing that is an error, never a slug
  if (parts.size() >= 3 && parts[0] == "kaggle" && parts[1] == "kernels" && parts[2] == "push") {
    parts.erase(parts.begin(), parts.begin() + 3);
    if (!parts.empty() && (parts[0] == "-p" || parts[0] == "--path")) { parts.erase(parts.begin()); explicit_ = true; }
    else if (!parts.empty() && starts(parts[0], "--path=")) { parts = {parts[0].substr(7)}; explicit_ = true; }
  }
  if (parts.size() == 1 && isdir(expanduser(parts[0]))) return V::arr({"folder", expanduser(parts[0])});
  if (explicit_) return V::arr({V(), "the notebook folder given with -p does not exist"});
  if (parts.size() == 1 && is_slug(parts[0])) return V::arr({"slug", parts[0]});
  return V::arr({V(), "resume_cmd must be a notebook folder that exists, a user/notebook slug or "
                      "`kaggle kernels push -p <folder>`"});
}

V Core::kaggle_push(const V&, const V&) { throw std::runtime_error("kaggle_push blocks for minutes: use kaggle_push_async"); }

// Run `kaggle kernels push` for launch generation `gen` of the job. done(True, output): pushed; (False, why): failed;
// ("wait", why): not admitted any more (the Kaggle backend was switched off or the job's lease is no longer granted): the
// job goes back to waiting (kaggle_wait); (None, why): called off: the job is read again immediately before the push,
// after the pull (which can take two minutes), and is pushed only if it still waits for exactly this launch: resuming,
// wanted running, not cancelled, same generation. A push that went out is recorded (dispatched_gen), so a restart does
// not push it again. `done` always runs on a later turn of the loop, once.
void Core::kaggle_push_async(const str& jid, int64_t gen, std::function<void(V ok, str msg)> done) {
  auto finish = [done](V ok, str msg) { loop::post([done, ok, msg] { done(ok, msg); }); };
  auto text = [](str s) { utf8_fix(s); return s; };
  auto guarded = [finish](const std::function<void()>& f) {               // except Exception as e: return False, str(e)
    try { f(); }
    catch (ApiError& e) { finish(false, e.msg); }
    catch (BadInput& e) { finish(false, e.msg); }
    catch (std::exception& e) { finish(false, e.what()); }
  };
  auto run = [finish, guarded](std::vector<str> argv, int timeout, std::function<void(const loop::Out&)> then) {
    loop::Proc p;
    p.argv = argv;
    p.timeout_s = timeout;
    loop::spawn(p, [finish, guarded, argv, timeout, then](loop::Out r) {
      if (r.not_found) return finish(false, "kaggle CLI not installed or not signed in");
      if (r.timeout) {
        V cmd = V::arr();
        for (auto& a : argv) cmd.push(a);
        return finish(false, "Command '" + pstr(cmd) + fmt("' timed out after %d seconds", timeout));
      }
      guarded([&] { then(r); });
    });
  };
  guarded([&] {
    V j = job(jid);
    if (!conf.allow_kaggle)
      return finish(false, "this is a test instance: the kaggle CLI is not called (set MLP_ALLOW_KAGGLE=1 to really push)");
    str kaggle = conf.base + "/venv/bin/kaggle";
    V t = kaggle_target(j["resume_cmd"]);
    if (t[0].is_null()) return finish(false, t[1].s());
    auto push = [this, jid, gen, finish, run, kaggle, text](const str& target, const V& slug) {
      V err = kaggle_own_output(target, slug);
      if (err) return finish(false, err.s());
      V j = job(jid, false);
      if (j.is_null() || !is(j["state"], "resuming") || !is(j["desired"], "running") || j["cancel_requested"] || j["launch_gen"].i() != gen)
        return finish(V(), "called off: the job no longer waits for this push");
      V why = _kaggle_blocked(j);       // admission, once more: the pull can take two minutes
      if (why) return finish("wait", why.s());
      run({kaggle, "kernels", "push", "-p", target}, 180, [this, jid, gen, finish, text](const loop::Out& r) {
        // (last_progress_at: the launch is the notebook's first sign of life; check_silent counts from it)
        if (r.rc == 0)
          db.x("UPDATE jobs SET dispatched_gen=?, last_progress_at=?, relaunches=COALESCE(relaunches,0)+1 "
               "WHERE id=? AND COALESCE(dispatched_gen,0) < ?", {(long long)gen, u::now(), jid, (long long)gen});
        finish(r.rc == 0, usub_tail(strip(text(r.out) + text(r.err)), 300));
      });
    };
    if (!is(t[0], "slug")) return push(t[1].s(), V());
    V slug = t[1];
    str target = conf.run_dir + "/kaggle/" + jid;
    makedirs(target);
    run({kaggle, "kernels", "pull", slug.s(), "-p", target, "-m"}, 120, [finish, push, target, slug, text](const loop::Out& r) {
      if (r.rc != 0) return finish(false, usub_tail(strip(text(r.err.empty() ? r.out : r.err)), 300));
      push(target, slug);
    });
  });
}

// Before a re-push: list the notebook itself in `kernel_sources` of kernel-metadata.json, so Kaggle mounts the output of
// its previous version at /kaggle/input/<notebook>/ and mlp.py can restore the last checkpoint from there (the new run's
// /kaggle/working starts empty). -> None, or why the file could not be changed. A folder without the file is left to
// `kernels push`, which says so.
V Core::kaggle_own_output(const V& folder, const V& slug) {
  str path = (ends(folder.s(), "/") ? folder.s() : folder.s() + "/") + "kernel-metadata.json", raw;
  const char* unread = "kernel-metadata.json could not be read: ";
  if (!u::read_file(path, KAGGLE_META_MAX, raw)) { int e = errno; return e == ENOENT ? V() : V(unread + oserr(e, path)); }
  if (!u::utf8(raw)) return str(unread) + "it is not valid UTF-8";
  V meta;
  try { meta = parse_json(raw); } catch (JsonError& e) { return unread + e.msg; }
  if (!meta.is_obj()) return "kernel-metadata.json is not a JSON object";
  V own = meta["id"].or_(slug);
  V srcs = meta["kernel_sources"].is_arr() ? meta["kernel_sources"].copy() : V::arr();
  if (!own.is_str() || own.empty() || srcs.contains(own)) return V();
  srcs.push(own);
  meta.set("kernel_sources", srcs);
  str tmp = path + ".mlp.tmp", out;
  dump_indent(out, meta, 0);
  if (out.size() > KAGGLE_META_MAX) out = dumps(meta);       // (never larger than what can be read again: without the indentation and the \uXXXX)
  if (out.size() > KAGGLE_META_MAX) return "kernel-metadata.json could not be written: it would be larger than 1 MB";
  bool renaming;
  if (!u::write_file(path, tmp, out, &renaming))
    return "kernel-metadata.json could not be written: " + oserr(errno, tmp) + (renaming ? " -> " + prepr(V(path)) : str());
  return V();
}

// Why a Kaggle re-push that was admitted may not go out after all, or None.
V Core::_kaggle_blocked(const V& j) {
  if (!settings()["backends"].get("kaggle", true)) return "the Kaggle backend is switched off";
  if (j["relaunch_lease"]) {
    V l = db.one("SELECT status FROM leases WHERE id=?", {j["relaunch_lease"]});
    if (l.is_null() || !is(l["status"], "granted")) return "its lease is no longer granted";
  }
  return V();
}

// A push found, right before it went out, that the job is not admitted any more: back in the line (relaunch_tick admits it
// again, or says why it cannot).
V Core::kaggle_wait(const V& jid, const V& gen, const V& why) {
  V j = job(jid, false);
  if (j.is_null() || !is(j["state"], "resuming") || !is(j["desired"], "running") || j["launch_gen"].i() != gen.i()) return V();
  _relaunch_why.set(ks(jid), V::obj({{"actor", ""}, {"src", "claude"}, {"key", V()}}));
  _job_update(j, V::obj({{"relaunch_wait", 1}}));
  u::log("INFO", "kaggle push of " + pstr(jid) + " held back: " + pstr(why));
  return V();
}

// ------------------------------------------------------------------ start of the coordinator
// What only lived in memory is rebuilt from the DB when the coordinator starts: every live cloud job's control doc is
// pushed again (a change made just before the restart may never have reached the relay), and Kaggle jobs that were waiting
// for their re-push are queued again.
V Core::on_startup() {
  for (auto& j : db.q("SELECT id FROM jobs WHERE backend IN ('colab','kaggle') AND (state != 'finished' OR updated_at > ?) "
                      "AND archived_at IS NULL", {u::now().d() - 86400}))
    sadd(relay_dirty, j["id"]);
  // Cloud jobs that finished in the last 7 days under a version that did not drain finished jobs may have left what they sent
  // last at the relay. Once, at the first start of a version that does, they get a final drain too (a drain that finds their
  // lists empty ends it).
  if (!db.kv_get("final_drain_marked", false)) {
    db.x("UPDATE jobs SET final_drain=1 WHERE state='finished' AND backend IN ('colab','kaggle') AND "
         "COALESCE(ended_at, updated_at, 0) > ?", {u::now().d() - 7 * 86400});
    db.kv_set("final_drain_marked", true);
  }
  // A lease without a session (rows from before a session was required, or whose session row is gone) is invisible to the
  // reaper, which goes session by session: it would hold its slot for good. (not the slot of a job that is still there: a
  // relaunch of a job without a session holds one, see _relaunch_admit; reap lets it go when the job has stopped)
  std::vector<V> orphans;
  for (auto& l : db.q("SELECT * FROM leases WHERE status IN ('granted','queued') AND "
                      "(COALESCE(session_id,'')='' OR session_id NOT IN (SELECT id FROM sessions))"))
    if (!(l["job_id"] && _lease_job_alive(l))) orphans.push_back(l["id"]);
  for (auto& id : orphans) release_lease(id, "no session");
  if (!orphans.empty())     // (no session, so nothing says whether they were private: the line stays local)
    event(fmt("Released %zu lease(s) that belonged to no session", orphans.size()), "warn", "claude", V(), V(), true);
  // (not the ones whose push already went out before the restart: dispatched_gen has caught up. A row from before generations
  // were counted has neither number: it is queued as launch 1.)
  db.x("UPDATE jobs SET launch_gen=1 WHERE backend='kaggle' AND state='resuming' AND released=1 "
       "AND COALESCE(launch_gen,0)=0");
  // jobs from before sizes were kept on the job: taken once from their newest lease row (one that says anything: not a 0/0
  // relaunch slot, see _relaunch_admit)
  for (auto& j : db.q("SELECT id FROM jobs WHERE state != 'finished' AND archived_at IS NULL AND resources IS NULL")) {
    V last;
    db.each("SELECT * FROM leases WHERE job_id=? AND (status IN ('granted','queued') OR "
            "granted_at IS NOT NULL) ORDER BY created_at DESC, rowid DESC", {j["id"]},
            [&](V& l) { if (!u::lease_sized(l)) return true; last = l; return false; });
    if (last) db.update("jobs", "id", j["id"], V::obj({{"resources", sizes_of(last)}}));
  }
  // They go through admission again (relaunch_tick), not straight into the queue: the backend may be off now, or their GPU
  // lease gone.
  for (auto& j : db.q("SELECT id FROM jobs WHERE backend='kaggle' AND state='resuming' AND released=1 "
                      "AND desired='running' AND resume_cmd IS NOT NULL AND archived_at IS NULL "
                      "AND COALESCE(dispatched_gen,0) < COALESCE(launch_gen,0)")) {
    db.x("UPDATE jobs SET relaunch_wait=1, waiting_since=COALESCE(waiting_since, ?) WHERE id=?", {u::now(), j["id"]});
    relaunch_tick(j["id"]);
  }
  return V();
}

// A job that no longer runs (exited, runtime released, crashed, cancelled) holds nothing.
V Core::release_job_leases(const V& jid, const V& why) {
  for (auto& l : db.q("SELECT id FROM leases WHERE job_id=? AND status IN ('granted','queued')", {jid})) release_lease(l["id"], why);
  return V();
}
