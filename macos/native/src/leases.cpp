// Leases and the scheduler, reaping, retention, the swap/RAM guard and its stop requests.
#include "core.h"
#include <algorithm>
#include <cerrno>
#include <climits>
#include <csignal>
#include <cstring>
#include <sqlite3.h>
#include <sys/sysctl.h>
#include <unistd.h>

static bool eq(const V& v, const char* s) { return v.is_str() && v.s() == s; }
static bool any_of(const V& v, std::initializer_list<const char*> l) { for (auto s : l) if (eq(v, s)) return true; return false; }
static bool is_true(const V& v) { return v.is_bool() && v.b_; }
static double now() { return u::now().d(); }
static long long whole(const V& v) { return v.is_dbl() ? (long long)v.d_ : (long long)v.i(); }      // what %d prints
static str q(const V& label) { return "'" + pstr(label) + "'"; }

// ------------------------------------------------------------------ leases + scheduler
// Everything the loops look up every few seconds has an index that holds (almost) only the rows they want: without
// these, one tick reads all of leases and jobs. Additive: the Python version can use the same database.
void Core::ensure_indexes() {
  for (auto sql : {
           "CREATE INDEX IF NOT EXISTS leases_by_status ON leases(status)",
           "CREATE INDEX IF NOT EXISTS leases_by_release ON leases(released_at)",
           "CREATE INDEX IF NOT EXISTS sessions_by_status ON sessions(status)",
           // (archived_at first, although it is always NULL here: that is what makes the planner prefer it to jobs_archived)
           "CREATE INDEX IF NOT EXISTS jobs_open ON jobs(archived_at, created_at) WHERE state != 'finished' AND archived_at IS NULL",
           "CREATE INDEX IF NOT EXISTS jobs_relaunch ON jobs(relaunch_wait) WHERE relaunch_wait=1",
           "CREATE INDEX IF NOT EXISTS jobs_linger ON jobs(archived_at, linger_since) WHERE linger_since IS NOT NULL",
           "CREATE INDEX IF NOT EXISTS outbox_open ON outbox(session_id) WHERE delivered_at IS NULL"})
    db.x(sql);
}

V Core::request_lease(const V& b) {
  V sid = b["session_id"];
  if (!sid) throw ApiError{400, "session_id is required"};      // a lease lives on its session's heartbeats: without one nothing would ever release it
  if (eq(session(sid)["status"], "ended")) throw ApiError{409, "session " + pstr(sid) + " has ended"};
  V backend = b["backend"].or_("mac");
  if (!any_of(backend, {"mac", "colab", "kaggle"})) throw ApiError{400, "backend must be mac, colab or kaggle"};
  V j;
  if (b["job_id"]) {
    str id = pstr(b["job_id"]);
    j = job(b["job_id"]);
    if (j["session_id"] != sid) throw ApiError{400, "job " + id + " does not belong to session " + pstr(sid)};
    if (eq(j["state"], "finished")) throw ApiError{400, "job " + id + " has finished"};      // nothing runs any more: the lease would be held for good
    if (j["backend"] != backend) throw ApiError{400, "job " + id + " runs on " + pstr(j["backend"]) + ", not on " + backend.s()};
  }
  V size = V::obj();
  for (auto k : {"cpu_cores", "ram_gb", "vram_gb", "est_minutes"}) {
    const V& v = b[k];
    if (v.is_null()) { size.set(k, strcmp(k, "est_minutes") ? V(0) : V()); continue; }
    V f = v.is_num() || v.is_str() ? u::fnum(v) : V();
    if (f.is_null() || f.d() < 0)       // a negative size would make room for others
      throw ApiError{400, str(k) + " must be a finite number >= 0"};
    size.set(k, V(f.d()));
  }
  V lid = u::new_id("l");
  V row = V::obj({{"id", lid}, {"session_id", sid}, {"job_id", b["job_id"]}, {"backend", backend},
                  {"cpu_cores", size["cpu_cores"]}, {"ram_gb", size["ram_gb"]},
                  {"gpu", V((bool)b["gpu"])}, {"vram_gb", size["vram_gb"]},
                  {"est_minutes", size["est_minutes"]}, {"status", "queued"}, {"reason", "waiting"},
                  {"private", V((bool)b["private"])}, {"created_at", u::now()}});
  if (row["job_id"]) {
    // Only a valid request from its own session can revive the job.
    lifecycle::revive(*this, j, "got a lease request from its session");
    V pid = b["waiter_pid"];
    if (j["managed_command"] && pid.is_int() && 1 < pid.i() && pid.i() <= 2147483647) {
      // The waiter can be inspected for liveness only. It never grants signal authority.
      row.set("waiter_pid", pid);
      row.set("waiter_started", u::proc_started(pid));
      row.set("claim_required", V(is_true(b["claim_required"])));
    }
  }
  V st = settings();
  auto refuse = [&](const str& why) { row.set("status", "refused"); row.set("reason", why); };
  if (!st["backends"].get(backend.s().c_str(), V(true))) refuse(backend.s() + " is switched off in settings");
  else if (eq(backend, "mac")) {
    double total = mac["ram_total_gb"].d();
    if (row["ram_gb"].d() + st["ram_headroom_gb"].d() > total)
      refuse(fmt("needs %.1f GB + %.0f GB headroom but the Mac has %.0f GB", row["ram_gb"].d(), st["ram_headroom_gb"].d(), total));
    else if (row["cpu_cores"].d() > mac["cores"].d()) refuse("asks for more cores than the Mac has");
    else if (V never = _never_fits(row)) {
      refuse(pstr(never));
      _lease_local.set(lid.s(), V(true));       // (it quotes a cap: its line stays on the Mac)
    }
  }
  db.insert("leases", row);
  bool refused = eq(row["status"], "refused");
  if (row["job_id"] && !refused) {
    // kept on the job: a relaunch asks for the same again, also after housekeeping has deleted this row
    V res = V::obj();
    for (auto k : {"cpu_cores", "ram_gb", "gpu", "vram_gb", "est_minutes", "private"}) res.set(k, row[k]);
    res.set("session_id", sid);
    db.update("jobs", "id", row["job_id"], V::obj({{"resources", res}}));
  }
  if (refused)
    event("Lease refused: " + pstr(row["reason"]), "warn", "claude", sid, V(),
          V((bool)row["private"] || (bool)_lease_local.get(lid.s())), row["job_id"]);
  else schedule();
  V l = db.one("SELECT * FROM leases WHERE id=?", {lid});
  V out = V::obj({{"lease_id", lid}, {"status", l["status"]}, {"reason", l["reason"]}});
  if (l["claim_required"]) out.set("claim_required", V(true));
  if (eq(l["status"], "queued")) {
    V pos;
    for (auto& w : queue()) if (w["id"] == lid) { pos = w["position"]; break; }
    out.set("position", pos);
  }
  return out;
}

// Confirm a Mac launch just before spawn. A queued poll never claims anything. Only the original waiter can confirm,
// and retrying a lost response does not allocate another lease or update the claim time.
V Core::claim_lease(const V& lid, const V& b) {
  V l = db.one("SELECT * FROM leases WHERE id=?", {lid});
  if (l.is_null()) throw ApiError{404, "unknown lease"};
  if (!l["claim_required"] || !b["waiter_pid"].is_int() || l["waiter_pid"] != b["waiter_pid"] ||
      l["session_id"] != b["session_id"] || l["job_id"] != b["job_id"])
    throw ApiError{409, "not the waiting launcher for this lease"};
  if (!eq(l["status"], "granted")) return V::obj({{"status", l["status"]}, {"reason", l["reason"]}});
  V j = job(l["job_id"]);
  if (eq(j["state"], "finished") || j["cancel_requested"] || j["archived_at"]) return V::obj({{"status", "cancelled"}});
  if (!eq(j["desired"], "running") || !eq(j["state"], "running"))
    return V::obj({{"status", "queued"}, {"reason", "paused while waiting"}});
  if (eq(u::proc_state(l["waiter_pid"], l["waiter_started"]), "dead")) throw ApiError{409, "the original launcher exited"};
  if (l["claimed_at"].is_null()) db.update("leases", "id", lid, V::obj({{"claimed_at", u::now()}}));
  return V::obj({{"status", "granted"}, {"claimed", V(true)}});
}

