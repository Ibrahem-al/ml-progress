// What jobs report (state, progress, relay items), what their silence means, stop/cancel, sleep and wake.
#include "core.h"
#include <algorithm>
#include <unordered_set>

#pragma STDC FP_CONTRACT OFF      // the same doubles as Python: a fused multiply-add moves min_restore_step by one

namespace {
bool is(const V& v, const char* s) { return v.is_str() && v.s() == s; }
bool in(const V& v, std::initializer_list<const char*> l) { for (auto s : l) if (is(v, s)) return true; return false; }
// `v in <set>`: a list or a dict is not hashable
template <size_t N> bool in_names(const V& v, const char* const (&a)[N]) {
  if (v.is_arr() || v.is_obj()) throw BadInput{v.is_arr() ? "unhashable type: 'list'" : "unhashable type: 'dict'"};
  return v.is_str() && in_set(a, v.s());
}
double now() { return u::now().d(); }

// Python's "..." % (...) with every argument already a string: %s and %d take the next one
str pct(const char* f, std::initializer_list<str> args) {
  str o; auto a = args.begin();
  for (; *f; f++) {
    if (*f != '%') { o += *f; continue; }
    f++;
    if (*f == '%') o += '%'; else if (a != args.end()) o += *a++;
  }
  return o;
}
// "%d" of an int or a float
str dd(const V& v) {
  if (!v.is_dbl()) return std::to_string(v.i());
  if (std::isnan(v.d_)) throw BadInput{"cannot convert float NaN to integer"};
  if (std::isinf(v.d_)) throw BadInput{"cannot convert float infinity to integer"};
  return fmt("%.0f", std::trunc(v.d_) + 0.0);
}
// int(x) of a finite float. One that does not fit in 64 bits stays a float (Python has big ints; storing one fails, see fits())
V whole(const V& v) {
  double d = std::trunc(v.d());
  return d >= -9223372036854775808.0 && d < 9223372036854775808.0 ? V((long long)d) : V(d);
}
void fits(const V& v) { if (v.is_dbl()) throw BadInput{"Python int too large to convert to SQLite INTEGER"}; }

// A caught exception as [Python class name, message]: only for the quarantine table and the log
V err_of(const BadInput& e) {
  const str& m = e.msg;
  const char* c = "ValueError";
  if (starts(m, "Error binding parameter")) c = "InterfaceError";
  else if (has_sub(m, "too large") || starts(m, "signed integer is") || starts(m, "cannot convert float infinity") || m == "cannot convert float to integer") c = "OverflowError";
  else if (starts(m, "unhashable") || has_sub(m, "not iterable") || has_sub(m, "not supported between") || has_sub(m, "argument must be") ||
           has_sub(m, "expected string") || has_sub(m, "unsupported operand")) c = "TypeError";
  return V::arr({c, m});
}
bool is_sqlite(const std::exception& e) { return starts(e.what(), "sqlite: "); }
// sqlite3.OperationalError (the database, not the data): everything but a constraint or type mismatch
bool operational(const std::exception& e) {
  str m = e.what();
  return is_sqlite(e) && !has_sub(m, "constraint") && !has_sub(m, "datatype mismatch") && !has_sub(m, "too big");
}
V err_of(const std::exception& e) {
  str m = e.what();
  if (is_sqlite(e)) return V::arr({operational(e) ? "OperationalError" : has_sub(m, "too big") ? "DataError" : "IntegrityError", m.substr(8)});
  return V::arr({"RuntimeError", m});
}

#define PUB_S "SELECT id FROM sessions WHERE COALESCE(private,0)=0"
#define PUB_T "SELECT id FROM tabs WHERE COALESCE(private,0)=0 AND (COALESCE(session_id,'')='' OR session_id IN (" PUB_S "))"
#define PUB_J "SELECT id FROM jobs WHERE COALESCE(private,0)=0 AND (COALESCE(session_id,'')='' OR session_id IN (" PUB_S ")) " \
              "AND (COALESCE(tab_id,'')='' OR tab_id IN (" PUB_T "))"
}  // namespace

