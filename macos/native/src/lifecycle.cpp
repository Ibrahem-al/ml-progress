// Orphan cleanup: a reversible archive for jobs that nobody runs or owns any more (port of lifecycle.py; the full rules are
// in its docstring). An archived job is out of everything that acts on jobs; nothing else on its row changes, and nothing is
// signalled, released, relaunched or deleted. A job is an orphan only on real evidence, all of it (orphan_verdict): the sweep
// may run at all, nothing is in flight for the job, no process or cloud runtime of it is left, nobody has touched it for long,
// and it was not restored recently.
#include "core.h"
#include <algorithm>
#include <cstdlib>
#include <sqlite3.h>

static bool eq(const V& v, const char* s) { return v.is_str() && v.s() == s; }
static bool any_of(const V& v, std::initializer_list<const char*> l) { for (auto s : l) if (eq(v, s)) return true; return false; }
static str q(const V& label) { return "'" + pstr(label) + "'"; }
static str capital(str s) { if (!s.empty() && s[0] >= 'a' && s[0] <= 'z') s[0] -= 32; return s; }

namespace lifecycle {
V _ago(const V& s_) {
  double s = std::max(0.0, s_.d());
  if (s >= 2 * 86400) return fmt("%lld days", (long long)(s / 86400));
  if (s >= 3600) return fmt("%lld h", (long long)(s / 3600));
  return fmt("%lld min", (long long)(s / 60));
}

// Why the sweep may not run now, or None.
V sweep_blocked(Core& core, const V& t) {
  if (!core.mac_awake) return "the Mac is asleep";
  double since = std::max(core.last_wake_at.d(), core.started_at.d());
  double settle = std::max(ARCHIVE_SETTLE_S, core.settings()["wake_grace_s"].d());
  if (t.d() - since < settle)
    return fmt("the Mac woke up or the coordinator started less than %lld min ago", (long long)std::floor((settle + 59) / 60));
  if (eq(core.guard["status"], "tripped")) return "the swap/RAM guard is active";
  if (eq(core.heat["status"], "over")) return "the fans are over your limit";
  return V();
}

// -> [gone, words, last sign of the owner or None].
V _owner(const V& j, const V& ses, const V& t) {
  if (!j["session_id"]) return V::arr({V(true), "it has no session", V()});
  if (ses.is_null()) return V::arr({V(true), "its session no longer exists", V()});
  if (eq(ses["status"], "ended")) {
    V at = ses["ended_at"].or_(ses["last_heartbeat"]);
    return V::arr({V(true), at ? "its session ended " + _ago(t.d() - at.d()).s() + " ago" : str("its session ended"), at});
  }
  V hb = ses["last_heartbeat"].or_(0);
  if (eq(ses["status"], "stale"))
    return V::arr({V(t.d() - hb.d() >= STALE_EXPIRE_S), "its session has sent no heartbeat for " + _ago(t.d() - hb.d()).s(), hb});
  return V::arr({V(false), "its session is still connected", V()});
}

V _last_activity(const V& j) {
  double last = 0;
  for (auto k : {"created_at", "updated_at", "last_progress_at", "running_since", "paused_at", "last_checkpoint_at", "restored_at",
                 "linger_since", "waiting_since", "ended_at"})
    last = std::max(last, j[k].d());
  return V(last);
}

V checkpoint_context(const V& j) {
  if (!eq(j["backend"], "mac")) return V(true);
  for (auto k : {"checkpoint_dir", "last_checkpoint_at", "step", "total_steps", "epoch", "fresh_pending", "older_pending"})
    if (j[k]) return V(true);
  return V(false);
}

V idle_limit(const V& j, const V& ses, const V& gone) {
  if (!checkpoint_context(j)) {
    bool connected = ses && eq(ses["status"], "active");
    if (!j["reported"] && !j["pid"] && !j["launch_pgid"]) return V(connected ? COMMAND_IDLE_S : REGISTRATION_IDLE_S);
    if (j["exited"] || j["pid"]) return V(connected ? CONNECTED_COMMAND_IDLE_S : COMMAND_IDLE_S);
  }
  return V(gone ? ARCHIVE_IDLE_S : ARCHIVE_IDLE_LIVE_OWNER_S);
}

// -> [true, archive_reason] or [false, kept key]. ses: the job's session row (or None); leased: job ids that hold a granted or
// queued lease. Cheap checks first; processes are looked at last.
V orphan_verdict(Core& core, const V& j, const V& ses, const V& leased, const V& t_) {
  auto keep = [](const char* why) { return V::arr({V(false), why}); };
  const double t = t_.d();
  str jid = pstr(j["id"]);
  if (eq(j["state"], "finished") || j["archived_at"]) return keep("finished");
  // --- in flight
  // (relaunch_lease alone proves nothing: it stays on record after the relaunch it was for, pointing at a lease that was
  // released when the job stopped. A lease that is still granted or queued is caught by `leased` below.)
  if (eq(j["state"], "resuming") || j["relaunch_wait"] || core._relaunch_why.has(jid)) return keep("relaunch_in_progress");
  if (j["resume_owed"]) return keep("resume_owed");
  if (core.pending_kaggle.has(jid) || (eq(j["backend"], "kaggle") && j["dispatched_gen"].i() < j["launch_gen"].i()))
    return keep("kaggle_push_pending");
  if (core._frozen.has(jid) || core._throttled.has(jid) || core._stops.has(jid) || j["id"] == core._target) return keep("coordinator_holds_it");
  if (leased.has(jid)) return keep("holds_lease");
  if ((j["fresh_pending"] || j["older_pending"]) && !(j["exited"] || j["released"])) return keep("held_runtime_present");
  // --- idle (cheap, before any process is looked at)
  if (j["restored_at"] && t - j["restored_at"].d() < RESTORE_GRACE_S) return keep("restored_recently");
  V own = _owner(j, ses, t_);
  double idle = t - std::max(_last_activity(j).d(), own[2].d());
  if (idle < idle_limit(j, ses, own[0]).d()) return keep("recent_activity");
  // --- evidence that nothing of it runs
  str proc_words;
  if (eq(j["backend"], "mac")) {
    if (j["linger_since"] && j["pid"] && !eq(core._liveness(j), "dead")) return keep("lingering");
    // _group_state also reaps children and clears the database. A preview must be read-only.
    V tracked = core.groups.get(jid)["pgid"], launched = j["launch_pgid"];
    if (tracked == launched) launched = V();
    for (auto* pg : {&tracked, &launched}) {
      if (!*pg) continue;
      V left = u::group_members(V((long long)pg->i()));
      // (a group number can be given out again: members that cannot be told apart from the job's own keep it)
      if (left.is_null() || left) return keep("process_group_running");
    }
    if (j["pid"]) {
      V st = u::proc_state(j["pid"], j["pid_started"]);
      if (eq(st, "unknown")) return keep("process_unverifiable");
      if (eq(st, "alive")) return keep(!j["pid_started"].is_null() ? "process_alive" : "process_unverifiable");
      proc_words = fmt("its process (pid %lld) is gone", (long long)j["pid"].i());
    } else proc_words = str("it has no process on record") + (j["reported"] ? "" : " and never reported");
  } else {
    if (!(j["presumed_gone"] || (j["released"] && j["exited"]))) return keep("cloud_runtime_not_known_gone");
    // still listened to at the relay (app.cloud_jobs_live): only with fresh proof that nothing is on its way
    bool listened = !j["released"] || eq(j["desired"], "running") || (j["presumed_gone"] && j["updated_at"].d() > t - 86400);
    if (listened && !core._drained_since(j)) return keep("awaiting_relay_drains");
    proc_words = "its " + capital(pstr(j["backend"])) + (j["presumed_gone"] ? " runtime went silent and is taken to be gone" : " runtime was released");
  }
  return V::arr({V(true), usub("orphaned after " + _ago(idle).s() + " without activity. " + capital(own[1].s()) + ". " + capital(proc_words) + ".", 0, 300)});
}

// -> [[[job row, reason], ..], {kept key: count}]. The rows hold only what the sweep needs afterwards.
V candidates(Core& core, const V& t, const V& limit) {
  V leased = V::obj();
  for (auto& r : core.db.q("SELECT job_id FROM leases WHERE status IN ('granted','queued') AND COALESCE(job_id,'') != ''")) sadd(leased, r["job_id"]);
  V out = V::arr(), kept = V::obj(), ses;
  core.db.each("SELECT * FROM jobs WHERE state != 'finished' AND archived_at IS NULL ORDER BY created_at", {}, [&](V& j) {
    if (!j["session_id"]) ses = V();
    else if (ses.is_null() || ses["id"] != j["session_id"]) ses = core.session(j["session_id"], V(false));
    V v;
    auto failed = [&](const str& e) {       // a job that cannot be judged stays
      u::log("ERROR", "orphan check of " + pstr(j["id"]) + ": " + e);
      v = V::arr({V(false), "process_unverifiable"});
    };
    try { v = orphan_verdict(core, j, ses, leased, t); }
    catch (ApiError& e) { failed(e.msg); } catch (BadInput& e) { failed(e.msg); } catch (std::exception& e) { failed(e.what()); }
    if (v[0] && (int64_t)out.size() < limit.i()) {
      V row = V::obj();
      for (auto k : {"id", "session_id", "label", "backend", "state", "updated_at", "last_progress_at"}) row.set(k, j[k]);
      out.push(V::arr({row, v[1]}));
    } else if (!v[0]) kept.set(v[1].s(), V((long long)kept[v[1].s()].i() + 1));
    return true;
  });
  return V::arr({out, kept});
}

// A relaunch (or guard stop) command still waiting in the outbox for this job is never delivered: a session that heartbeats
// later, or after a restore, must not start the job because of it.
V _void_commands(Core& core, const V& j, const V& t) {
  if (!j["session_id"]) return V();
  for (auto& r : core.db.q("SELECT id, payload FROM outbox WHERE session_id=? AND kind='command' AND delivered_at IS NULL", {j["session_id"]})) {
    const V& p = r["payload"];
    if (p.is_obj() && p["job_id"] == j["id"] && any_of(p["kind"], {"relaunch", "stop_job"}))
      core.db.x("UPDATE outbox SET delivered_at=? WHERE id=? AND delivered_at IS NULL", {t, r["id"]});
  }
  return V();
}

V archive_orphans(Core& core, const V& dry_run) {
  V t = u::now();
  V ids = V::arr(), jobs = V::arr();
  V out = V::obj({{"ok", V(true)}, {"dry_run", V((bool)dry_run)}, {"count", 0}, {"job_ids", ids}, {"jobs", jobs}, {"kept", V::obj()}, {"blocked", V()}});
  V why = sweep_blocked(core, t);
  if (why) {
    out.set("blocked", why);
    return out;
  }
  V got = candidates(core, t);
  V found = got[0], kept = got[1];
  out.set("kept", kept);
  auto add = [&](const V& f) {
    const V& j = f[0];
    ids.push(j["id"]);
    jobs.push(V::obj({{"job_id", j["id"]}, {"label", j["label"]}, {"state", j["state"]}, {"backend", j["backend"]}, {"reason", f[1]}}));
  };
  if (dry_run) {
    for (auto& f : found) add(f);
  } else if (found) {
    Tx tx(core.db);
    for (auto& f : found) {
      const V& j = f[0];
      // compare-and-set: anything that happened to the job since it was judged keeps it on the board
      core.db.x("UPDATE jobs SET archived_at=?, archive_reason=? WHERE id=? AND archived_at IS NULL AND state=? "
                "AND COALESCE(updated_at,0)=? AND COALESCE(last_progress_at,0)=? AND COALESCE(relaunch_wait,0)=0 "
                "AND COALESCE(resume_owed,0)=0 AND NOT EXISTS (SELECT 1 FROM leases WHERE job_id=jobs.id AND "
                "status IN ('granted','queued'))",
                {t, f[1], j["id"], j["state"], j["updated_at"].or_(0), j["last_progress_at"].or_(0)});
      if (!sqlite3_changes(core.db.h)) {
        kept.set("recent_activity", V((long long)kept["recent_activity"].i() + 1));
        continue;
      }
      core.resolve_flags(j["id"]);      // (resolved, not deleted: the flag history stays)
      _void_commands(core, j, t);
      add(f);
    }
    tx.commit();
    for (auto& jid : ids) {
      core._relaunch_why.pop(pstr(jid));
      sdel(core.pending_kaggle, jid);
      core._doc_step.pop(pstr(jid));
    }
  }
  size_t n = ids.size();
  out.set("count", V((long long)n));
  if (n && !dry_run) {
    // one line per sweep, not one per job (a first sweep can archive hundreds, and would push every other line out of the
    // dashboard's event list); each job's own evidence is in its archive_reason
    size_t shown = core._publishable(ids).size();
    auto words = [](size_t count) {
      return fmt("Archived %zu abandoned %s. All can be restored from History.", count, count == 1 ? "job" : "jobs");
    };
    if (shown) core.event(words(shown), "info", "claude");
    if (shown != n) core.event(words(n) + fmt(" (%zu private)", n - shown), "info", "claude", V(), V(), V(true));
    u::log("INFO", fmt("archived %zu orphaned job(s)", n));
    core.changed();
  }
  return out;
}

// A verified mlp run process died before it could take up its lease. This can happen even in a session kept alive by a second
// launcher. A grant is protected unless a launcher explicitly agreed to confirm before spawning, and the confirmation never
// arrived. Any sign of a worker protects the lease.
V retire_dead_waiter(Core& core, const V& lease) {
  V pid = lease["waiter_pid"], started = lease["waiter_started"];
  bool queued = eq(lease["status"], "queued");
  if (!queued && !(eq(lease["status"], "granted") && lease["claim_required"] && lease["claimed_at"].is_null())) return V(false);
  if (!pid || started.is_null() || !eq(lease["backend"], "mac")) return V(false);
  if (!eq(u::proc_state(pid, started), "dead")) return V(false);
  V j = core.job(lease["job_id"], V(false));
  if (!j || !j["managed_command"]) return V(false);
  bool paused = eq(j["desired"], "paused") && eq(j["state"], "paused");
  if (!paused && (!eq(j["state"], "running") || !eq(j["desired"], "running"))) return V(false);
  for (auto k : {"reported", "pid", "launch_pgid", "archived_at", "relaunch_wait", "relaunch_lease", "relaunches", "resume_owed", "exited",
                 "cancel_requested"})
    if (j[k]) return V(false);
  str jid = pstr(j["id"]);
  if (core.groups.has(jid) || core._stops.has(jid) || j["id"] == core._target) return V(false);
  str reason = queued ? "The launcher exited while waiting for resources." : "The launcher exited before confirming its grant.";
  V t = u::now();
  Tx tx(core.db);
  core.db.x("UPDATE leases SET status='released',released_at=?,reason=? WHERE id=? AND "
            "(status='queued' OR (status='granted' AND claim_required=1 AND claimed_at IS NULL)) "
            "AND NOT EXISTS (SELECT 1 FROM leases x WHERE x.job_id=? AND x.id!=? "
            "AND x.status IN ('granted','queued'))",
            {t, reason, lease["id"], j["id"], lease["id"]});
  if (!sqlite3_changes(core.db.h)) {
    tx.commit();
    return V(false);
  }
  const str lid = pstr(lease["id"]);
  if (V was = core._lease_local.pop(lid)) core.db.if_undone([&core, lid, was] { core._lease_local.set(lid, was); });
  core.outbox(lease["session_id"], "lease_change", V::obj({{"lease_id", lease["id"]}, {"status", "released"}, {"reason", reason}, {"at", t}}));
  if (paused)
    core._job_update(j, V::obj({{"exited", 1}}), q(j["label"]) + " remains paused. " + reason, "info", "claude", V((bool)lease["private"]));
  else
    core._job_update(j, V::obj({{"state", "finished"}, {"end_reason", "cancelled"}, {"exited", 1}}), "Cancelled " + q(j["label"]) + ". " + reason,
                     "info", "claude", V((bool)lease["private"]));
  tx.commit();
  return V(true);
}

// From Core.reap: the automatic sweep, at most every ARCHIVE_EVERY_S (MLP_NO_AUTO_ARCHIVE=1, or core.auto_archive = false,
// switches it off; explicit calls of archive_orphans still work).
V archive_tick(Core& core) {
  const char* off = getenv("MLP_NO_AUTO_ARCHIVE");
  if (!core.auto_archive || (off && str(off) == "1")) return V();
  V t = u::now();
  if (t.d() - core._archive_at.d() < ARCHIVE_EVERY_S || sweep_blocked(core, t)) return V();
  core._archive_at = t;
  str err;
  try { return archive_orphans(core); }
  catch (ApiError& e) { err = e.msg; } catch (BadInput& e) { err = e.msg; } catch (std::exception& e) { err = e.what(); }
  u::log("ERROR", "orphan archive: " + err);
  return V();
}

V _public_job(const V& j) {
  V o = V::obj();
  for (auto k : {"id", "label", "backend", "state", "desired", "reason", "session_id", "tab_id", "archived_at", "archive_reason", "restored_at",
                 "explanation", "step", "total_steps"})
    o.set(k, j[k]);
  return o;
}

// Put an archived job back on the board exactly as it was. Nothing is started, resumed, signalled or sent: a job that was
// paused stays paused, and one paused for a reason the coordinator would end by itself (sleep, the guard, the fan limit,
// quota) comes back as the user's hold, so that only an explicit Resume starts it. A job in needs_relaunch stays there until
// Resume. restored_at starts a grace period of RESTORE_GRACE_S during which the sweep leaves it alone.
V restore_archived(Core& core, const V& jid, const V& actor) {
  V j = core.job(jid);
  if (!j["archived_at"])
    return V::obj({{"ok", V(true)}, {"job_id", jid}, {"restored", V(false)}, {"archived", V(false)}, {"job", _public_job(j)}});
  V t = u::now();
  V f = V::obj({{"archived_at", V()}, {"archive_reason", V()}, {"restored_at", t}, {"relaunch_wait", 0}, {"relaunch_lease", V()}, {"resume_owed", 0}});
  V held;
  if (any_of(j["state"], {"running", "pausing"})) {
    // An archived registration has no running process to resume in place.
    bool paused = eq(j["desired"], "paused") || eq(j["state"], "pausing");
    f.update(V::obj({{"state", paused ? "paused" : "needs_relaunch"}, {"exited", 1}, {"running_since", V()},
                     {"desired", paused ? "paused" : "running"}, {"relaunch_confirm", 0}}));
    if (paused) f.update(V::obj({{"reason", "user"}, {"paused_at", j["paused_at"].or_(t)}}));
    if (!j["pid"] && !j["released"]) f.set("presumed_gone", 1);
  }
  // Pauses the coordinator ends by itself (wake, end of a guard trip, quiet fans)
  if (!eq(j["state"], "finished") && any_of(j["reason"], {"sleep", "guard", "heat", "quota"})) {
    held = j["reason"];
    f.set("reason", "user");
    if (any_of(j["state"], {"paused", "pausing"})) f.set("desired", "paused");
  }
  str sets;
  Args args;
  for (auto& p : f.kv()) {
    sets += (sets.empty() ? "" : ",") + p.first.s() + "=?";
    args.push_back(p.second);
  }
  args.push_back(jid);
  args.push_back(j["archived_at"]);
  core.db.x("UPDATE jobs SET " + sets + " WHERE id=? AND archived_at=?", args);
  int done = sqlite3_changes(core.db.h);
  V nj = core.job(jid);
  if (!done)        // restored (or revived) by someone else meanwhile
    return V::obj({{"ok", V(true)}, {"job_id", jid}, {"restored", V(false)}, {"archived", V((bool)nj["archived_at"])}, {"job", _public_job(nj)}});
  if (!eq(nj["backend"], "mac")) sadd(core.relay_dirty, jid);     // (its control doc says the same as before; pushed again so the relay has it)
  str state = any_of(nj["state"], {"paused", "pausing"}) ? "paused" : eq(nj["state"], "needs_relaunch") ? "waiting for Resume to relaunch it" : pstr(nj["state"]);
  bool user = eq(actor, "user");
  core.event(q(nj["label"]) + " restored from the archive" + (user ? str() : " (" + pstr(actor) + ")") + ". It is " + state +
                 (held ? " and now held by you (it had been paused for " + pstr(Core::reason_words(held)) + ")" : str()) + ". Nothing was started",
             "info", user ? "user" : "claude", nj["session_id"], nj["tab_id"], V(false), jid);
  core.changed();
  return V::obj({{"ok", V(true)}, {"job_id", jid}, {"restored", V(true)}, {"archived", V(false)},
                 {"held", V((bool)held || eq(nj["desired"], "paused"))}, {"grace_until", V(t.d() + RESTORE_GRACE_S)}, {"job", _public_job(nj)}});
}

// A sign of life from an archived job (its own report, or its session asking for a lease for it): it is back on the board at
// once, as it was, and what brought it back is then handled as usual.
V revive(Core& core, const V& j, const V& why) {
  if (!j || !j["archived_at"]) return j;
  core.db.x("UPDATE jobs SET archived_at=NULL, archive_reason=NULL, restored_at=? WHERE id=? AND archived_at IS NOT NULL", {u::now(), j["id"]});
  core.event(q(j["label"]) + " " + pstr(why) + ", so it is back from the archive", "warn", "claude", j["session_id"], j["tab_id"], V(false), j["id"]);
  core.changed();
  return core.job(j["id"]);
}

// Archived cloud jobs whose relay lists may still hold items (archived within ARCHIVE_LISTEN_S): for the relay drain
// (app.cloud_jobs_live), so that a late report revives the job instead of expiring unread.
V listen_jobs(Core& core) {
  return core.db.q("SELECT * FROM jobs WHERE archived_at IS NOT NULL AND archived_at > ? AND state != 'finished' "
                   "AND backend IN ('colab','kaggle') ORDER BY created_at", {u::now().d() - ARCHIVE_LISTEN_S});
}
}  // namespace lifecycle