V Core::release_lease(const V& lid, const V& why) {
  V l = db.one("SELECT * FROM leases WHERE id=?", {lid});
  if (l.is_null()) throw ApiError{404, "unknown lease"};
  if (any_of(l["status"], {"granted", "queued"})) {
    sdel(_lease_local, lid);
    db.update("leases", "id", lid, V::obj({{"status", "released"}, {"released_at", u::now()}, {"reason", why}}));
    outbox(l["session_id"], "lease_change", V::obj({{"lease_id", lid}, {"status", "released"}, {"reason", why}, {"at", u::now()}}));
    schedule();
    changed();
  }
  return V::obj({{"ok", V(true)}});
}

V Core::queue(DB* d) {
  V rows = (d ? *d : db).q("SELECT l.*, COALESCE(s.priority, 2) AS priority, s.name AS session_name "
                           "FROM leases l LEFT JOIN sessions s ON s.id = l.session_id "
                           "WHERE l.status='queued' ORDER BY COALESCE(s.priority, 2), l.created_at");
  int i = 0;
  for (V r : rows) {
    r.set("position", V(++i));
    r.set("waiting_since", V(r["created_at"]));      // (a queued lease has waited since it was asked for)
  }
  return rows;
}

// RAM a granted Mac lease still stands for beyond what the Mac's free memory already shows: what its job has not
// allocated yet. With a process that can be measured, the lease's ram_gb minus the memory of the job's processes, for as
// long as the lease is held. Without one, all of it until the lease is released: a report from the job says that it is
// alive, not that it has allocated what it asked for.
V Core::_promised_gb(const V& g, const V& inspect) {
  V ram = g["ram_gb"].or_(0);
  if (ram.d() <= 0) return V(0.0);
  V j = inspect && g["job_id"] ? job(g["job_id"], false) : V();
  if (!j.is_null()) {
    V rss = _job_rss_gb(j);
    if (!rss.is_null()) return V(std::max(0.0, ram.d() - rss.d()));
  }
  return ram;
}

// Memory that is the job's own, in GB, summed over the process group the coordinator started for it, or over its verified
// process with all its children: each process's private memory footprint. Not RSS: three workers that map one 8 GB dataset
// show 24 GB of RSS for 8 GB of pages, and crediting that against the reservation promised the same RAM twice. None when
// there is no process to measure, or when any one of them cannot be read: then nothing is credited. Measured at most
// every 5 s per job (this runs for every queued lease on every scheduling round).
V Core::_job_rss_gb(const V& j) {
  str jid = pstr(j["id"]);
  V hit = _rss.get(jid);
  if (hit && now() - hit[0].d() < 5) return hit[1];
  V gb;
  std::vector<V> procs;
  bool some = true;
  V g = groups.get(jid);
  if (!g.is_null() && eq(_group_state(j["id"]), "alive")) procs = u::group_members(g["pgid"]).items();
  else if (eq(j["backend"], "mac") && j["pid"] && is_true(_alive(j))) {
    procs.push_back(j["pid"]);
    for (auto& c : u::job_descendants(j["pid"])) procs.push_back(c[0]);
  } else some = false;
  if (some) {
    double total = 0;
    for (auto& p : procs) {
      V own = u::proc_footprint(p);
      if (own.is_null()) {
        if (eq(u::proc_state(p, V()), "dead")) continue;      // exited meanwhile: it holds nothing any more
        some = false;       // (macOS lets no process read another one's USS either: nothing credited)
        break;
      }
      total += own.d();
    }
    if (some) gb = V(total / 1073741824.0);
  }
  _rss.set(jid, V::arr({u::now(), gb}));
  return gb;
}

// caps: capacity reports to judge by, {backend: data or None}, instead of the stored ones (the public snapshot words a
// queued lease's reason from publishable inputs only; then no process is inspected either, and the fan limit and the
// caps, which are local matters, are left out).
V Core::_can_grant(const V& l, const V& granted, const V& caps) {
  V r = _admit(l, granted, caps);
  return V::arr({r[0], r[1]});
}

// -> [fits, why, local]. local: `why` quotes the fan limit or one of the user's caps: never published.
V Core::_admit(const V& l, const V& granted, const V& caps) { return _admit_(l, granted, caps); }

V Core::_admit_(const V& l, const V& granted, const V& caps) {
  auto no = [](const str& why, bool local = false) { return V::arr({V(false), V(why), V(local)}); };
  auto yes = [](const str& why) { return V::arr({V(true), V(why), V(false)}); };
  V st = settings();
  str b = pstr(l["backend"]);
  if (!st["backends"].get(b.c_str(), V(true))) return no(b + " is switched off");
  std::vector<V> mine;
  for (auto& g : granted) if (g["backend"] == l["backend"]) mine.push_back(g);
  if (b == "mac") {
    if (eq(guard["status"], "tripped")) return no("swap/RAM guard is active: " + pstr(guard["reason"]));
    double cores = 0;
    for (auto& g : mine) cores += g["cpu_cores"].d();
    if (caps.is_null()) {
      if (eq(heat["status"], "over")) return no("fans over your limit", true);
      int64_t n = st["max_mac_jobs"].i();
      if (n && (int64_t)mine.size() >= n) return no(pstr(_mac_jobs_words(V((long long)n))), true);      // granted Mac leases, whatever their size
      if (st["max_cpu_cores"] && cores + l["cpu_cores"].d() > st["max_cpu_cores"].d())
        return no(fmt("waiting for CPU cores (%g of your cap of %lld in use)", cores, whole(st["max_cpu_cores"])), true);
      double held = 0;
      for (auto& g : mine) held += g["ram_gb"].d();
      if (st["max_ram_gb"] && held + l["ram_gb"].d() > st["max_ram_gb"].d())
        return no(fmt("waiting for RAM (%.1f of your cap of %g GB leased)", held, st["max_ram_gb"].d()), true);
    }
    if (cores + l["cpu_cores"].d() > mac["cores"].d())
      return no(fmt("waiting for CPU cores (%g of %lld in use)", cores, whole(mac["cores"])));
    // RAM that granted leases stand for and their jobs have not allocated yet
    double promised = 0;
    for (auto& g : mine) promised += _promised_gb(g, V(caps.is_null())).d();
    double free_after = mac["ram_available_gb"].d() - promised - l["ram_gb"].d();
    if (free_after < st["ram_headroom_gb"].d())
      return no(fmt("would leave %.1f GB free, under the %.0f GB headroom", free_after, st["ram_headroom_gb"].d()));
    if (l["gpu"] && std::count_if(mine.begin(), mine.end(), [](const V& g) { return (bool)g["gpu"]; }) >= st["mac_gpu_slots"].i())
      return no("Mac GPU is in use by another session");
    return yes(fmt("fits with %.1f GB to spare", free_after));
  }
  if (!l["gpu"]) return yes("granted");
  V cap = caps.is_null() ? db.one("SELECT data FROM capacity WHERE backend=?", {b})["data"] : caps.get(b);
  str name = b == "kaggle" ? "Kaggle" : b == "colab" ? "Colab" : b;
  std::vector<V> gpus;
  for (auto& g : mine) if (g["gpu"]) gpus.push_back(g);
  V left_h = u::fnum(cap["weekly_quota_left_h"]);      // reported by sessions: may be a string
  if (b == "kaggle" && !left_h.is_null()) {
    double need_h = l["est_minutes"].or_(60).d() / 60.0;
    // What the granted GPU leases still expect to use is spoken for. A lease that was already running when the quota was
    // reported has used part of its estimate; that part is off the reported number already.
    double seen = u::fnum(cap["reported_at"], V(0)).d(), reserved = 0;
    for (auto& g : gpus)
      reserved += std::max(0.0, g["est_minutes"].or_(60).d() / 60.0 - std::max(0.0, seen - g["granted_at"].or_(seen).d()) / 3600.0);
    if (left_h.d() - reserved < need_h)
      return no(fmt("Kaggle weekly GPU quota too low (%.1f h left%s)", left_h.d(),
                    reserved ? fmt(", %.1f h of it reserved by granted leases", reserved).c_str() : ""));
  }
  V slots = u::fnum(cap["gpu_count"]);      // None: not reported = unknown, no limit. 0: there is no GPU.
  if (!slots.is_null() && slots.d() <= 0) return no("no " + name + " GPU is reported (gpu_count 0)");
  if (!slots.is_null() && (int64_t)gpus.size() >= slots.i()) return no("all reported " + name + " GPUs are leased");
  return yes("granted");
}