V Core::report_state(const V& jid, const V& b_, const V& via_relay_) {
  V j = job(jid), b = b_;
  const bool via_relay = (bool)via_relay_;
  if (b.is_str()) b = V::obj({{"state", b}});
  if (!b.is_obj()) throw ApiError{400, "expected a state name or an object with a state"};
  V st = b["state"];
  if (!in_names(st, JOB_STATES)) {
    V names = V::arr(); for (auto s : JOB_STATES) names.push(s);
    throw ApiError{400, "state must be one of " + prepr(names)};
  }
  // a late report from an archived orphan is the job itself, alive after all: back on the board first
  j = lifecycle::revive(*this, j, "reported its state again");
  if (is(j["state"], "finished")) {
    // finished is final: a duplicate 'finished' (mlp.py sends it twice) or a late report must not repeat the event or
    // reopen the job. A 'running' report reopens it only when it means that the job was started again on this Mac: a
    // local report, for a Mac job, and not from the very process that had finished it.
    bool again = is(st, "running") && !via_relay && is(j["backend"], "mac");
    if (again && b["pid"] && j["pid"] && std::trunc(u::fnum(b["pid"], 0).d()) == j["pid"].d() &&
        !j["pid_started"].is_null() && u::proc_started(j["pid"]) == j["pid_started"])
      again = false;
    if (!again) return control(j);
  }
  if (is(st, "finished") && !via_relay && b["wrapper"] && is(j["backend"], "mac") && j["exited"] && in(j["state"], {"paused", "needs_relaunch"})) {
    V inferred = _wrapper_exits.pop(jid.s());
    if (!(inferred && is(j["state"], "needs_relaunch") && is(j["desired"], "running") && !j["reason"] && !j["resume_owed"] &&
          !j["cancel_requested"] && inferred == V::arr({b["child_pid"], j["updated_at"]}) && j["pid"] == b["child_pid"] &&
          now() - j["updated_at"].d() < 30))
      // Cooperative checkpoints, holds and deliberate stops must survive the wrapper's exit.
      return control(j);
  }
  V r_stop = _stops[jid.s()];
  if (is(st, "finished") && !via_relay && b["wrapper"] && !r_stop.is_null() && in(r_stop["stage"], {"term", "kill"}) &&
      j["resume_owed"] && is(j["desired"], "running")) {
    // Stop then Resume on an `mlp run` job: wrapper's exit report must trigger the owed relaunch, not finish it
    if (_stop_gone(j, r_stop)) _stops_tick(V(false));
    else db.update("jobs", "id", jid, V::obj({{"last_progress_at", now()}}));
    return control(job(jid));
  }
  if (in(st, {"finished", "needs_relaunch"}) && !via_relay && !r_stop.is_null() && r_stop["force_now"] &&
      in(r_stop["stage"], {"term", "kill"}) && is(j["reason"], "user") && is(j["desired"], "paused") && !j["exited"]) {
    // Wrapper (`mlp run`) saying "finished", or plain mlp.py saying "needs_relaunch" on immediate SIGTERM during a user
    // Stop / Stop after next save: land paused with RAM freed once the process/group is gone.
    if (_stop_gone(j, r_stop)) {
      _stops.pop(jid.s());
      _land_user_stop(j);
    } else {
      db.update("jobs", "id", jid, V::obj({{"last_progress_at", now()}}));
    }
    return control(job(jid));
  }
  j = _heard(j, b, st);
  const bool gone = b["exited"] || b["released"];
  if (is(st, "paused") && gone && !is(j["backend"], "mac") && j["released"] && is(j["desired"], "running") &&
      in(j["state"], {"resuming", "needs_relaunch"}))
    // the same release reported again (the relay delivers at least once): its relaunch is already under way
    return control(j);
  V f = V::obj({{"state", st}, {"last_progress_at", now()}, {"reported", 1}});
  V note;
  if (b["pid"] && !via_relay) f.update(_pid_fields(j, b));
  if (!via_relay && is(j["backend"], "mac") && clean_cwd(b["cwd"]))
    f.set("cwd", b["cwd"]);       // an attaching process says where it was started: a relaunch runs there
  const bool cloud = !is(j["backend"], "mac");
  // (a cloud job waiting to be relaunched: its new runtime may have read the control doc before the Resume had reached
  // the relay, holds at start and says 'paused' through the relay. A relayed report that is not the end of a runtime
  // never takes a Resume back. stopped_saved: mlp.py honouring "Stop after next save" reports paused + exited while
  // desired is still running: that is the user's own stop, not a pause overtaken by a Resume)
  const bool stopped_saved = is(st, "paused") && j["stop_after_epoch"] && gone && (b["reason"].is_null() || is(b["reason"], "user"));
  if (is(st, "paused") && is(j["desired"], "running") && !stopped_saved && !j["cancel_requested"] &&
      !(cloud && is(b["reason"], "sleep")) &&
      (in(j["state"], {"resuming", "running"}) || (cloud && via_relay && !gone && is(j["state"], "needs_relaunch")))) {
    // stale: the job paused, but a resume arrived meanwhile; it will see desired=running next poll
    if (gone) {
      V lf = _linger_fields(j, b, f), g = lf.copy();
      g.update(V::obj({{"exited", 1}, {"released", b["released"] ? V(1) : j["released"]}, {"state", "paused"}, {"paused_at", now()}}));
      db.update("jobs", "id", jid, g);
      if (lf["linger_since"] && b["process_alive"].is_bool() && b["process_alive"]) _linger_flag(j);
      return request_resume(jid, "resume requested while it was stopping");
    }
    db.update("jobs", "id", jid, V::obj({{"last_progress_at", now()}}));
    return control(j);
  }
  if (is(st, "paused") && gone && j["cancel_requested"]) {
    // Cancel wins over a paused+exited report (e.g. Cancel pressed right as Stop after next save fired)
    f.update(V::obj({{"state", "finished"}, {"end_reason", "cancelled"}, {"exited", 1}, {"exit_after_save", 0},
                     {"stop_after_epoch", 0}, {"relaunch_wait", 0}, {"relaunch_lease", V()}}));
    sdel(pending_kaggle, jid);
    if (!_linger_fields(j, b, f)["linger_since"]) release_job_leases(jid, "job cancelled");
    note = pct("'%s' cancelled", {pstr(j["label"])});
    st = "finished";
  } else if (is(st, "paused")) {
    f.set("paused_at", is(j["state"], "paused") ? j["paused_at"] : V(now()));
    f.set("desired", "paused");
    if (cloud && is(b["reason"], "sleep") && !is(j["desired"], "paused"))
      // a cloud job paused itself because the Mac it needs is asleep/unseen: it resumes by itself once the Mac is seen
      // again, so don't turn this into a held pause
      f.set("desired", j["desired"].or_("running"));
    if (in_names(b["reason"], PAUSE_REASONS) && !is(j["reason"], "user")) f.set("reason", b["reason"]);
    else if (!j["reason"]) f.set("reason", "user");
    if (b["exited"]) f.set("exited", 1);
    if (b["released"]) { f.set("released", 1); f.set("exited", 1); }
    if (stopped_saved) f.update(V::obj({{"reason", "user"}, {"desired", "paused"}, {"exit_after_save", 0}}));
    if (!is(j["state"], "paused")) {
      note = pct("'%s' is paused (%s)%s", {pstr(j["label"]), pstr(reason_words(f.get("reason", j["reason"]))),
                                           b["released"] ? "; runtime released" : b["exited"] ? "; process saved and stopped" : "; saved"});
      if (stopped_saved)
        note = pct("'%s' stopped after its save (RAM freed); Resume relaunches it from its last save.", {pstr(j["label"])});
    }
  } else if (is(st, "running")) {
    const bool restarted = is(j["state"], "finished");      // same label + checkpoint dir started again
    f.update(V::obj({{"exited", 0}, {"released", 0}, {"running_since", now()}, {"relaunch_wait", 0}, {"linger_since", V()}}));
    if (is(j["desired"], "paused") && !restarted) {
      // a pause is still requested (the report was sent just before the process saw it, or a relaunched process is
      // attaching): keep the request, its reason and exit_after_save. The process pauses at its next step.
      f.set("state", "pausing");
    } else {
      f.update(V::obj({{"reason", V()}, {"exit_after_save", 0}, {"desired", "running"}}));
      if (restarted)      // otherwise the old cancel/stop request would end the new run at once
        // (and the finished run's last step is not what this one is expected to resume from)
        f.update(V::obj({{"cancel_requested", 0}, {"stop_after_epoch", 0}, {"end_reason", V()}, {"step", 0},
                         {"fresh_pending", 0}, {"fresh_start", 0}, {"older_pending", 0}, {"accept_older", 0}}));
      if (!is(j["state"], "running")) note = pct("'%s' is running", {pstr(j["label"])});
    }
  } else if (is(st, "finished")) {
    V er = in(b["end_reason"], {"done", "cancelled", "failed", "stopped"}) ? b["end_reason"] : V("done");
    f.set("end_reason", er); f.set("exited", 1);
    if (is(er, "failed") && b["wrapper"].is_bool() && b["wrapper"] && !cloud && !via_relay) {
      V code = b["exit_code"], stage = b["failure_stage"];
      if (code.is_int() && code.i() >= 1 && code.i() <= 255) {
        f.set("reason", pct("The command exited with code %d.", {dd(code)}));
      } else if (stage.is_str()) {
        // Only established messages go into history. Never store raw exceptions, environment variables or arguments here.
        f.set("reason", is(stage, "lease") ? "The launcher could not obtain a resource lease."
                      : is(stage, "refused") ? "The requested resources were refused."
                      : is(stage, "missing") ? "The executable could not be found."
                      : is(stage, "permission") ? "Permission to start the command was denied."
                      : is(stage, "spawn") ? "The command could not start."
                      : "The launcher stopped before the command started.");
      }
    }
    sdel(pending_kaggle, jid);
    if (!_linger_fields(j, b, f)["linger_since"]) release_job_leases(jid, "job finished");
    note = pct("'%s' finished (%s)", {pstr(j["label"]), pstr(er)});
  } else if (is(st, "needs_relaunch")) {
    f.set("exited", 1);
    note = pct("'%s' needs relaunch", {pstr(j["label"])});
  }
  if ((is(st, "paused") && gone) || is(st, "finished"))
    // its process has ended: a "Stop after next save" still on record must not stop the relaunch at once
    f.set("stop_after_epoch", 0);
  if (is(st, "running")) resolve_flags(jid, "lingering");
  else f.update(_linger_fields(j, b, f));
  j = _job_update(j, f, note);
  if (!is(st, "running") && shas(_frozen, jid)) _frozen_tick();
  if (f["linger_since"] && b["process_alive"].is_bool() && b["process_alive"]) _linger_flag(j);
  if ((is(st, "needs_relaunch") || (is(st, "paused") && gone)) && !f["linger_since"])
    release_job_leases(jid, "job stopped");     // its process or runtime is gone
  if (is(st, "needs_relaunch") && j["resume_owed"] && is(j["desired"], "running") && is(j["backend"], "mac"))
    // the user pressed Resume after the guard's SIGTERM had been delivered: that Resume is honoured now, with one
    // relaunch (through admission, once this process has really exited)
    return request_resume(jid, "Resume was pressed while it was being force-stopped");
  if (is(st, "paused") && gone && !is(j["backend"], "mac") && is(j["desired"], "running") &&
      (mac_awake || !(j["needs_mac"] || settings()["pause_cloud_on_sleep"])))
    // a cloud job that paused itself while the Mac slept has now released its runtime, but the Mac is awake again or the
    // job never had to wait for it: nothing will poll for "running" any more, so relaunch it now
    return request_resume(jid, "its runtime was released while it waited for the Mac");
  return control(j);
}

V Core::progress(const V& jid, const V& b, const V& via_relay_) {
  V j = job(jid);
  const bool via_relay = (bool)via_relay_;
  const bool archived = (bool)j["archived_at"];
  j = lifecycle::revive(*this, j, "reported progress again");
  const bool done = is(j["state"], "finished");      // a late report: its numbers are kept, nothing else changes
  // A runtime previously known to have exited may send a fresh progress-only report after the archive. Treat it just
  // like a formerly silent worker.
  const bool back = (archived || j["presumed_gone"]) && !done;
  if (back) j = _heard(j, b, b["state"], archived);
  V f = V::obj({{"last_progress_at", now()}, {"reported", 1}});
  for (auto k : {"step", "total_steps"}) { V x = u::fnum(b[k]); if (!x.is_null()) f.set(k, whole(x)); }
  for (auto k : {"epoch", "last_checkpoint_at", "compute_s", "vram_pct"}) { V x = u::fnum(b[k]); if (!x.is_null()) f.set(k, x); }
  // A delayed launcher attachment must not take the place of an already attached training process or reset its progress.
  if (b["pid"] && !via_relay && !done && !(b["wrapper"] && j["pid_self"])) f.update(_pid_fields(j, b));
  const double old_ckpt = j["last_checkpoint_at"].d();
  bool hold = false;
  if (!done) {
    V rate = _step_rate(j, f, via_relay);
    if (rate) f.set("step_rate", rate);
    const bool here = !(b["exited"] || b["released"]);        // the reporting runtime or process is there
    V from = u::fnum(b["resumed_from_step"]);
    if (!from.is_null()) hold = (bool)_check_resume(j, whole(from), here);
    const bool held = hold || j["fresh_pending"] || j["older_pending"];
    if (held && here && (j["exited"] || j["released"]) && !in(b["state"], {"finished", "needs_relaunch"}))
      // A runtime that reports while its job is held is the one waiting for the user's word: it is present, whatever the
      // runtime before it left on record. Resume then answers it through the control doc (fresh_start / accept_older)
      // instead of launching a second one beside it.
      f.update(V::obj({{"exited", 0}, {"released", 0}, {"relaunch_wait", 0}, {"waiting_since", V()}}));
    if (hold || (held && !f["step"].is_null() && lt(f["step"], j["step"].or_(0)))) {
      // the last known step stays, also through the held process's own reports: it is what the job is expected to resume
      // from, until the user says that a fresh start (or the older checkpoint) is wanted
      f.pop("step");
    } else if ((j["fresh_start"] || j["accept_older"]) && f["last_checkpoint_at"].d() > old_ckpt) {
      f.set("fresh_start", 0); f.set("accept_older", 0);      // it has a checkpoint of its own now
    }
    if (!is(j["backend"], "mac") && !f["step"].is_null() && f["step"] != j["step"]) {
      // the control doc at the relay carries expected_step, which a relaunched runtime reads: refreshed when the step
      // moves, at most every 10 minutes per job
      V sent = _doc_step[jid.s()];
      if (sent.is_null() || now() - sent[1].d() > 600) {
        _doc_step.set(jid.s(), V::arr({f["step"], now()}));
        sadd(relay_dirty, jid);
      }
    }
  }
  const bool newer = f["last_checkpoint_at"].d() > old_ckpt, new_save = newer && !f["last_checkpoint_at"].is_null();
  if (newer)
    // only a NEW checkpoint clears the "no checkpoint for 15 min" flag: mlp.py repeats the old time in every report
    resolve_flags(jid, "checkpoint");
  // "Stop after next save" (stop_after_epoch): a genuinely NEW save has landed. mlp.py acts on it itself (it reports
  // paused + exited right after its save; report_state clears the request then), so only a Mac job that is not mlp.py is
  // stopped from here.
  const bool stop_saved = !done && !hold && j["stop_after_epoch"] && new_save && is(j["backend"], "mac") &&
                          !(j["pid_self"] || f["pid_self"]) && in(j["state"], {"running", "resuming"}) &&
                          (b["state"].is_null() || is(b["state"], "running")) && !b["exited"] && !b["paused"];
  if (stop_saved) f.set("stop_after_epoch", 0);
  fits(f["step"]); fits(f["total_steps"]);
  db.update("jobs", "id", jid, f);
  if (b["metrics"].is_obj()) {
    V run = b["run"].or_(j["label"]), step = f.get("step", j["step"]);
    const V private_ = V((bool)b["private"]);
    for (auto& m : b["metrics"].kv())
      insert_metric(V::obj({{"session_id", j["session_id"]}, {"tab_id", j["tab_id"]}, {"job_id", jid}, {"run", run},
                            {"step", step}, {"name", V(m.first)}, {"value", m.second}, {"source", "claude"}, {"private", private_}}));
  }
  if (hold) {
    // (its state was set by _check_resume; whatever this report says about running is void)
    changed();
    return control(job(jid));
  }
  if (stop_saved) {
    // right after the save: a process group/pid the coordinator may signal is stopped cleanly (SIGTERM + SIGCONT, RAM
    // freed) and lands in paused (reason user, exited: _land_user_stop); a cooperative job is asked
    // to save and stop by whoever holds it
    if (!_authority(job(jid))[0].is_null()) request_stop(jid, "user");
    else request_pause(jid, "user", V(true));
    changed();
    return control(job(jid));
  }
  if (done) {
    // No progress report changes a finished job: not its state, not the process on record. Only POST /jobs/{id}/state
    // running from a new attachment starts a finished job again.
    changed();
    return control(job(jid));
  }
  if (f["vram_pct"].d() > 90)
    flag("vram", jid.s() + "|vram", fmt("VRAM above 90%% (%.0f%%) on '%s'", f["vram_pct"].d(), pstr(j["label"]).c_str()),
         j["session_id"], jid, j["tab_id"]);
  if (is(j["desired"], "running") && !b["paused"] && !b["state"] && !b["exited"] && !b["released"] &&
      (is(j["state"], "resuming") || (back && is(j["state"], "needs_relaunch"))))
    return report_state(jid, V::obj({{"state", "running"}}), via_relay_);
  if (back && is(j["state"], "paused") && is(j["desired"], "paused") && !j["exited"] &&
      (b["state"].is_null() || is(b["state"], "running")) && !b["paused"]) {
    // its pause was completed for it while it was silent, and it is still training: it pauses when it reads its control
    // state, and says so then
    _job_update(j, V::obj({{"state", "pausing"}}));
    return control(job(jid));
  }
  const bool new_flags = (b["released"] && !j["released"]) || (b["exited"] && !j["exited"]);
  if (in_names(b["state"], JOB_STATES) && (b["state"] != j["state"] || new_flags)) {
    // (the pid goes along: report_state needs it to tell which process is reporting)
    V r = V::obj();
    for (auto k : {"state", "reason", "exited", "released", "end_reason", "pid", "self_pid", "process_alive"})
      if (b.has(k)) r.set(k, b[k]);
    return report_state(jid, r, via_relay_);
  }
  changed();
  j.update(f);          // = job(jid): nothing but the update above has touched the row (one query less for every report)
  return control(j);
}