V Core::schedule() {
  // Runs on every tick. Nothing queued and no grant that still waits for its launcher: only the relaunches are left to look at.
  if (db.one("SELECT 1 AS x FROM leases WHERE status IN ('granted','queued') AND "
             "(status='queued' OR (claim_required AND claimed_at IS NULL)) LIMIT 1").is_null()) {
    relaunch_tick();
    return V();
  }
  V granted = V::arr();
  for (auto& l : db.q("SELECT * FROM leases WHERE status='granted'"))
    if (!lifecycle::retire_dead_waiter(*this, l)) granted.push(l);
  V blocked = V::obj();
  for (V l : queue()) {
    if (lifecycle::retire_dead_waiter(*this, l)) continue;
    str lid = pstr(l["id"]);
    if (l["job_id"]) {
      V jb = db.one("SELECT desired, state FROM jobs WHERE id=?", {l["job_id"]});
      // Keep the original queue position while paused. Only requests eligible to run participate in priority and
      // head-of-line blocking.
      if (jb && (eq(jb["desired"], "paused") || any_of(jb["state"], {"paused", "pausing"}))) {
        if (!eq(l["reason"], "paused while waiting")) {
          db.update("leases", "id", l["id"], V::obj({{"reason", "paused while waiting"}}));
          changed();
        }
        continue;
      }
      if (eq(l["reason"], "paused while waiting")) {
        db.update("leases", "id", l["id"], V::obj({{"reason", "waiting"}}));
        l.set("reason", "waiting");
        changed();
      }
    }
    if (shas(blocked, l["backend"])) continue;      // strict priority-then-age per backend: no overtaking
    if (V never = _never_fits(l)) {
      // a cap was lowered while it waited: it can never be granted now, and would hold up everything behind it
      _lease_local.set(lid, V(true));
      db.update("leases", "id", l["id"], V::obj({{"status", "refused"}, {"reason", never}, {"released_at", u::now()}}));
      outbox(l["session_id"], "lease_change", V::obj({{"lease_id", l["id"]}, {"status", "refused"}, {"reason", never}, {"at", u::now()}}));
      event("Lease refused: " + pstr(never), "warn", "claude", l["session_id"], V(), V(true), l["job_id"]);
      continue;
    }
    V adm = _admit(l, granted);
    V why = adm[1];
    if (adm[0]) {
      _lease_local.pop(lid);
      // (how much room is left says something about every lease that counted: not quoted in a line that may be published
      // when one of them, or the capacity report, is private)
      str shown = _private_inputs(l["backend"], l["id"]) ? "" : " (" + pstr(why) + ")";
      db.update("leases", "id", l["id"], V::obj({{"status", "granted"}, {"granted_at", u::now()}, {"reason", why}}));
      l.set("status", "granted");
      l.set("granted_at", u::now());
      granted.push(l);
      outbox(l["session_id"], "lease_change", V::obj({{"lease_id", l["id"]}, {"status", "granted"}, {"backend", l["backend"]}, {"at", u::now()}}));
      event("Lease granted to " + pstr(l["session_name"].or_(l["session_id"]).or_("a relaunched job")) + " on " + pstr(l["backend"]) + shown,
            "info", "claude", l["session_id"], V(), V((bool)l["private"]), l["job_id"]);
    } else {
      sadd(blocked, l["backend"]);
      if (adm[2]) _lease_local.set(lid, V(true)); else _lease_local.pop(lid);
      if (l["reason"] != why) {
        db.update("leases", "id", l["id"], V::obj({{"reason", why}}));
        changed();
      }
    }
  }
  relaunch_tick();      // a Mac relaunch that was waiting for this
  return V();
}

// A granted lease is kept while its job is alive, whatever its session's heartbeats say: the job reported progress within
// the last 2 minutes, or its process (verified by pid and creation time) exists; a job paused in memory does not report,
// but still holds what was leased. The lease goes when the job finishes, exits, crashes, is stopped or cancelled.
V Core::_lease_job_alive(const V& l) {
  if (!l["job_id"]) return V(false);
  V j = job(l["job_id"], false);
  bool has = !j.is_null();
  if (has && j["relaunch_wait"] && j["relaunch_lease"] == l["id"] && eq(j["state"], "resuming"))
    return V(true);       // asked for by the coordinator for a relaunch that waits for exactly this lease
  if (!eq(l["status"], "granted")) return V(false);
  if (has && eq(j["backend"], "kaggle") && eq(j["state"], "resuming") && eq(j["desired"], "running") && j["relaunch_lease"] == l["id"] &&
      (j["dispatched_gen"].i() < j["launch_gen"].i() || now() - j["last_progress_at"].d() < KAGGLE_FIRST_REPORT_S))
    return V(true);       // its re-push is queued or under way, or went out and the notebook is starting
  if (has && _lingering(j)) return V(true);     // it said it exited, but its process still holds the memory (a notebook kernel)
  if (!has || any_of(j["state"], {"finished", "needs_relaunch"}) || j["exited"] || j["released"]) return V(false);
  if (!eq(j["backend"], "mac")) {
    // A cloud runtime has no process the Mac could look at: its grant goes only when the same per-job relay evidence that
    // check_silent uses says that it is gone, never because its session went stale or a drain failed.
    V quiet = _silent_for(j);
    return V(!j["presumed_gone"] && !(_expected(j) && !quiet.is_null() && quiet.d() >= SILENT_S));
  }
  if (now() - j["last_progress_at"].d() < JOB_ALIVE_S) return V(true);
  if (any_of(_group_state(j["id"]), {"alive", "unknown"})) return V(true);
  // a process that cannot be inspected (unknown) is not dead: its lease is not released on that
  return V(!j["pid_started"].is_null() && any_of(_liveness(j), {"alive", "unknown"}));
}