// The job's recent speed in steps per second, from this report and the one before (a moving average), or None when the
// two say nothing about it. Seconds of compute when the job counts them (mlp.py does); else the time between two local
// reports (relayed ones arrive in batches).
V Core::_step_rate(const V& j, const V& f, const V& via_relay) {
  const V &nw = f["step"], &old = j["step"];
  if (nw.is_null() || old.is_null() || !lt(old, nw)) return V();
  double dt = 0;
  if (!f["compute_s"].is_null() && !j["compute_s"].is_null() && f["compute_s"].d() > j["compute_s"].d())
    dt = f["compute_s"].d() - j["compute_s"].d();
  else if (!via_relay && is(j["state"], "running") && j["last_progress_at"])
    dt = now() - j["last_progress_at"].d();
  if (!(0.2 <= dt && dt <= 900)) return V();
  const double inst = (nw.is_int() && old.is_int() ? (double)(nw.i() - old.i()) : nw.d() - old.d()) / dt;
  return !j["step_rate"] ? V(inst) : V(0.7 * j["step_rate"].d() + 0.3 * inst);
}

static double rate_of(const V& j, int64_t last) {       // 0: unknown
  return j["step_rate"] ? j["step_rate"].d() : j["compute_s"].d() > 0 ? (double)last / j["compute_s"].d() : 0;
}

// The lowest step a relaunch may resume from without losing more than RESUME_LOSS_S of work at the job's recent rate, or
// None when that is unknown. _check_resume holds a job below it; the control docs carry it as min_restore_step, so that
// mlp.py holds before its first step by itself.
V Core::_restore_floor(const V& j) {
  const int64_t last = j["step"].near();
  if (last <= 0) return V();
  const double rate = rate_of(j, last);
  if (rate <= 0) return V();
  const double low = std::ceil((double)last - rate * (double)RESUME_LOSS_S);
  if (std::isinf(low)) throw BadInput{"cannot convert float infinity to integer"};
  return low <= 0 ? V(0) : whole(low);
}

// N1: the lowest checkpoint step the job may resume from without the user's OK (15 minutes of work at its rate, below the
// last known step), or None: unknown, or the user has already said yes to an older checkpoint or to a fresh start.
V Core::min_restore_step(const V& j) {
  if (j["accept_older"] || j["fresh_start"]) return V();
  return _restore_floor(j);
}

// A job says which step it resumed from (mlp.py, in its first report after a restore). If that is far behind the last step
// the coordinator knew, the relaunch did not find the newest checkpoint: an error flag, and the job is held until the
// user's Resume says that this is wanted. -> True: held; the report's step is not taken over.
// present: the report comes from a runtime or process that is there (not its last word): it is marked present before it is
// held, so that Resume answers it instead of launching another one.
V Core::_check_resume(const V& j, const V& at, const V& present) {
  const int64_t last = j["step"].near();
  if (at.d() < 0 || last <= 0 || !lt(at, V(last))) return V(false);
  const bool zero = at.i() == 0;
  if (zero && j["fresh_start"]) return V(false);        // the user said it may start over
  const double rate = rate_of(j, last);
  const double lost = rate != 0 ? (double)(last - at.i()) / rate : 0;       // 0: unknown (at < last, so it is never 0 otherwise)
  const V floor = _restore_floor(j);      // (the same line as the control docs' min_restore_step, so both sides agree)
  if (!zero && (floor.is_null() || !lt(at, floor))) return V(false);
  const str label = pstr(j["label"]), a = dd(at), l = std::to_string(last), min = dd(V(lost / 60));
  flag("resume", pstr(j["id"]) + "|resume", pct("'%s' resumed from step %d, last known step %d%s", {
         label, a, l, lost != 0 ? pct(" (about %d min of work lost)", {min}) : ""}),
       j["session_id"], j["id"], j["tab_id"], 0, false, "error");
  V f = present ? V::obj({{"exited", 0}, {"released", 0}, {"relaunch_wait", 0}}) : V::obj();
  if (!zero) {
    // An older checkpoint than the one the job should have: held like the one below, until Resume accepts it
    // (request_resume sets accept_older and takes the older step over).
    if (!j["older_pending"] || j["older_step"] != at) {
      f.update(V::obj({{"state", "paused"}, {"desired", "paused"}, {"reason", pct(OLDER_CHECKPOINT, {a, l, min})},
                       {"older_pending", 1}, {"older_step", at}, {"accept_older", 0}, {"paused_at", now()}}));
      _job_update(j, f, pct("'%s' resumed from an older checkpoint (step %d, last known step %d, about %d min of work "
                            "lost): it is held instead of training on from there. Press Resume to continue from step %d",
                            {label, a, l, min, a}), "error");
    }
    return V(true);
  }
  // Nothing to resume from at all: the job is held (a current mlp.py waits by itself before its first step; an older one
  // pauses when it reads this) until Resume says that a fresh start is wanted.
  if (!j["fresh_pending"]) {
    f.update(V::obj({{"state", "paused"}, {"desired", "paused"}, {"reason", NO_CHECKPOINT}, {"fresh_pending", 1}, {"paused_at", now()}}));
    _job_update(j, f, pct("'%s' found no checkpoint to resume from (last known step %d): it is held instead of training "
                          "from step 0. Press Resume to start it fresh", {label, l}), "error");
  }
  return V(true);
}

// A report from a job whose runtime or process had been taken to be gone because it was silent (check_silent). Unless the
// report itself says that it has stopped, it is evidently there: the 'exited'/'released' marks set for it are taken back.
V Core::_heard(const V& j, const V& b, const V& st, const V& archived) {
  if (!j["presumed_gone"] && !archived) return j;
  const bool gone = b["exited"] || b["released"] || in(st, {"finished", "needs_relaunch"});
  V f = V::obj({{"presumed_gone", 0}});
  if (!gone) { f.set("exited", 0); f.set("released", 0); }
  const V id = j["id"];
  db.update("jobs", "id", id, f);
  resolve_flags(id, "silent");
  if (!gone)
    event(pct("'%s' is reporting again (it had been silent and was taken to be gone). A lease it held "
              "was released then: request it again", {pstr(j["label"])}), "warn", "claude", j["session_id"], j["tab_id"],
          V((bool)j["private"]), id);
  return job(id);
}

// A complete relay drain covered these jobs and found nothing for them: a finished job among them has nothing left at the
// relay and leaves the drain population.
V Core::final_drained(const V& jids) {
  for (auto& jid : jids) db.x("UPDATE jobs SET final_drain=0 WHERE id=? AND state='finished' AND final_drain=1", {jid});
  return V();
}

// app.relay_drain: one pass over the relay buffers of the live cloud jobs has ended. ok: every page was fetched and
// applied; jobs: the ids it covered (None: every cloud job that is not finished). Two good ones in a row that covered a
// job, both after its last report, mean that everything it had sent has arrived (_silent_for). A pass that failed, or
// that could not run at all, proves nothing and clears what there was: old good passes are no evidence for the time since.
V Core::drain_pass(const V& ok, const V& jobs) {
  if (!ok) { set_drains_ok(0); return V(); }
  _drains_ok = V(_drains_ok.i() + 1);
  const double t = now();
  V ids = jobs;
  if (ids.is_null()) { ids = V::arr(); for (auto& j : active_jobs(true)) ids.push(j["id"]); }
  for (auto& jid : ids) {
    V seen = _drain_seen[ks(jid)];
    _drain_seen.set(ks(jid), V::arr({seen ? seen[1] : V(0), t}));
  }
  return V();
}

// Have two complete relay drains covered this cloud job since its last report, the newer one recently (drains run every minute)?
V Core::_drained_since(const V& j) {
  const V seen = _drain_seen[ks(j["id"])];
  return V(_drains_ok.i() >= 2 && seen && seen[0].d() > j["last_progress_at"].d() && now() - seen[1].d() <= DRAIN_FRESH_S);
}

// Should something be reporting for this job right now?
V Core::_expected(const V& j) {
  if (is(j["state"], "finished") || j["relaunch_wait"]) return V(false);
  if (j["exited"] || j["released"])
    // ...a Kaggle notebook that was pushed for the current launch should come up and report
    return V(is(j["backend"], "kaggle") && is(j["state"], "resuming") && is(j["desired"], "running") && j["launch_gen"].i() > 0 &&
             !shas(pending_kaggle, j["id"]) && j["dispatched_gen"].i() == j["launch_gen"].i());
  if (is(j["state"], "paused") && !is(j["backend"], "mac"))
    return V(true);       // paused with its runtime kept warm: mlp.py goes on polling (and reporting) every minute
  return V(in(j["state"], {"running", "resuming", "pausing"}) || j["cancel_requested"]);
}

// For how many seconds a job has said nothing, or None when its silence proves nothing:
// - a Mac job with a process on record (check_jobs looks at the process itself), and a Mac job without one while its
//   session is still there (it runs the job by hand and may never report). "Still there" means not ended for what the
//   coordinator does by itself; when the user cancels (auto=False), a session that has stopped sending heartbeats (stale)
//   no longer counts either;
// - with auto (the coordinator acts by itself): while the Mac sleeps, and for a cloud job until two complete relay drains in
//   a row have covered it since the last wake and since its last report, so that nothing it sent is still on its way.
// The silence counts from the last report, from the start or resume of the job, from the end of its session (Mac), and, with
// auto, from the coordinator's own start and the last wake (Mac).
V Core::_silent_for(const V& j, const V& auto_) {
  double last = std::max({j["last_progress_at"].d(), j["running_since"].d(), j["created_at"].d()});
  const bool mac = is(j["backend"], "mac");
  if (mac) {
    if (j["pid"] || !_group_state(j["id"]).is_null()) return V();
    const V ses = j["session_id"] ? session(j["session_id"], V(false)) : V();
    if (!ses.is_null()) {
      const bool stale = is(ses["status"], "stale");
      // (a session that has sent no heartbeat for a day is as good as ended: its job used to be "running" for good, and to
      // keep a tripped guard tripped)
      const bool expired = stale && now() - ses["last_heartbeat"].d() > STALE_EXPIRE_S;
      if (!is(ses["status"], "ended") && (auto_ || !stale) && !expired) return V();
      last = std::max(last, ses["ended_at"].d());
    }
  } else {
    // A cloud job is started once its lease is granted: while it only has a queued one, its session is doing what it should
    // (waiting), and its silence means nothing. With a granted one the silence counts from the grant.
    bool held = false, granted = false;
    db.each("SELECT status, granted_at FROM leases WHERE job_id=? AND status IN ('granted','queued')", {j["id"]}, [&](V& l) {
      held = true;
      if (is(l["status"], "granted")) { granted = true; last = std::max(last, l["granted_at"].d()); }
      return true;
    });
    if (held && !granted) return V();
  }
  if (auto_) {
    if (!mac_awake || (!mac && !_drained_since(j))) return V();
    last = std::max({last, started_at.d(), mac ? last_wake_at.d() : 0.0});
  }
  return V(now() - last);
}