// Release leases of sessions that missed heartbeats for 2 min (not right after wake), except granted leases whose job is
// still alive (see _lease_job_alive).
V Core::reap() {
  if (!mac_awake || now() - last_wake_at.d() < settings()["wake_grace_s"].d()) return V();
  double cutoff = now() - HEARTBEAT_TIMEOUT_S;
  // the slot a relaunched job without a session holds (_relaunch_admit) goes when that job has stopped
  for (auto& l : db.q("SELECT * FROM leases WHERE status IN ('granted','queued') AND COALESCE(job_id,'') != '' AND "
                      "(COALESCE(session_id,'')='' OR session_id NOT IN (SELECT id FROM sessions)) ORDER BY rowid"))
    if (!_lease_job_alive(l)) release_lease(l["id"], "its job has stopped");
  // an ended session's leases that stayed with a running job (end_session) go when that job has stopped or gone quiet
  // (CROSS JOIN: from the few open leases to their sessions, not from the thousands of ended sessions to their leases)
  for (auto& l : db.q("SELECT l.* FROM leases l CROSS JOIN sessions s ON s.id = l.session_id "
                      "WHERE s.status='ended' AND l.status IN ('granted','queued') ORDER BY s.rowid, l.status, l.rowid"))
    if (!_lease_job_alive(l)) release_lease(l["id"], "session ended and its job has stopped");
  // stale sessions too: one can ask for a lease without ever sending a heartbeat again
  for (auto& s : db.q("SELECT * FROM sessions WHERE status IN ('active','stale') AND last_heartbeat < ? AND (status='active' OR "
                      "EXISTS (SELECT 1 FROM leases WHERE session_id=sessions.id AND status IN ('granted','queued'))) ORDER BY rowid",
                      {cutoff})) {
    V held = db.q("SELECT id, status, job_id, private FROM leases WHERE session_id=? AND status IN ('granted','queued')", {s["id"]});
    V due = V::arr();
    for (auto& l : held) if (!_lease_job_alive(l)) due.push(l);
    if (eq(s["status"], "stale") && due.empty()) continue;      // nothing new to say: no event every 10 s while a job keeps its lease
    db.update("sessions", "id", s["id"], V::obj({{"status", "stale"}}));
    for (auto& l : due) release_lease(l["id"], "no heartbeat for 2 min");
    // the line that may be published counts publishable leases only; the rest get a private line
    V hid = V::obj();
    for (auto& l : held) if (l["private"] || _private_owner(V(), V(), l["job_id"])) sadd(hid, l["id"]);
    auto words = [](long long rel, long long kept) {
      return fmt("released %lld lease(s)", rel) + (kept ? fmt("; kept %lld held by a job that is still running", kept) : str());
    };
    long long n_due = 0, n_kept = 0;
    for (auto& l : due) n_due += !shas(hid, l["id"]);
    for (auto& l : held) n_kept += !due.contains(l) && !shas(hid, l["id"]);
    str head = "Session " + q(s["name"]) + " missed heartbeats for 2 min; ";
    event(head + words(n_due, n_kept), "warn", "claude", s["id"]);
    if (hid)
      event(head + "private leases: " + words((long long)due.size() - n_due, (long long)held.size() - (long long)due.size() - n_kept),
            "warn", "claude", s["id"], V(), V(true));
  }
  // jobs left behind by agents that are gone: archived (reversibly) once nothing of theirs runs and nobody has touched them
  // for long; at most every lifecycle::ARCHIVE_EVERY_S (lifecycle::archive_tick)
  lifecycle::archive_tick(*this);
  return V();
}

// ------------------------------------------------------------------ housekeeping
// Retention, at most once per HOUSEKEEPING_EVERY_S (called at startup and from the slow loop): delivered outbox rows,
// released/refused leases and resolved flags older than their limits are deleted, and so are in-memory flag cooldown
// entries that have run out. Events and metrics are never deleted. Returns the rows deleted per table, or None when it is
// not due yet. (EXISTS where the original has "id IN (SELECT ..)": that builds a table of all 14,000 finished jobs first.)
V Core::housekeeping(const V& force) {
  double t = now();
  if (!force && t - _housekept_at.d() < HOUSEKEEPING_EVERY_S) return V();
  _housekept_at = V(t);
  // Retire long-disconnected, empty sessions without deleting their tabs, history or inbox. An agent can reconnect by
  // heartbeat. Preserve the session's actual last contact time.
  db.x("UPDATE sessions SET status='ended',ended_at=last_heartbeat "
       "WHERE status='stale' AND last_heartbeat<? "
       "AND NOT EXISTS (SELECT 1 FROM jobs WHERE session_id=sessions.id "
       "AND state!='finished' AND archived_at IS NULL) "
       "AND NOT EXISTS (SELECT 1 FROM leases WHERE session_id=sessions.id AND status IN ('granted','queued')) "
       "AND NOT EXISTS (SELECT 1 FROM outbox WHERE session_id=sessions.id AND kind='note' "
       "AND delivered_at IS NULL)", {t - STALE_EXPIRE_S});
  db.x("UPDATE flags SET resolved_at=? WHERE resolved_at IS NULL AND rule IN "
       "('checkpoint','unconfirmed','silent') AND EXISTS (SELECT 1 FROM jobs WHERE id=flags.job_id AND state='finished')", {t});
  const double day = 86400.0;
  struct { const char *table, *where; long long keep_days; } const limits[] = {
      {"outbox", "delivered_at IS NOT NULL AND delivered_at < ?", OUTBOX_KEEP_DAYS},
      {"leases", "+status IN ('released','refused') AND COALESCE(released_at, created_at) < ?", LEASE_KEEP_DAYS},
      {"flags", "resolved_at IS NOT NULL AND resolved_at < ?", FLAG_KEEP_DAYS},
      {"quarantine", "created_at < ?", QUARANTINE_KEEP_DAYS}};
  V n = V::obj();
  int64_t sum = 0, outbox_n = 0;
  for (auto& k : limits) {
    db.x(str("DELETE FROM ") + k.table + " WHERE " + k.where, {t - (double)k.keep_days * day});
    int64_t c = sqlite3_changes64(db.h);
    n.set(k.table, V((long long)c));
    sum += c;
    if (!strcmp(k.table, "outbox")) outbox_n = c;
  }
  // ...and what was never fetched, once nobody is left to fetch it: the session ended or stopped sending heartbeats more
  // than OUTBOX_KEEP_DAYS ago
  double cut = t - (double)OUTBOX_KEEP_DAYS * day;
  db.x("DELETE FROM outbox WHERE delivered_at IS NULL AND created_at < ? AND "
       "EXISTS (SELECT 1 FROM sessions WHERE id=outbox.session_id AND ("
       "(status='ended' AND COALESCE(ended_at, last_heartbeat, 0) < ?) OR "
       "(status='stale' AND COALESCE(last_heartbeat, 0) < ?)))", {cut, cut, cut});
  int64_t c = sqlite3_changes64(db.h);
  n.set("outbox", V((long long)(outbox_n + c)));
  sum += c;
  V local = V::obj();
  for (auto& p : _lease_local.kv())
    if (db.one("SELECT 1 AS x FROM leases WHERE id=? AND status IN ('queued','refused')", {V(p.first)})) local.set(p.first, p.second);
  _lease_local = local;
  auto expire = [](V& d, const std::function<bool(const V&)>& old) {
    V keep = V::obj();
    for (auto& p : d.kv()) if (!old(p.second)) keep.set(p.first, p.second);
    if (keep.size() != d.size()) d = keep;
  };
  expire(_doc_step, [&](const V& hit) { return t - hit[1].d() > day; });
  expire(_flag_last, [&](const V& at) { return t - at.d() > FLAG_COOLDOWN_MAX_S; });
  expire(_rss, [&](const V& hit) { return t - hit[0].d() > 60; });
  if (sum) {
    u::log("INFO", "housekeeping deleted " + prepr(n));
    changed();
  }
  return n;
}

// ------------------------------------------------------------------ guard
V Core::guard_tick(const V& sample) {
  mac = sample;
  V ts = sample["ts"].or_(u::now());
  size_t have = mac_history.size();
  if (have && ts.d() - mac_history.at(have - 1)[0].d() > 15) { mac_history = V::arr(); have = 0; }     // don't connect a line across sleep or downtime
  V fan;
  V view = mac_view();
  for (auto& f : view["fans"]) if (fan.is_null() || lt(fan, f["rpm"])) fan = f["rpm"];
  V hist = V::arr();      // a new list each time: whoever is still writing out the old one keeps it as it was
  hist.mut().reserve(std::min<size_t>(have, 59) + 1);
  for (size_t i = have > 59 ? have - 59 : 0; i < have; i++) hist.push(mac_history.at(i));
  hist.push(V::arr({ts, sample["cpu_pct"], sample["gpu_pct"], sample["ram_used_pct"], fan}));
  mac_history = hist;
  V st = settings();
  V g = guard;
  g.set("mode", st["guard_mode"]);
  g.set("headroom_gb", st["ram_headroom_gb"]);
  g.set("free_gb", sample["ram_available_gb"]);
  V sw = sample["swap_used_mb"];
  if (g["swap_baseline_mb"].is_null()) {
    g.set("swap_baseline_mb", db.kv_get("swap_baseline_mb"));
    if (g["swap_baseline_mb"].is_null() || lt(sw, g["swap_baseline_mb"])) g.set("swap_baseline_mb", sw);
  }
  if (lt(sw, g["swap_baseline_mb"])) {
    g.set("swap_baseline_mb", sw);      // swap shrank: tighten the baseline
    db.kv_set("swap_baseline_mb", sw);
  }
  double avail = sample["ram_available_gb"].d(), headroom = st["ram_headroom_gb"].d();
  V reasons = V::arr();
  std::vector<str> watch;
  if (avail < headroom) reasons.push(fmt("only %.1f GB free, under the %.0f GB headroom", avail, headroom));
  else if (avail < headroom * 1.25) watch.push_back("free RAM close to the headroom");
  if (eq(st["guard_mode"], "strict") && sw.d() > 0) reasons.push(fmt("swap in use (%.0f MB)", sw.d()));
  else if (eq(st["guard_mode"], "growth") && sw.d() > g["swap_baseline_mb"].d() + st["swap_growth_mb"].d())
    reasons.push(fmt("swap grew by %.0f MB", sw.d() - g["swap_baseline_mb"].d()));
  if (eq(sample["pressure"], "critical")) reasons.push("memory pressure critical");
  else if (eq(sample["pressure"], "warn")) watch.push_back("memory pressure elevated");
  V prev = g["status"];
  bool bad = (bool)reasons, ram_short = avail < headroom, tripped;
  // Hysteresis: one odd sample neither trips the guard nor ends a trip. It trips after guard_trip_samples bad samples in a
  // row. A trip that was about free RAM ends only after guard_clear_samples samples in a row with free RAM >= headroom +
  // margin (otherwise it flaps around the headroom, granting and refusing leases); a swap/pressure trip ends with its cause.
  _guard_bad = bad ? V((long long)_guard_bad.i() + 1) : V(0);
  if (eq(prev, "tripped")) {
    _guard_ram = V((bool)_guard_ram || ram_short);
    bool roomy = avail >= headroom + guard_clear_margin_gb.d();
    _guard_good = !bad && roomy ? V((long long)_guard_good.i() + 1) : V(0);
    tripped = bad || (_guard_ram && _guard_good.i() < guard_clear_samples.i());
  } else {
    tripped = _guard_bad.i() >= guard_trip_samples.i();
    _guard_ram = V(tripped && ram_short);
    _guard_good = V(0);
  }
  if (tripped && !bad) watch = {fmt("waiting for free RAM to stay above %.0f GB", headroom + guard_clear_margin_gb.d())};
  if (bad) { watch.clear(); for (auto& r : reasons) watch.push_back(r.s()); }
  g.set("status", tripped ? "tripped" : watch.empty() ? "ok" : "watch");
  g.set("reason", join(watch, "; "));
  if (g["status"] != prev) {
    event("Swap/RAM guard: " + g["status"].s() + (g["reason"] ? " (" + g["reason"].s() + ")" : ""), tripped ? "warn" : "info");
    if (eq(prev, "tripped")) {
      _guard_asked = V::obj();      // the next trip starts afresh
      _target = V();
      _owed_resumes();              // Resumes pressed during the trip are carried out now
      _stops_revoke();              // requests not yet enforced are withdrawn, not forgotten
      schedule();
    }
  }
  if (_owed && !tripped && !bad) _owed_resumes();      // (also the ones a restart found in the database)
  _stops_tick(V(tripped && bad));                      // every stop request is followed up on every sample
  if (tripped && bad) _guard_act(reasons, sw);         // act only on a sample that is itself bad
  return V();
}

// Carry out the Resumes that were pressed while the guard needed their job stopped (request_resume). The guard is no longer
// tripped. A job that has stopped meanwhile is relaunched through the usual admission; one that has had its SIGTERM and is
// still exiting is relaunched once it is gone (the older meaning of resume_owed, with desired = running).
V Core::_owed_resumes() {
  _owed = V(false);
  for (auto& j : db.q("SELECT id FROM jobs WHERE resume_owed=1 AND desired='paused' AND state != 'finished' AND archived_at IS NULL "
                      "ORDER BY rowid")) {
    db.update("jobs", "id", j["id"], V::obj({{"resume_owed", 0}}));
    V r = _stops.get(j["id"].s());
    if (!r.is_null() && !any_of(r["stage"], {"term", "kill"})) _stops.pop(j["id"].s());      // withdrawn here, by the Resume
    try {
      request_resume(j["id"], "memory is free again; Resume was pressed during the guard trip");
    } catch (ApiError&) {
    }
  }
  return V();
}