// A cloud job that should be running and has sent nothing for 10 minutes has lost its runtime (Colab disconnected, a Kaggle
// session that ran out or crashed): nothing would ever confirm a Pause, a Resume or a Cancel for it, and it would hold its
// lease for good. It is marked needs_relaunch (exited, released), flagged, and its leases are released; Resume then
// relaunches it. A Pause that was waiting for it completes, a Cancel finishes. The same for a Mac job without a pid whose
// session has ended. If such a job reports after all, the marks are taken back (_heard).
V Core::check_silent() {
  const V all = active_jobs();
  for (auto& j : all) {
    if (!_expected(j)) continue;
    const V quiet = _silent_for(j);
    // (a notebook that was just pushed has to be queued, started and set up by Kaggle first)
    const bool pushed = is(j["backend"], "kaggle") && is(j["state"], "resuming") && (j["exited"] || j["released"]);
    if (quiet.is_null() || quiet.d() < (double)(pushed ? KAGGLE_FIRST_REPORT_S : SILENT_S)) continue;
    const bool cloud = !is(j["backend"], "mac");
    const V id = j["id"];
    const str label = pstr(j["label"]), what = cloud ? "runtime" : "process";
    const str said = pct("has sent nothing for %d min", {dd(V(quiet.d() / 60))});
    V f = V::obj({{"exited", 1}, {"presumed_gone", 1}, {"relaunch_wait", 0}, {"relaunch_lease", V()}});
    if (cloud) f.set("released", 1);
    sdel(pending_kaggle, id);
    _relaunch_why.pop(ks(id));
    if (j["cancel_requested"]) {
      f.update(V::obj({{"state", "finished"}, {"end_reason", "cancelled"}, {"resume_owed", 0}}));
      _job_update(j, f, pct("'%s' cancelled (it %s, so its %s is taken to be gone)", {label, said, what}));
      release_job_leases(id, "job cancelled");
    } else if (is(j["state"], "paused")) {
      // paused with its runtime kept warm, and the runtime has died meanwhile: whoever holds it paused still does; the next
      // Resume relaunches it, and its lease is free for others
      _job_update(j, f, pct("'%s' is paused and %s: its runtime is taken to be gone. Resume relaunches it", {label, said}), "warn");
      release_job_leases(id, "job stopped");
    } else if (is(j["desired"], "paused")) {
      f.update(V::obj({{"state", "paused"}, {"paused_at", now()}}));
      _job_update(j, f, pct("'%s' marked paused (%s); it %s, so its %s is taken to be gone",
                            {label, pstr(reason_words(j["reason"])), said, what}));
      release_job_leases(id, "job stopped");
    } else {
      const str msg = pct("'%s' %s: its %s seems to be gone. Resume relaunches it", {label, said, what});
      f.set("state", "needs_relaunch");
      _job_update(j, f, msg, "warn");
      flag("silent", pstr(id) + "|silent", msg, j["session_id"], id, j["tab_id"], 0);
      release_job_leases(id, "job stopped");
    }
  }
  return V();
}

// "Stop after next save" (the stop_after_epoch column and command kind keep their old name for older clients). mlp.py pauses
// itself right after its next checkpoint lands and exits (state paused, reason user, exited: RAM freed, Resume relaunches
// it); any other Mac job is stopped by the coordinator as soon as it reports a newer last_checkpoint_at (progress).
V Core::stop_after_epoch(const V& jid) {
  V j = job(jid);
  _refuse_archived(j);
  j = _job_update(j, V::obj({{"stop_after_epoch", 1}}), pct("'%s' will stop after its next save", {pstr(j["label"])}), "info", "user");
  outbox(j["session_id"], "command", V::obj({{"kind", "stop_after_epoch"}, {"job_id", jid}, {"at", now()}}));
  return control(j);
}

V Core::stop_after_save(const V& jid) { return stop_after_epoch(jid); }

V Core::cancel(const V& jid) {
  V j = job(jid);
  if (is(j["state"], "finished")) return control(j);
  _refuse_archived(j);
  sdel(pending_kaggle, jid);
  const V quiet = _silent_for(j, V(false));
  if (j["exited"] || j["released"] || is(j["state"], "needs_relaunch") || _proc_stopped(j) || reporterless(j) ||
      (!quiet.is_null() && quiet.d() >= SILENT_S)) {
    // no process (or nothing that ever reported, or nothing that has said a word for 10 minutes) that could confirm: finished
    // at once, as pause/resume do for such jobs; its session is told through the command below (and a cloud job that is
    // there after all gets 410 from the relay)
    if (!_lingering(j))       // (a process that stays after it exited keeps it until it has gone: check_jobs)
      release_job_leases(jid, "job cancelled");       // same as a job that reports 'finished'
    j = _job_update(j, V::obj({{"state", "finished"}, {"end_reason", "cancelled"}, {"cancel_requested", 1},
                               {"relaunch_wait", 0}, {"relaunch_lease", V()}, {"resume_owed", 0}}),
                    pct("'%s' cancelled", {pstr(j["label"])}), "info", "user");
    _relaunch_why.pop(jid.s());
  } else {
    if (shas(_frozen, jid)) {         // (a frozen process can neither save nor exit: it is continued and told to end)
      request_stop(jid);
      j = job(jid);
    }
    j = _job_update(j, V::obj({{"cancel_requested", 1}, {"desired", is(j["state"], "running") ? V("running") : j["desired"]},
                               {"resume_owed", 0}}),
                    pct("Cancelling '%s' (it will save and stop)", {pstr(j["label"])}), "info", "user");
  }
  outbox(j["session_id"], "command", V::obj({{"kind", "cancel"}, {"job_id", jid}, {"at", now()}}));
  return control(j);
}

V Core::pause_all() {
  int n = 0;
  // (archived orphans are left exactly as they are: lifecycle.py)
  const V all = db.q("SELECT id FROM jobs WHERE state IN ('running','resuming','pausing','paused','needs_relaunch') "
                     "AND archived_at IS NULL");
  for (auto& j : all) { request_pause(j["id"], "user"); n++; }
  return V::obj({{"ok", true}, {"jobs", n}});
}

V Core::resume_all() {
  int n = 0;
  const V all = db.q("SELECT id FROM jobs WHERE state IN ('paused','pausing','needs_relaunch') AND archived_at IS NULL");
  for (auto& j : all) { request_resume(j["id"]); n++; }
  return V::obj({{"ok", true}, {"jobs", n}});
}