V Core::_guard_act(const V& reasons, const V& sw) {
  V g = guard;
  bool grew = false;
  if (eq(g["mode"], "growth")) for (auto& r : reasons) grew = grew || starts(r.s(), "swap grew");
  auto accept = [&] { g.set("swap_baseline_mb", sw); db.kv_set("swap_baseline_mb", sw); };
  if (_target) {
    V jid = _target;
    V r = _stops.get(jid.s());
    // That job has its grace period, or is being force-stopped (_stops_tick). While that is under way it stays the target:
    // the growth is NOT accepted as the new baseline before it is really gone, and no other job is asked.
    if (!r.is_null() && !eq(r["stage"], "coop")) return V();
    // gone, resumed, or a job that may not be force-stopped (it is not asked again during this trip)
    V j = job(jid, false);
    if (!r.is_null() && r["told"] && !j.is_null() && _coop_running(j) && now() - r["asked_at"].d() < GUARD_GRACE_S)
      return V();       // its session was told only just now: one job at a time here too
    bool gone = r.is_null() && (j.is_null() || eq(j["state"], "finished") || (bool)_gone(j));
    _target = V();
    if (gone && grew) accept();     // acted on this growth; only new growth trips again
    // one at a time: this tick's sample may predate the memory that job frees when it exits, so pick the next job (if still
    // tripped) from a fresh sample on the next tick
    return V();
  }
  for (auto& p : _stops.kv()) if (any_of(p.second["stage"], {"term", "kill"})) {
    // a job from an earlier trip has had its SIGTERM and is still being followed up: it is this trip's target too. It is not
    // asked again (that would restart its deadlines) and nobody else is asked before it is gone.
    _target = V(p.first);
    sadd(_guard_asked, _target);
    return V();
  }
  // Each job is asked once per trip. First kind: jobs with a live process, which can be watched and, if need be,
  // force-stopped. (a job that said it exited while its process stays, a notebook kernel, still holds its memory: _lingering)
  std::vector<V> jobs, mac_, coop, cands;
  for (auto& j : active_jobs(V(false))) if (!j["exited"] || _lingering(j)) jobs.push_back(j);
  // ...and so does a group the coordinator started whose leader has exited while a member runs on
  for (auto& j : jobs)
    if (any_of(j["state"], {"running", "resuming", "pausing", "paused"}) && (is_true(_alive(j)) || eq(_group_state(j["id"]), "alive")))
      mac_.push_back(j);
  // A Mac job with no verified process (most jobs a session runs by hand are registered without a pid) can't be watched or
  // signalled, but it holds memory all the same: it is asked too, and its session is told at once to stop it (_stop_tell).
  for (auto& j : jobs) if (_unverified(j)) coop.push_back(j);
  for (auto* l : {&mac_, &coop}) for (auto& j : *l) if (!shas(_guard_asked, j["id"])) {
    // A frozen job with no resume_cmd cannot be auto-relaunched after SIGTERM: flag it instead of killing it
    if (_frozen.has(j["id"].s()) && !j["resume_cmd"]) {
      sadd(_guard_asked, j["id"]);
      flag("frozen_no_resume", j["id"].s() + "|frozen_no_resume",
           q(j["label"]) + " is frozen and holds RAM while memory is tight, but has no resume command so the guard "
                           "did not kill it; Stop or Resume it yourself",
           j["session_id"], j["id"], j["tab_id"], V(300));
      continue;
    }
    cands.push_back(j);
  }
  if (cands.empty()) {
    // no Mac job (left) to stop, so this growth isn't something the guard can act on. Accept it as the new baseline;
    // otherwise the guard stays tripped until reboot (swap doesn't shrink) and every Mac lease is refused. New growth still
    // trips again. While an asked job is still running the baseline stays: its memory has not been freed. That goes for a
    // job without a pid as well, until its session says it has stopped.
    if (grew && mac_.empty() && std::none_of(jobs.begin(), jobs.end(), [&](const V& j) { return (bool)_coop_running(j); })) accept();
    return V();
  }
  // the least important session's newest job
  struct Rank { double pri, created; const V* j; };
  std::vector<Rank> rank;
  for (auto& j : cands)
    rank.push_back({db.one("SELECT priority FROM sessions WHERE id=?", {j["session_id"]})["priority"].or_(2).d(), j["created_at"].d(), &j});
  V t = *std::min_element(rank.begin(), rank.end(), [](const Rank& a, const Rank& b) {
           return a.pri != b.pri ? a.pri > b.pri : a.created > b.created; })->j;
  request_pause(t["id"], "guard", V(true));
  V j = job(t["id"]);
  V r = _stop_open(j, t);
  _target = t["id"];
  sadd(_guard_asked, t["id"]);
  bool tell = r["kind"].is_null() && !is_true(_alive(j));      // nothing to wait for and nothing to signal
  std::vector<str> rs;
  for (auto& x : reasons) rs.push_back(x.s());
  str action = "asked " + q(t["label"]) + " to save and stop to free memory (" + join(rs, "; ") + ")" +
               (tell ? "; it has no process on record, so its session was told to stop it" : "");
  g.set("last_action", action);
  g.set("last_action_at", u::now());
  event("Guard " + action, "warn", "claude", t["session_id"], t["tab_id"], V((bool)t["private"]), t["id"]);
  if (tell) _stop_tell(j, r, reporterless(t));
  return V();
}

// A Mac job that may be running although no process can be verified for it (no pid on record, or one that cannot be
// inspected): a cooperative candidate for the guard. Not one that waits for its relaunch (nothing runs), and not a paused one.
V Core::_unverified(const V& j) {
  return V(eq(j["backend"], "mac") && !j["exited"] && any_of(j["state"], {"running", "resuming", "pausing"}) &&
           !j["relaunch_wait"] && _alive(j).is_null() && _group_state(j["id"]).is_null());
}

// Does a Mac job without a verified process still count as running? Yes until something says it stopped: its state is
// running/resuming/pausing, or the guard marked it paused itself (a job that had never reported, see request_pause) and
// neither the job nor its session has confirmed.
V Core::_coop_running(const V& j) {
  V r = _stops.get(j["id"].s());
  bool running = (bool)_unverified(j) ||
                 (r && r["unconfirmed"] && eq(j["backend"], "mac") && eq(j["state"], "paused") && !j["exited"] && !j["reported"] &&
                  _alive(j).is_null());
  if (!running || !_session_quiet(j)) return V(running);
  // Its session sends no heartbeats any more (or has ended): nothing will ever say that the job stopped. It counts only while
  // a stop request for it is under COOP_QUIET_S old (the session may come back and fetch it); after that the guard stops
  // waiting for it (_stops_tick).
  return V(r && eq(r["stage"], "coop") && !r["given_up"] && now() - r["asked_at"].d() < COOP_QUIET_S);
}

// Nobody is there who could be told about the job, or confirm anything for it: its session is stale (no heartbeats) or
// ended, or the job has no session at all.
V Core::_session_quiet(const V& j) {
  V s = j["session_id"] ? session(j["session_id"], V(false)) : V();
  return V(s.is_null() || !eq(s["status"], "active"));
}

// A Mac job with no process on record whose session has gone quiet: nothing can confirm a Pause, and nothing can be told to
// stop it.
V Core::_nobody_there(const V& j) {
  return V(eq(j["backend"], "mac") && !j["pid"] && _group_state(j["id"]).is_null() && (bool)_session_quiet(j));
}

V Core::_guard_note(const V& j, const V& action, const V& level) {
  guard.set("last_action", action);
  guard.set("last_action_at", u::now());
  event("Guard " + pstr(action), level, "claude", j["session_id"], j["tab_id"], V((bool)j["private"] || eq(j["reason"], "heat")), j["id"]);
  return V();
}

// One stop request per job. The guard asks a job to save and stop (exit_after_save) and opens a record: the job id, a
// generation (jobs.stop_gen, counted up for every request) and the exact process the coordinator may signal for it at that
// moment (_authority). Both deadlines belong to that one record: SIGTERM GUARD_GRACE_S after the request (mlp.py saves at its
// next step and exits on SIGTERM), SIGKILL GUARD_TERM_GRACE_S after the SIGTERM. A record ends when the process is gone, on
// Resume or when the job is no longer asked to stop; when another process attaches, a new request with a full grace period
// replaces it. Every other process is cooperative only.
V Core::_stop_open(const V& j, const V& prev) {
  long long gen = j["stop_gen"].i() + 1;
  db.update("jobs", "id", j["id"], V::obj({{"stop_gen", gen}}));
  V a = _authority(j);
  V was = prev && prev.has("prev") ? prev["prev"] : V::obj({{"desired", (prev ? prev : j)["desired"].or_("running")}});
  V r = V::obj({{"gen", gen}, {"asked_at", u::now()}, {"stage", "asked"}, {"at", V()}, {"kind", a[0]},
                {"pid", a[1]}, {"started", a[2]}, {"prev", was}});
  _stops.set(j["id"].s(), r);
  return r;
}

// The process this request was made for is verifiably gone.
V Core::_stop_gone(const V& j, const V& r) {
  if (eq(r["kind"], "group")) {       // every member of the group, not just its leader
    V gs = _group_state(j["id"]);
    return V(gs.is_null() || eq(gs, "dead"));
  }
  // (a job that said it exited while its process stays, a notebook kernel, has not stopped: _lingering)
  if (j["exited"] && !_lingering(j)) return V(true);
  return V(eq(eq(r["kind"], "pid") ? u::proc_state(r["pid"], r["started"]) : _liveness(j), "dead"));
}