// Detect Mac job processes that died without saying so.
V Core::check_jobs() {
  if (_wrapper_exits) {
    V keep = V::obj();
    for (auto& p : _wrapper_exits.kv()) if (now() - p.second[1].d() < 30) keep.set(p.first, p.second);
    _wrapper_exits = keep;
  }
  // The leader of a group this coordinator started is reaped here, once no member of the group is left (see _group_state):
  // not before, or its pid could be reused while the group lives.
  const V tracked = groups.copy();
  V state = V::obj();
  for (auto& p : tracked.kv()) state.set(p.first, _group_state(V(p.first)));
  _linger_tick();
  const V macs = active_jobs(V(false));
  // 90 s fallback: a job still stuck in 'pausing' without confirming is frozen, so it stops burning CPU
  auto stuck = [&](const V& j) {
    return is(j["state"], "pausing") && is(j["desired"], "paused") && !shas(_frozen, j["id"]) && !j["exit_after_save"] &&
           now() - j["updated_at"].d() >= PAUSING_FREEZE_S;
  };
  auto frozen = [&](const V& j) {
    _job_update(j, V::obj({{"state", "paused"}, {"paused_at", now()}}),
                pct("'%s' did not confirm pause within %d s; frozen in place (checkpoint pending)",
                    {pstr(j["label"]), std::to_string(PAUSING_FREEZE_S)}), "warn");
  };
  for (auto& j : macs) {
    if (j["exited"] || is(j["state"], "needs_relaunch")) continue;
    if (is(j["state"], "resuming") && now() - j["updated_at"].d() < 60 && !j["resume_owed"]) continue;
    const V id = j["id"];
    if (in(state[id.s()], {"alive", "unknown"})) {
      if (stuck(j)) {
        const V a = _authority(j);
        if (!a[0].is_null() && _freeze_job(j, a[0], a[1], a[2])) frozen(j);
      }
      continue;             // a member of its group still runs (and holds its memory)
    }
    const V alive = _alive(j);
    if (stuck(j) && alive.is_bool() && alive) {
      const V a = _authority(j);
      if (!a[0].is_null() && _freeze_job(j, a[0], a[1], a[2], is(a[0], "pid") ? u::job_descendants(a[1]) : V::arr())) {
        frozen(j);
        continue;
      }
    }
    if (alive.is_bool() && !alive) {      // verifiably gone; a process that cannot be inspected is left alone
      if (_stops[id.s()]["force_now"] && is(j["reason"], "user") && is(j["desired"], "paused")) {
        _stops.pop(id.s());               // the user's Stop, seen here before _stops_tick saw it
        _land_user_stop(j);
        continue;
      }
      _frozen.pop(id.s());
      const V ck = j["last_checkpoint_at"];
      const str age = ck ? pct("%d min ago", {dd(V((now() - ck.d()) / 60))}) : "never";
      const bool owed = j["resume_owed"] && is(j["desired"], "running");
      const V stopped = _job_update(j, V::obj({{"state", "needs_relaunch"}, {"exited", 1}}),
                                    pct("'%s' stopped unexpectedly (process gone); last checkpoint %s. %s", {pstr(j["label"]), age,
                                        owed ? "It is relaunched: Resume was pressed while it was being force-stopped."
                                             : "Resume relaunches it."}), "warn");
      if (j["managed_command"] && j["pid"] && !owed && is(j["state"], "running"))
        _wrapper_exits.set(id.s(), V::arr({j["pid"], stopped["updated_at"]}));
      release_job_leases(id, "job stopped");
      if (owed) request_resume(id, "Resume was pressed while it was being force-stopped");
    }
  }
  _frozen_tick();
  check_silent();
  return V();
}

// ------------------------------------------------------------------ sleep / wake
V Core::on_sleep() {
  heat_release_all("the Mac is going to sleep");      // nothing sleeps stopped, and jobs save at full speed
  V waiting = V::arr();
  if (!mac_awake) return waiting;
  mac_awake = false;
  set_drains_ok(0);
  _asleep_mono = u::mono();
  const V macs = active_jobs(V(false));
  for (auto& j : macs)
    if (in(j["state"], {"running", "resuming"})) { request_pause(j["id"], "sleep"); waiting.push(j["id"]); }
  if (settings()["pause_cloud_on_sleep"]) {
    const V clouds = active_jobs(V(true));
    for (auto& j : clouds) if (in(j["state"], {"running", "resuming"})) request_pause(j["id"], "sleep");
  }
  const V clouds = active_jobs(V(true));
  for (auto& j : clouds) if (j["needs_mac"] || settings()["pause_cloud_on_sleep"]) sadd(relay_dirty, j["id"]);
  // (the line that may be published counts publishable jobs only; the total goes into a private line)
  const int all = (int)waiting.size(), shown = (int)_publishable(waiting).size();
  event(fmt("Mac is going to sleep: paused %d Mac job(s)", shown));
  if (shown != all)
    event(fmt("Mac is going to sleep: paused %d Mac job(s) in all, %d of them private", all, all - shown), "info", "claude", V(), V(), true);
  return waiting;
}

// Those of the jobs that the public snapshot would show (not private themselves or through their session or tab).
V Core::_publishable(const V& job_ids) {
  V out = V::arr();
  if (!job_ids) return out;
  std::unordered_set<str> pub;
  db.each(PUB_J, {}, [&](V& r) { pub.insert(r["id"].s()); return true; });
  for (auto& i : job_ids) if (pub.count(i.s())) out.push(i);
  return out;
}

V Core::finish_sleep(const V& waiting) {
  for (auto& jid : waiting) {
    const V j = job(jid, V(false));
    if (j && is(j["state"], "pausing"))
      _job_update(j, V::obj({{"state", "paused"}, {"paused_at", now()}}),
                  pct("'%s' marked paused for sleep (it had not confirmed its checkpoint yet)", {pstr(j["label"])}));
  }
  return V();
}

// Self-heal for a missed wake notification. Called from the 2 s loop: the monotonic clock stands still while the Mac sleeps,
// so 60 s of it with mac_awake still false means the Mac has been up and running that long. Run the wake path.
V Core::check_awake() {
  if (!mac_awake && u::mono() - _asleep_mono.d() > 60) on_wake("no wake notification, but the Mac has been awake for a minute");
  return V();
}