// Follow up every stop request on every sample, also when the trip has ended meanwhile (a job that has had its SIGTERM is
// followed to the end). `act`: the guard is tripped and this sample is itself bad; only then does a grace period that has run
// out lead to a SIGTERM.
V Core::_stops_tick(const V& act) {
  if (_stops.empty()) return V();
  V all = _stops.copy();      // (records are opened and closed on the way)
  for (auto& p : all.kv()) {
    V jid(p.first), r = p.second;
    V j = job(jid, V(false));
    if (j.is_null() || eq(j["state"], "finished")) { _stops.pop(jid.s()); continue; }
    bool force_now = (bool)r["force_now"];
    bool asked = j["exit_after_save"] && eq(j["desired"], "paused") && j["stop_gen"].i() == r["gen"].i();
    bool same = _authority(j) == V::arr({r["kind"], r["pid"], r["started"]});
    if (_stop_gone(j, r)) {
      _stops.pop(jid.s());
      if (asked && !same && !j["exited"] && eq(_liveness(j), "alive")) _stop_open(j, r);      // another process has attached meanwhile: see below
      else if (force_now && !j["exited"] && eq(j["reason"], "user") && eq(j["desired"], "paused"))
        _land_user_stop(j);       // the user's Stop (or Stop after next save): paused, RAM freed
      else if (any_of(r["stage"], {"term", "kill"}) && !j["exited"]) {
        // it went without a last report: as for any Mac job whose process is gone (check_jobs)
        V ck = j["last_checkpoint_at"];
        str age = ck ? fmt("%lld min ago", (long long)((now() - ck.d()) / 60)) : "never";
        bool owed = j["resume_owed"] && eq(j["desired"], "running");
        _job_update(j, V::obj({{"state", "needs_relaunch"}, {"exited", 1}, {"stop_after_epoch", 0}}),
                    q(j["label"]) + " " + (force_now ? "stopped" : "was force-stopped by the guard") + " (process gone); last checkpoint " +
                        age + ". " + (owed ? "It is relaunched: Resume was pressed meanwhile."
                                      : j["resume_owed"] ? "It is relaunched when memory is free: Resume was pressed meanwhile."
                                                         : "Resume relaunches it."), "warn");
        release_job_leases(jid, "job stopped");
        if (owed) request_resume(jid, "Resume was pressed while it was stopping");
      }
      continue;
    }
    if (!asked) {
      // Resume, or the job is no longer asked to save and stop: the request and both its deadlines are void. Nothing more is sent.
      _stops.pop(jid.s());
      continue;
    }
    if (!same) {
      // Another process attached to the job (or the pid on record changed): the deadlines were the old process's. The job is
      // still asked to stop, so this is a new request, with a full grace period, for the process that is there now.
      _stop_open(j, r);
      continue;
    }
    V stage = r["stage"];
    long long tgrace = force_now ? STOP_TERM_GRACE_S : GUARD_TERM_GRACE_S;
    if (eq(stage, "asked")) {
      long long grace = force_now ? 0 : GUARD_GRACE_S;
      if ((!act && !force_now) || now() - r["asked_at"].d() < grace) continue;      // give it time to save and exit
      if (r["kind"].is_null()) { _stop_coop(j, r, V()); continue; }
      V res = _signal_job(jid, r, V(SIGTERM));
      str what = pstr(res[1]);
      if (res[0]) {
        r.set("stage", "term");
        r.set("at", u::now());
        str kernel = _lingering(j) ? " (it had reported exiting, but its process stayed alive, e.g. a notebook kernel: this ends that "
                                     "process, the kernel)" : "";
        if (force_now)
          event("Sent SIGTERM to " + what + " for " + q(j["label"]) + fmt("; SIGKILL follows in %lld s if still running", tgrace),
                "info", "claude", j["session_id"], j["tab_id"], V((bool)j["private"]), jid);
        else
          _guard_note(j, "force-stopped " + q(j["label"]) + " (no response to the save request): sent SIGTERM to " + what + kernel +
                             fmt("; SIGKILL follows if it is still running in %lld s", tgrace));
      } else _stop_coop(j, r, fmt("still running %lld s after being asked (not force-stopped: ", grace) + what + ")");
    } else if (eq(stage, "term")) {
      if (now() - r["at"].d() < tgrace) continue;
      V res = _signal_job(jid, r, V(SIGKILL));
      str what = pstr(res[1]);
      if (res[0]) {
        r.set("stage", "kill");
        r.set("at", u::now());
        _guard_note(j, "force-stopped " + q(j["label"]) + fmt(" (no response to the save request): still running %lld s "
                                                              "after SIGTERM, sent SIGKILL to ", tgrace) + what);
      } else _stop_coop(j, r, "it is still running (not force-stopped: " + what + ")");
    } else if (eq(stage, "kill") && now() - r["at"].d() >= GUARD_KILL_WAIT_S) {
      _stop_coop(j, r, fmt("it is still running (not force-stopped: it is still there %lld s after SIGKILL)", GUARD_KILL_WAIT_S));
    } else if (eq(stage, "coop") && !r["given_up"] && _nobody_there(j) && now() - r["asked_at"].d() >= COOP_QUIET_S) {
      // Its session was told to stop it and has been quiet for 10 minutes since: the job is "unconfirmed". The guard stops
      // counting it as running (_coop_running), so swap growth can be accepted and the trip can end.
      r.set("given_up", V(true));
      flag("unconfirmed", jid.s() + "|unconfirmed",
           q(j["label"]) + " was asked to stop by the swap/RAM guard, but " +
               (session(j["session_id"], V(false)) ? "its session has gone quiet" : "it has no session that could be told") +
               " and nothing confirmed that it stopped; it may still be running",
           j["session_id"], jid, j["tab_id"], V(0));
    }
  }
  return V();
}

// A user-initiated Stop (request_stop, also from "Stop after next save") has ended the job's process: it is paused (reason
// user, exited) with its RAM and leases free, and Resume relaunches it from its last save. If Cancel was requested meanwhile,
// Cancel wins and finishes the job.
V Core::_land_user_stop(const V& j) {
  _frozen.pop(j["id"].s());
  V id = j["id"];
  if (j["cancel_requested"]) {
    _job_update(j, V::obj({{"state", "finished"}, {"end_reason", "cancelled"}, {"exited", 1}, {"exit_after_save", 0},
                           {"stop_after_epoch", 0}, {"relaunch_wait", 0}, {"relaunch_lease", V()}}),
                q(j["label"]) + " cancelled", "info", "user");
    release_job_leases(id, "job cancelled");
    return V();
  }
  _job_update(j, V::obj({{"state", "paused"}, {"desired", "paused"}, {"reason", "user"}, {"exited", 1}, {"paused_at", u::now()},
                         {"exit_after_save", 0}, {"stop_after_epoch", 0}, {"relaunch_wait", 0}, {"relaunch_lease", V()}}),
              q(j["label"]) + " stopped (RAM freed); Resume relaunches it from its last save.", "info", "user");
  release_job_leases(id, "job stopped");
  return V();
}

// Nothing (more) can be sent for this request: stop waiting on signals. Said once; the record stays (stage coop) so it is not
// said again. why = None: the job's process is neither of the two kinds that may be signalled, so its session is asked to stop it.
V Core::_stop_coop(const V& j, const V& r_, const V& why) {
  V r = r_;
  str id = j["id"].s(), label = pstr(j["label"]);
  r.set("stage", "coop");
  if (_target == j["id"]) _target = V();
  auto tell = [&](const char* reason, const str& text) {
    outbox(j["session_id"], "command", V::obj({{"kind", "stop_job"}, {"job_id", j["id"]}, {"label", j["label"]}, {"reason", reason},
                                               {"stop_gen", r["gen"]}, {"text", text}, {"at", u::now()}}));
  };
  if (r["force_now"]) {
    event("Could not stop '" + label + "' (" + pstr(why.or_(COOP_ONLY)) + "); asked its session to stop it", "warn", "claude",
          j["session_id"], j["tab_id"], V((bool)j["private"]), j["id"]);
    if (why.is_null())
      tell("user", "The user asked to stop '" + label + "' and free its RAM, but the coordinator cannot signal it (" + COOP_ONLY +
                       "). Please stop it yourself and report POST /jobs/" + id + "/state {\"state\": \"paused\", \"exited\": true}.");
    return V();
  }
  if (!why.is_null()) {
    _guard_note(j, "could not stop '" + label + "': " + pstr(why));
    return V();
  }
  _guard_note(j, "can't force-stop '" + label + "': " + COOP_ONLY + "; ask its session to stop it");
  tell("guard", "The swap/RAM guard asked '" + label + fmt("' to save and stop %lld s ago and it is still running. The coordinator "
                                                           "cannot force-stop it (", GUARD_GRACE_S) + COOP_ONLY + "). Please stop it yourself.");
  return V();
}

// The job the guard just asked has no process on record: there is nothing to wait for and nothing that could be signalled, so
// its session is told to stop it at once (not 45 s later). Said once; the record stays (stage coop) until the job has stopped,
// is resumed or the trip ends. unconfirmed: the job had never reported, so request_pause marked it paused by itself; it still
// counts as running until the job or its session says otherwise (_coop_running).
V Core::_stop_tell(const V& j, const V& r_, const V& unconfirmed) {
  V r = r_;
  r.set("stage", "coop");
  r.set("told", V(true));
  r.set("unconfirmed", V((bool)unconfirmed));
  r.set("cmd", outbox(j["session_id"], "command", V::obj({
      {"kind", "stop_job"}, {"job_id", j["id"]}, {"label", j["label"]}, {"reason", "guard"}, {"stop_gen", r["gen"]},
      {"text", "The swap/RAM guard needs the memory " + q(j["label"]) + " holds. The coordinator has no process on record for it "
               "and cannot stop it. Please stop it now (save first if you can) and report "
               "POST /jobs/" + j["id"].s() + "/state {\"state\": \"paused\"}."},
      {"at", u::now()}})));
  return V();
}

// The trip is over. A request whose job has not had a SIGTERM yet is withdrawn, consistently: exit_after_save is cleared and,
// if the guard was all that held the job, it is set back to running. (A job that has had its SIGTERM is followed to the end by
// _stops_tick.)
V Core::_stops_revoke() {
  V all = _stops.copy();
  for (auto& p : all.kv()) {
    V jid(p.first), r = p.second;
    if (any_of(r["stage"], {"term", "kill"})) continue;
    _stops.pop(jid.s());
    V j = job(jid, V(false));
    if (j.is_null() || eq(j["state"], "finished") || j["exited"] || !j["exit_after_save"] || j["stop_gen"].i() != r["gen"].i() || _gone(j))
      continue;
    if (r["told"] && (_delivered(r["cmd"]) || (eq(j["state"], "paused") && j["reported"]))) {
      // Its session has been told to stop it (or has said that it did): it may be gone, and nothing can tell. It is not set
      // running again from here; Resume does that. (A command no heartbeat has fetched yet is withdrawn instead, see below and
      // _superseded.)
      _guard_note(j, "has enough memory again; " + q(j["label"]) + " stays paused (its session was told to stop it): "
                                                                   "Resume starts it again", "info");
      continue;
    }
    if (!eq(r["prev"]["desired"], "paused") && eq(j["reason"], "guard")) {
      _guard_note(j, "no longer needs " + q(j["label"]) + " to stop (memory recovered before it had stopped): it carries on", "info");
      request_resume(jid, "memory recovered");
    } else {
      _job_update(j, V::obj({{"exit_after_save", 0}}));
      _guard_note(j, "no longer needs " + q(j["label"]) + " to exit (memory recovered); it stays paused (" +
                         pstr(reason_words(j["reason"])) + ")", "info");
    }
  }
  return V();
}

V Core::_delivered(const V& outbox_id) {
  V o = outbox_id ? db.one("SELECT delivered_at FROM outbox WHERE id=?", {outbox_id}) : V();
  return V((bool)o["delivered_at"]);
}

// 1: a zombie, 0: not one, -1: no such process (or the process table cannot be read)
static int zombie(int pid) {
  struct kinfo_proc k;
  size_t n = sizeof k;
  int mib[4] = {CTL_KERN, KERN_PROC, KERN_PROC_PID, pid};
  if (sysctl(mib, 4, &k, &n, nullptr, 0) != 0 || n < sizeof k || k.kp_proc.p_pid != pid) return -1;
  return k.kp_proc.p_stat == SZOMB;
}

// THE one place where the coordinator sends a signal. `r` is the stop request (see _stop_open). Everything is read and checked
// again right before the signal, and nothing is sent unless
// - the job is still asked to save and stop, by this very request (same generation),
// - the coordinator has authority over its process (_authority): a process group it started itself for the job, or the pid
//   mlp.py reported about itself,
// - and that is exactly the process the request was made for (same pid, same creation time).
// A group the coordinator started gets the signal as a group; mlp.py's own pid gets it alone, never its group. Never
// signalled: pid <= 1, the coordinator, its parent, its own process group.
// Returns [sent, who was signalled / why not].
V Core::_signal_job(const V& jid, const V& r, const V& sig) {
  auto no = [](const str& why) { return V::arr({V(false), V(why)}); };
  auto failed = [&](int e) { return no(fmt("the signal failed: [Errno %d] %s", e, strerror(e))); };
  V j = job(jid, V(false));
  if (j.is_null() || !eq(j["backend"], "mac") || eq(j["state"], "finished")) return no("it has stopped");
  if (!(j["exit_after_save"] && eq(j["desired"], "paused")) || j["stop_gen"].i() != r["gen"].i()) return no("it is no longer asked to stop");
  V a = _authority(j);
  V kind = a[0], pid = a[1], started = a[2];
  if (kind.is_null()) return no(COOP_ONLY);
  if (kind != r["kind"] || pid != r["pid"] || started != r["started"]) return no("another process has taken the job over");
  if (pid.i() <= 1 || pid.i() > INT_MAX || pid.i() == getpid() || pid.i() == getppid() || pid.i() == getpgrp())
    return no("that is the coordinator itself, its parent or its own process group");
  if (started.is_null()) return no("no start time was recorded for its process, so it cannot be verified");
  const int p = (int)pid.i();
  _throttle_release(jid);       // (a process stopped for the fan limit would not act on the signal)
  bool was_frozen = _frozen.has(jid.s());
  if (eq(kind, "group")) {
    V g = groups.get(jid.s());
    bool own = !g.is_null() && !g["child"].is_null();
    if (g.is_null() || g["pgid"] != pid || (own && !g["child"]["returncode"].is_null())) return no("its process group is no longer tracked");
    bool there = eq(u::proc_state(pid, started), "alive");
    if (!there && own) {
      int z = zombie(p);
      if (z < 0) return no(fmt("the signal failed: process PID not found (pid=%d)", p));
      there = z == 1;
    }
    if (!there) return no(fmt("pid %d is not the process the coordinator started", p));
    V left = u::group_members(pid);     // the leader is still alive (or our own unreaped child)
    if (!left || left.contains(V((int)getpid()))) return no("its process group has no process left");
    if (killpg(p, (int)sig.i()) != 0) return failed(errno);
    if (was_frozen && sig.i() == SIGTERM) _unfreeze_job(jid);       // SIGTERM then SIGCONT so the process runs its TERM handler
    return V::arr({V(true), "its process group"});
  }
  if (!eq(kind, "pid")) return no(COOP_ONLY);
  if (j["exited"] && !_lingering(j)) return no("it has stopped");
  V current = u::proc_started(pid);
  if (current.is_null() || !(std::fabs(current.d() - started.d()) <= PID_START_TOLERANCE_S))
    return no(fmt("pid %d now belongs to another process", p));
  if (kill(p, (int)sig.i()) != 0) return failed(errno);       // only that process, never its group
  if (was_frozen && sig.i() == SIGTERM) _unfreeze_job(jid);
  return V::arr({V(true), "its process"});
}