V Core::on_wake(const V& why) {
  last_wake_at = now();
  db.kv_set("last_wake_at", last_wake_at);
  const bool was_asleep = !mac_awake;
  mac_awake = true;
  set_drains_ok(0);             // what the cloud jobs sent meanwhile has yet to be fetched
  fans = V();                   // a reading from before the sleep says nothing now; the fan limit's clocks start again
  const double t = now();
  _heat.update(V::obj({{"above", V()}, {"below", V()}, {"atlimit", V()}, {"nodata", V()}, {"suspended", false},
                       {"stepped", t}, {"paused_at", t}, {"resumed", t}}));
  // a job the guard is waiting for (or force-stopping) had no time to react while the Mac slept: its waits, which are
  // wall-clock times, start again
  for (auto& p : _stops.kv()) {
    V r = p.second;
    r.set("asked_at", now());
    if (!r["at"].is_null()) r.set("at", now());
  }
  V woken = V::arr();
  const V slept = db.q("SELECT id FROM jobs WHERE state IN ('paused','pausing') AND reason='sleep' AND archived_at IS NULL");
  for (auto& j : slept) { request_resume(j["id"], "Mac woke up"); woken.push(j["id"]); }
  const int n = (int)woken.size();
  const V clouds = active_jobs(V(true));
  for (auto& j : clouds) sadd(relay_dirty, j["id"]);
  if (was_asleep || n) {
    const int shown = (int)_publishable(woken).size();
    const str w = pstr(why);
    event(pct("Mac woke up (%s): resumed %d sleep-paused job(s); user-paused jobs stay paused", {w, std::to_string(shown)}));
    if (shown != n)
      event(pct("Mac woke up (%s): resumed %d sleep-paused job(s) in all, %d of them private",
                {w, std::to_string(n), std::to_string(n - shown)}), "info", "claude", V(), V(), true);
  }
  changed();
  return V(n);
}

// ------------------------------------------------------------------ relay items
// Apply drained relay items of one of a job's two lists, oldest first: "p" (state, progress and event items) or "m" (metrics
// items, the bulk). Each item is applied exactly once: with what it changes, the item's relay sequence number is stored on
// the job (jobs.relay_seq), in the same transaction, and an item that is not newer than that is skipped. So the relay can
// keep items until they are acknowledged and hand them out again if the acknowledgement was lost. Items without `seq` (an
// older relay, which deletes what it returns) are always applied. -> True when every item was applied or deliberately
// skipped (the caller may acknowledge them); False when the database failed: nothing more is applied and nothing may be
// acknowledged, the items come again with the next drain.
V Core::apply_relay_items(const V& jid, const V& items, const V& which) {
  const str w = which.s(), wt = w + "t";
  for (auto& it : items) {
    if (!it.is_obj()) continue;
    const V seq = it["seq"].is_num() ? it["seq"] : V();
    V failed;
    for (bool aside : {false, true}) {
      try {
        Tx tx(db);
        const V j = job(jid, V(false));
        if (j.is_null()) break;
        V mark = j["relay_seq"].is_obj() ? j["relay_seq"].copy() : V::obj();
        const V at = u::fnum(it["received_at"]), last = mark[w], last_at = mark[wt];
        if (!seq.is_null() && !last.is_null() && !lt(last, seq) &&
            !(!at.is_null() && !last_at.is_null() && lt(V(last_at.d() + RELAY_SEQ_RESET_S), at)))
          break;                // applied before: its acknowledgement did not reach the relay
        if (!aside) apply_relay_item(jid, it);
        else _quarantine(j, it.get("kind", "progress"), it, failed);      // rolled back: kept in the quarantine table instead
        if (!seq.is_null()) {
          mark.set(w, seq);
          if (!at.is_null()) mark.set(wt, lt(at, last_at.or_(0)) ? last_at.or_(0) : at);
          db.update("jobs", "id", jid, V::obj({{"relay_seq", mark}}));
        }
        tx.commit();
        break;
      } catch (const ApiError&) {
        break;                  // refused on purpose (e.g. a state the job cannot take): skipped
      } catch (const BadInput& e) {
        failed = err_of(e);
      } catch (const std::exception& e) {
        if (operational(e)) {
          u::log("ERROR", "relay items for " + jid.s() + ": database error, will be fetched again: " + e.what());
          return V(false);
        }
        failed = err_of(e);
      }
      // a bad item: it is set aside by itself, the others are applied, all may be acknowledged
      if (aside) {
        u::log("ERROR", "relay item for " + jid.s() + " could not even be set aside: " + failed[0].s() + ": " + failed[1].s());
        return V(false);
      }
    }
  }
  return V(true);
}

// A relay item, or one metric row of one, that could not be applied: stored as it came (table quarantine, kept
// QUARANTINE_KEEP_DAYS), counted, logged by kind and error type only (never its content), and said once an hour per job. The
// caller acknowledges it like an applied one. err: [class name, message], see err_of.
V Core::_quarantine(const V& j, const V& kind, const V& item, const V& err) {
  const str k = usub(pstr(kind), 0, 40), id = pstr(j["id"]);
  db.insert("quarantine", V::obj({{"job_id", j["id"]}, {"kind", k}, {"item", dumps_db(item).substr(0, 20000)},
                                  {"error", usub(err[0].s() + ": " + err[1].s(), 0, 300)}, {"created_at", now()}}));
  u::log("WARNING", "relay " + k + " for " + id + " set aside (" + err[0].s() + ")");
  flag("quarantine", id + "|quarantine",
       pct("a report from '%s' could not be stored and was set aside (the rest was applied)", {pstr(j["label"])}),
       j["session_id"], j["id"], j["tab_id"], 3600, true);
  return V();
}

// One buffered progress item from a cloud job (via the Vercel relay).
V Core::apply_relay_item(const V& jid, const V& item) {
  const V kind = item.get("kind", "progress");
  const V j = job(jid, V(false));
  if (j.is_null()) return V();
  if (is(kind, "event")) {
    event(item.get("msg", ""), item.get("level", "info"), "claude", j["session_id"], j["tab_id"],
          V(j["private"] || item["private"]), jid);
  } else if (is(kind, "metrics")) {
    const V& list = item["metrics"];
    if (list && (list.is_num() || list.is_bool()))
      throw BadInput{str(list.is_int() ? "'int'" : list.is_dbl() ? "'float'" : "'bool'") + " object is not iterable"};
    for (auto& m_ : list) {           // (the characters of a string and the keys of a dict are no metrics: skipped)
      if (!m_.is_obj() || m_["name"].is_null()) continue;
      V m = m_.copy();
      m.set("session_id", j["session_id"]); m.set("tab_id", j["tab_id"]); m.set("job_id", jid);
      if (!m.has("run")) m.set("run", j["label"]);
      if (item["private"]) m.set("private", true);        // the item is private: so is every metric in it
      try {
        Savepoint sp(db);             // row by row: one that cannot be stored does not undo the others
        insert_metric(m);
        sp.commit();
      } catch (const ApiError& e) {
        _quarantine(j, "metric", m, V::arr({"ApiError", e.msg}));
      } catch (const BadInput& e) {
        _quarantine(j, "metric", m, err_of(e));
      } catch (const std::exception& e) {
        if (operational(e)) throw;    // the database, not the row: nothing is acknowledged
        _quarantine(j, "metric", m, err_of(e));
      }
    }
  } else if (is(item["state"], "running") && is(j["desired"], "paused")) {
    V rest = item.copy();
    rest.pop("state");                // stale report: the job will see desired=paused on its next poll
    progress(jid, rest, V(true));
  } else {
    progress(jid, item, V(true));
  }
  return V();
}
