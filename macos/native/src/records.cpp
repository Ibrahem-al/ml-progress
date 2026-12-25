// Settings, events, sessions, tabs, records, anomaly flags and metric series.
#include "core.h"
#include "sys.h"
#include <algorithm>
#include <optional>
#include <sqlite3.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <unistd.h>

using u::now, u::text, u::src, u::fnum, u::as_list, u::scalar;

// The same rows as the original's "x IN (SELECT id FROM ... WHERE public)", as lookups by primary key: the lists of all
// public sessions, tabs and jobs were made again for every statement (10 ms each with 15,000 jobs, for every loss value
// that came in and three times per series of a snapshot).
#define PUB_S(x) "(COALESCE(" x ",'')='' OR EXISTS (SELECT 1 FROM sessions s WHERE s.id=" x " AND COALESCE(s.private,0)=0))"
#define PUB_T(x) "(COALESCE(" x ",'')='' OR EXISTS (SELECT 1 FROM tabs t WHERE t.id=" x " AND COALESCE(t.private,0)=0 AND " PUB_S("t.session_id") "))"
#define PUB_J(x) "(COALESCE(" x ",'')='' OR EXISTS (SELECT 1 FROM jobs j WHERE j.id=" x " AND COALESCE(j.private,0)=0 AND " \
                 PUB_S("j.session_id") " AND " PUB_T("j.tab_id") "))"
const char* const Core::PUBLIC_ROW = "(COALESCE(m.private,0)=0 AND " PUB_S("m.session_id") " AND " PUB_T("m.tab_id") " AND " PUB_J("m.job_id") ")";

static const char* const REMOVED[][2] = {
    {"publish_auto_minutes", "timed auto-publish was removed: publishing is manual, a snapshot is sent only when Publish is pressed (POST /publish)"}};
struct IntSetting { const char* k; int lo, hi; };          // hi < 0: no upper bound
static constexpr IntSetting INT_SETTINGS[] = {{"fan_max_rpm", 1500, 7000}, {"max_cpu_cores", 0, -1}, {"max_mac_jobs", 0, -1},
                                              {"mac_gpu_slots", 0, -1}, {"cpu_cap_pct", 0, 95}, {"gpu_cap_pct", 0, 95}};

static V default_settings() {
  static const int reserve = [] { uint64_t b = 0; size_t n = sizeof b; return sysctlbyname("hw.memsize", &b, &n, nullptr, 0) || !b ? 8 : u::ram_reserve_gb((double)b); }();
  return V::obj({
      {"backends", V::obj({{"mac", true}, {"colab", true}, {"kaggle", true}})},
      {"ram_headroom_gb", reserve},
      {"guard_mode", "growth"},            // growth | strict
      {"swap_growth_mb", 64},
      {"pause_cloud_on_sleep", false},
      {"keep_warm_minutes", 20},
      {"stall_steps", 500},
      {"public_site_url", ""},
      {"wake_grace_s", 180},
      {"mac_gpu_slots", 1},                // Mac GPU jobs at once (0 = none)
      {"fan_limit", "full"},               // quiet | balanced | full (no limit) | custom (fan_max_rpm)
      {"fan_max_rpm", 3000},
      {"max_cpu_cores", 0},                // caps on what Mac leases may add up to; 0 = no cap
      {"max_ram_gb", 0},
      {"max_mac_jobs", 0},
      {"cpu_cap_pct", 0},                  // 0 = off, or 10..95
      {"gpu_cap_pct", 0},
      {"throttle_agent_children", true},
      {"throttle_agent_duty", false},
      // records from before the visibility boundary are withheld from the public snapshot until the user says otherwise
      {"publish_unmarked", false},
  });
}
static const char* tname(const V& v) {
  static const char* const N[] = {"NoneType", "bool", "int", "float", "str", "list", "dict"};
  return N[v.t];
}
static void hashable(const V& v) { if (v.is_arr() || v.is_obj()) throw BadInput{str("unhashable type: '") + tname(v) + "'"}; }
static bool one_of(const V& v, std::initializer_list<const char*> l) {
  if (v.is_str()) for (auto x : l) if (v.s() == x) return true;
  return false;
}
static long long to_int(const V& v) { return v.is_str() ? (long long)fnum(v, 0).near() : (long long)v.near(); }       // int(x) of a stored value
// A line between old and new rows as it is stored (the first new id, by either version) -> the last old id. Exact, and never one too low: what is old stays on the Mac.
static int64_t last_before(const V& v) {
  constexpr double TOP = 9223372036854775808.0;                      // (2^63: what comes after the highest id)
  V x = v.is_str() ? fnum(v, 0) : v;
  if (x.is_dbl()) return x.d() >= TOP ? INT64_MAX : x.d() <= -TOP ? INT64_MIN : (int64_t)x.d() - 1;
  return x.i() == INT64_MIN ? INT64_MAX : x.i() - 1;                 // (the lowest number there is: no line, but one that ran over)
}
static V round2(const V& v) { return v.is_dbl() ? V(round_nd(v.d(), 2)) : v; }
static V clamp_priority(const V& f) { double p = f.d(); return V(p >= 3 ? 3 : p < 2 ? 1 : 2); }                 // min(3, max(1, int(f)))
static double num(const V& v) { return v.d(); }            // (x or 0)

Core::Core(DB& db_, DB& rdb_) : db(db_), rdb(rdb_) {
  rdb.reading = [this](bool begun) { _look_for_others(begun); };
  // A fresh coordinator may reattach to its own workers. A copied database used for tests or recovery
  // never inherits authority over the originals.
  struct stat st;
  if (stat(db.path.c_str(), &st)) throw std::runtime_error("cannot stat " + db.path);
  _process_db = V(fmt("%lld-%llu", (long long)st.st_dev, (unsigned long long)st.st_ino));
  started_at = now();
  relay_dirty = V::obj();
  mac_awake = V(true);
  _asleep_mono = V(u::mono());
  last_wake_at = db.kv_get("last_wake_at", 0).or_(0);
  mac = sys::sample();
  mac_history = V::arr();
  guard = V::obj({{"mode", "growth"}, {"status", "ok"}, {"reason", ""}, {"swap_baseline_mb", V()}, {"headroom_gb", 8},
                  {"free_gb", V()}, {"last_action", ""}, {"last_action_at", V()}});
  _guard_asked = V::obj();
  _stops = V::obj();
  _wrapper_exits = V::obj();
  // In-memory signal authority is rebuilt on startup only after verifying the saved process identity
  // against the OS (_adopt_running_jobs).
  groups = V::obj();
  _self_pids = V::obj();
  _owed = V(true);
  _relaunch_why = V::obj();
  _relaunching = V(false);
  _housekept_at = V(0);
  _guard_bad = V(0);
  _guard_good = V(0);
  _guard_ram = V(false);
  guard_trip_samples = V(2);
  guard_clear_samples = V(3);
  guard_clear_margin_gb = V(1.0);
  pending_kaggle = V::obj();
  _rss = V::obj();
  _drain_seen = V::obj();
  _drains_ok = V(0);
  _metric_seen = V(0);
  secrets = V::obj();
  _flag_last = V::obj();
  publish = db.kv_get("publish_status").or_(V::obj({{"last_at", V()}, {"last_ok", V()}, {"last_error", ""}, {"last_hash", ""}}));
  char hn[256] = "";
  gethostname(hn, sizeof hn - 1);
  hostname = hn;
  for (auto& r : REMOVED)          // a value saved by an older version must not linger
    if (!db.one("SELECT value FROM settings WHERE key=?", {r[0]}).is_null()) {
      db.x("DELETE FROM settings WHERE key=?", {r[0]});
      u::log("INFO", str("removed the stored setting ") + r[0] + " (" + r[1] + ")");
    }
  auto after = [](const V& top) { return top.i() < INT64_MAX ? V((long long)top.i() + 1) : V(9223372036854775808.0); };
  // Events with a lower id were written before events carried a job id. Set once, from the data. See public_snapshot.
  if (db.kv_get("legacy_events_before").is_null()) {
    V first = db.one("SELECT MIN(id) AS a, (SELECT MAX(id) FROM events) AS z FROM events WHERE job_id IS NOT NULL");
    db.kv_set("legacy_events_before", !first["a"].is_null() ? first["a"] : after(first["z"]));
  }
  // (the first of them can have the lowest id there is. Nothing is below that: the line is drawn one higher, which is the same for every event without a job. Otherwise this number is a line that ran over)
  V lowest = (long long)INT64_MIN;
  bool all_new = db.kv_get("legacy_events_before") == lowest && !db.one("SELECT id FROM events WHERE id=? AND job_id IS NOT NULL", {lowest}).is_null();
  if (all_new) db.kv_set("legacy_events_before", (long long)INT64_MIN + 1);
  legacy_events = last_before(db.kv_get("legacy_events_before", 0));
  // The same line as a time, for records without such an id (panels, baselines, flags): when the first
  // record that names its owner was written; if there is none yet, everything there is now is older.
  if (db.kv_get("legacy_rows_before").is_null()) {
    V low;
    for (const V& t : {db.one("SELECT MIN(created_at) AS t FROM events WHERE id > ? OR ?", {(long long)legacy_events, all_new ? 1 : 0})["t"],
                       db.one("SELECT MIN(created_at) AS t FROM baselines WHERE COALESCE(session_id,'') != ''")["t"],
                       db.one("SELECT MIN(updated_at) AS t FROM panels WHERE COALESCE(session_id,'') != ''")["t"]})
      if (t && (!low || lt(t, low))) low = t;
    db.kv_set("legacy_rows_before", low.or_(now()));
  }
  legacy_rows_before = db.kv_get("legacy_rows_before", 0).or_(0);
  // Metric rows below the first line may have lost their owner and "private" on the way in; events below the
  // second may quote a private capacity report. Both are drawn once, at what is there when this version first starts.
  auto next_id = [&](const char* table) { return after(db.one(str("SELECT MAX(id) AS m FROM ") + table)["m"]); };
  if (db.kv_get("legacy_metrics_before").is_null()) db.kv_set("legacy_metrics_before", next_id("metrics"));
  if (db.kv_get("quoted_events_before").is_null()) db.kv_set("quoted_events_before", next_id("events"));
  legacy_metrics = last_before(db.kv_get("legacy_metrics_before", 0));
  quoted_events = last_before(db.kv_get("quoted_events_before", 0));
  // The visibility boundary: health, plan, facts, recaps and metrics from before it were written by a version that
  // could drop the "private" of their envelope. Withheld from the public snapshot unless publish_unmarked.
  if (!db.kv_get("visibility_boundary").is_obj()) {
    V at = now(), m = next_id("metrics"), r = next_id("recaps");
    db.kv_set("visibility_boundary", V::obj({{"at", at}, {"metrics", m}, {"recaps", r}}));
  }
  V vb = db.kv_get("visibility_boundary");
  boundary = V::obj({{"at", fnum(vb["at"], 0).or_(0)}, {"metrics", V((long long)last_before(vb["metrics"]))},
                     {"recaps", V((long long)last_before(vb["recaps"]))}});
  children = V::obj();
  _doc_step = V::obj();
  // the fans' own minimum speed, kept in kv so that a custom limit can be checked before the first reading
  fan_min = fnum(db.kv_get("fan_min_rpm"));
  heat = V::obj({{"limit_rpm", fan_limit_rpm()}, {"status", "ok"}, {"level", 0}, {"since", V()}, {"action", ""}});
  _heat = V::obj({{"above", V()}, {"below", V()}, {"atlimit", V()}, {"stepped", 0}, {"level5", V()}, {"paused_at", 0},
                  {"resumed", 0}, {"nodata", V()}, {"suspended", false}, {"paused", V()}});
  _throttled = V::obj();
  _stopped_now = V::obj();
  heat_live = V(false);
  _lease_local = V::obj();
  cpu_cap = V::obj({{"limit_pct", V(to_int(settings()["cpu_cap_pct"]))}, {"active", false}, {"duty", 1.0}, {"total_pct", 0.0},
                    {"controlled_pct", 0.0}, {"uncontrolled_pct", 0.0}, {"unreachable", false}, {"action", ""},
                    {"tier3_bg", 0}, {"tier3_sliced", 0}});
  _cpu_cap = V::obj({{"last_over", 0.0}, {"last_up", 0.0}});
  gpu_cap = V::obj({{"limit_pct", V(to_int(settings()["gpu_cap_pct"]))}, {"active", false}, {"duty", 1.0}, {"total_pct", V()},
                    {"average_pct", V()}, {"unreachable", false}, {"jobs", 0}, {"slowed_jobs", 0}, {"action", ""}});
  _gpu_jobs = V::obj();
  _gpu_samples = V::arr();
  _frozen = V::obj();
  _tier3 = V::obj();
  _tier3_seen = V::obj();
  _desc_scan_at = V(0.0);
  _adopt_running_jobs();
}

V Core::drains_ok() { return _drains_ok; }
void Core::set_drains_ok(const V& n) {
  _drains_ok = n;
  if (!n) _drain_seen = V::obj();          // the count starts again: so does the evidence for every job
}
V Core::_guard_target() {
  if (_target.is_null()) return V();
  V r = _stops[ks(_target)];
  return r ? V::arr({_target, r["asked_at"]}) : V();
}
void Core::set__guard_target(const V& v) {
  V id = v[0], at = v[1];
  _target = id;
  if (v && _stops.has(ks(id))) { V r = _stops[ks(id)]; r.set("asked_at", at); }
}

// ------------------------------------------------------------------ helpers
V Core::changed() { dirty = true; return V(); }

V Core::settings() {
  if (_settings.is_null()) {
    V s = default_settings();
    db.each("SELECT key, value FROM settings", {}, [&](V& r) {
      const str& k = r["key"].s();
      if (k == "backends" && r["value"].is_obj()) { V b = s["backends"]; b.update(r["value"]); }
      else if (s.has(k)) s.set(k, r["value"]);
      return true;
    });
    _settings = s;
  }
  return _settings;
}

static size_t space_at(const str& s, size_t i) {            // bytes of the whitespace character at s[i] (Python's \s), or 0
  unsigned char c = s[i], d = i + 1 < s.size() ? s[i + 1] : 0, e = i + 2 < s.size() ? s[i + 2] : 0;
  if (c == ' ' || (c >= 9 && c <= 13) || (c >= 0x1c && c <= 0x1f)) return 1;
  if (c == 0xC2 && (d == 0x85 || d == 0xA0)) return 2;
  if ((c == 0xE1 && d == 0x9A && e == 0x80) || (c == 0xE3 && d == 0x80 && e == 0x80) || (c == 0xE2 && d == 0x81 && e == 0x9F) ||
      (c == 0xE2 && d == 0x80 && ((e >= 0x80 && e <= 0x8A) || e == 0xA8 || e == 0xA9 || e == 0xAF))) return 3;
  return 0;
}
static str ustrip(str s) {                                  // str.strip()
  size_t a = 0;
  while (a < s.size() && space_at(s, a)) a += space_at(s, a);
  s.erase(0, a);
  for (size_t n = 1; n <= 3 && n <= s.size(); n++) if (space_at(s, s.size() - n) == n) { s.resize(s.size() - n); n = 0; }
  return s;
}
static bool https_url(const str& v) {                       // https://[^\s/?#@]+(?:/[^\s?#]*)?$   (any case)
  if (lower(v.substr(0, 8)) != "https://") return false;
  bool path = false;
  for (size_t i = 8; i < v.size(); i++) {
    char c = v[i];
    if (c == '?' || c == '#' || space_at(v, i) || (!path && c == '@')) return false;
    if (c == '/' && !path) { if (i == 8) return false; path = true; }
  }
  return v.size() > 8;
}

// All or nothing: the whole patch is validated first, then written in one transaction, and only then does the cache change.
V Core::update_settings(const V& patch) {
  if (!patch.is_obj()) throw ApiError{400, "settings must be an object"};
  V cur = settings(), defaults = default_settings(), fresh = V::obj();
  for (auto& p : patch.kv())
    for (auto& r : REMOVED) if (p.first.s() == r[0]) throw ApiError{400, str(r[0]) + ": " + r[1]};
  for (auto& p : patch.kv()) {
    const str& k = p.first.s();
    V v = p.second;
    if (!defaults.has(k)) continue;
    const IntSetting* is = nullptr;
    for (auto& x : INT_SETTINGS) if (k == x.k) is = &x;
    if (k == "backends") {
      if (!v.is_obj()) continue;
      V b = cur["backends"].copy();
      for (auto& x : v.kv()) if (one_of(V(x.first), {"mac", "colab", "kaggle"})) b.set(x.first, V(bool(x.second)));
      v = b;
    } else if (k == "guard_mode") {
      if (!one_of(v, {"growth", "strict"})) throw ApiError{400, "guard_mode must be growth or strict"};
    } else if (k == "pause_cloud_on_sleep" || k == "throttle_agent_children" || k == "throttle_agent_duty") {
      v = V(bool(v));
    } else if (k == "publish_unmarked") {
      if (!v.is_bool()) throw ApiError{400, "publish_unmarked must be true or false"};   // (never guessed: it decides what is published)
    } else if (k == "fan_limit") {
      if (!one_of(v, {"quiet", "balanced", "full", "custom"})) throw ApiError{400, "fan_limit must be quiet, balanced, full or custom"};
    } else if (is) {
      V f = v.is_bool() ? V() : fnum(v);
      if (f.is_null() || f.d() != std::trunc(f.d()) || f.d() < is->lo || (is->hi >= 0 && f.d() > is->hi))
        throw ApiError{400, k + " must be a whole number " + (is->hi >= 0 ? fmt("from %d to %d", is->lo, is->hi) : fmt("of %d or more", is->lo))};
      if ((k == "cpu_cap_pct" || k == "gpu_cap_pct") && f.d() > 0 && f.d() < 10)
        throw ApiError{400, k + " must be 0 (off) or a whole number from 10 to 95"};
      v = f.d() < 9e18 ? V((long long)f.d()) : f;
    } else if (k == "public_site_url") {
      str s = v ? ustrip(pstr(v)) : str();
      while (!s.empty() && s.back() == '/') s.pop_back();
      // the publish token is sent to this address: https only, so it never travels in clear
      if (!s.empty() && !https_url(s)) throw ApiError{400, "public_site_url must be an https:// address (or empty)"};
      v = V(s);
    } else if (defaults[k].is_num()) {
      v = fnum(v);
      if (v.is_null() || v.d() < 0) throw ApiError{400, k + " must be a non-negative number"};
    }
    fresh.set(p.first, v);
  }
  if (!fresh) return cur;
  V s = cur.copy();
  s.update(fresh);
  V rpm = s["fan_max_rpm"];
  bool custom = s["fan_limit"].s() == "custom";
  if (custom && !(rpm.is_num() && rpm.d() >= INT_SETTINGS[0].lo && rpm.d() <= INT_SETTINGS[0].hi))
    throw ApiError{400, fmt("fan_limit custom needs fan_max_rpm, a whole number from %d to %d", INT_SETTINGS[0].lo, INT_SETTINGS[0].hi)};
  if (custom && fan_min && (fresh.has("fan_limit") || fresh.has("fan_max_rpm")) && rpm.d() < fan_min.d() + HEAT_LIMIT_OVER_MIN_RPM) {
    // (the fans never spin slower than their minimum: under a limit this close to it they would count as "over" or
    // "not quiet yet" for good, and jobs would stay slowed or paused)
    long long low = (long long)(fan_min.d() + HEAT_LIMIT_OVER_MIN_RPM);
    throw ApiError{400, fmt("fan_max_rpm %lld is too low: this Mac's fans never spin slower than %lld RPM, and a limit "
                            "under %lld RPM (their minimum + %lld) could never be met, so jobs would stay slowed or "
                            "paused. Choose %lld or more", (long long)rpm.d(), (long long)fan_min.d(), low, HEAT_LIMIT_OVER_MIN_RPM, low)};
  }
  {
    Tx tx(db);
    for (auto& p : fresh.kv()) db.insert("settings", V::obj({{"key", V(p.first)}, {"value", p.second}}), true);
    tx.commit();
  }
  _settings = s;
  if (fresh.has("pause_cloud_on_sleep") || fresh.has("keep_warm_minutes"))
    for (auto& j : active_jobs(V(true))) sadd(relay_dirty, j["id"]);
  // (the fan limit and the caps are local matters: their line never reaches the public site)
  std::vector<str> names[2];
  for (auto& p : fresh.kv()) names[in_set(LOCAL_SETTINGS, p.first.s())].push_back(p.first.s());
  for (int local = 0; local < 2; local++) if (!names[local].empty()) {
    std::sort(names[local].begin(), names[local].end());
    event("Settings changed: " + join(names[local], ", "), "info", "user", V(), V(), V(local == 1));
  }
  if (!names[1].empty()) {
    heat.set("limit_rpm", fan_limit_rpm());
    cpu_cap.set("limit_pct", V(to_int(s["cpu_cap_pct"])));
    if (gpu_cap["limit_pct"] != s["gpu_cap_pct"]) {
      gpu_cap.set("limit_pct", s["gpu_cap_pct"]);
      _reset_gpu_cap();
    }
    schedule();            // a cap that went up lets a queued lease in; one that went down refuses what can never fit
  }
  changed();
  return s;
}

// True if a record belongs to a private session, tab or job: it must stay off the public site even though
// the record itself was not flagged private.
V Core::_private_owner(const V& session_id, const V& tab_id, const V& job_id) {
  hashable(session_id); hashable(tab_id);
  std::vector<V> sids{session_id}, tids{tab_id};
  auto add = [](std::vector<V>& l, const V& x) { if (x && std::find(l.begin(), l.end(), x) == l.end()) l.push_back(x); };
  if (job_id) {            // a job is also private through its tab or session (a report may carry only job_id)
    V j = db.one("SELECT session_id, tab_id, private FROM jobs WHERE id=?", {job_id});
    if (j["private"]) return true;
    add(sids, j["session_id"]);
    add(tids, j["tab_id"]);
  }
  for (auto& tid : tids) if (tid) {
    V t = db.one("SELECT session_id, private FROM tabs WHERE id=?", {tid});
    if (t["private"]) return true;
    add(sids, t["session_id"]);
  }
  for (auto& s : sids) if (s && !db.one("SELECT 1 AS x FROM sessions WHERE id=? AND private=1", {s}).is_null()) return true;
  return false;
}

// job_id: the job this event is about, so the event stays private with it. inputs_from: the line quotes numbers
// computed from metric rows, the lowest id among them (see METRIC_RULES).
V Core::event(const V& msg, const V& level, const V& source, const V& session_id, const V& tab_id, const V& private_, const V& job_id, const V& inputs_from) {
  bool priv = private_ || _private_owner(session_id, tab_id, job_id);
  db.insert("events", V::obj({{"session_id", session_id}, {"tab_id", tab_id}, {"job_id", job_id}, {"msg", text(msg, 2000)},
                              {"level", one_of(level, {"info", "warn", "error"}) ? level : V("info")}, {"source", src(source)},
                              {"private", priv}, {"created_at", now()}, {"inputs_from", inputs_from}}));
  return changed();
}

// -> the id of the outbox row, or None when there is no session to tell.
V Core::outbox(const V& session_id, const V& kind, const V& payload) {
  if (!session_id) return V();
  return V((long long)db.insert("outbox", V::obj({{"session_id", session_id}, {"kind", kind}, {"payload", payload}, {"created_at", now()}})));
}

static V must_have(DB& db, const char* table, const char* what, const V& id, const V& must) {
  V r = db.one(str("SELECT * FROM ") + table + " WHERE id=?", {id});
  if (r.is_null() && must) throw ApiError{404, str("unknown ") + what + " " + pstr(id)};
  return r;
}
V Core::session(const V& sid, const V& must) { return must_have(db, "sessions", "session", sid, must); }
V Core::tab(const V& tid, const V& must) { return must_have(db, "tabs", "tab", tid, must); }
V Core::job(const V& jid, const V& must) { return must_have(db, "jobs", "job", jid, must); }

// Jobs that are not finished. An archived orphan (lifecycle) is not active: it is left out of everything that
// acts on jobs unless include_archived is set.
V Core::active_jobs(const V& cloud, const V& backend, const V& include_archived) {
  V rows = V::arr();
  db.each(str("SELECT * FROM jobs WHERE state != 'finished'") + (include_archived ? "" : " AND archived_at IS NULL") + " ORDER BY created_at", {}, [&](V& r) {
    const str& b = r["backend"].s();
    bool keep = !cloud.is_bool() || (cloud ? b == "colab" || b == "kaggle" : b == "mac");
    if (keep && (!backend || r["backend"] == backend)) rows.push(r);
    return true;
  });
  return rows;
}

// ------------------------------------------------------------------ sessions
V Core::register_session(const V& b) {
  V sid = u::new_id("s"), pr = clamp_priority(fnum(b["priority"], 2));
  db.insert("sessions", V::obj({{"id", sid}, {"name", text(b["name"].or_("Claude session"), 200)}, {"task", text(b["task"], 1000)},
                                {"priority", pr}, {"cwd", b["cwd"]}, {"status", "active"}, {"created_at", now()}, {"last_heartbeat", now()},
                                {"source", src(b["source"])}, {"private", bool(b["private"])}}));
  event("Session '" + text(b["name"].or_(sid), 200).s() + "' joined: " + text(b["task"], 1000).s(), "info", "claude", sid);
  return V::obj({{"session_id", sid}});
}

static const char* out_key(const V& kind, const char* def) {
  static const char* const K[][2] = {{"command", "commands"}, {"note", "notes"}, {"job_change", "job_changes"}, {"flag", "flags"}, {"lease_change", "lease_changes"}};
  for (auto& k : K) if (kind.s() == k[0]) return k[1];
  return def;
}
static void deliver(V& out, const char* key, const V& payload) { V l = out[key]; l.push(payload); }
static const char* const UNDELIVERED = "SELECT * FROM outbox WHERE session_id=? AND delivered_at IS NULL ORDER BY id";
static const char* const DELIVERED = "UPDATE outbox SET delivered_at=? WHERE session_id=? AND delivered_at IS NULL AND id<=?";

V Core::heartbeat(const V& sid, const V& b) {
  V s = session(sid);
  V fields = V::obj({{"last_heartbeat", now()}});
  if (s["status"].s() != "active") {
    fields.set("status", "active");
    fields.set("ended_at", V());
    if (s["status"].s() == "stale") event("Session '" + pstr(s["name"]) + "' is back", "info", "claude", sid);
  }
  if (!b["holding"].is_null()) fields.set("holding", text(b["holding"], 300));
  // the heartbeat itself is recorded first: nothing in the optional payload below may cost the session its leases
  db.update("sessions", "id", sid, fields);
  V caps = b["capacity"];
  if (caps.is_obj()) caps = V::arr({caps});
  for (auto& c : caps) {
    str why;
    try {
      if (!c.is_obj()) throw ApiError{400, "capacity entry must be an object"};
      V e = c.copy();
      e.set("session_id", sid);
      set_capacity(e);
      continue;
    } catch (const ApiError& e) { why = e.msg; }
    catch (const BadInput&) { why = "TypeError"; }
    catch (const std::exception&) { why = "Exception"; }
    // field names only, never the values: a malformed entry can hold anything, also a credential
    str names = str("none (a ") + tname(c) + ")";
    if (c.is_obj()) {
      V l = V::arr();
      for (auto& p : c.kv()) l.push(V(usub(p.first.s(), 0, 40)));
      std::sort(l.mut().begin(), l.mut().end(), lt);
      if (l.size() > 20) l.mut().resize(20);
      names = prepr(l);
    }
    u::log("WARNING", "heartbeat of " + pstr(sid) + ": capacity entry skipped (" + why + "); fields: " + names);
  }
  auto cap = [](const V& c) { return V::obj({{"limit_pct", c["limit_pct"]}, {"active", c["active"]}, {"duty", round2(c["duty"])}}); };
  V out = V::obj({{"ok", true}, {"server_time", now()}, {"commands", V::arr()}, {"notes", V::arr()}, {"job_changes", V::arr()},
                  {"flags", V::arr()}, {"lease_changes", V::arr()}, {"settings", public_settings_for_sessions()},
                  // so a session sees a trip (and its end) without reading the whole state
                  {"guard", V::obj({{"status", guard["status"]}, {"reason", guard["reason"]}})},
                  {"heat", V::obj({{"status", heat["status"]}, {"level", heat["level"]}})},
                  {"cpu_cap", cap(cpu_cap)}, {"gpu_cap", cap(gpu_cap)}});
  V rows = db.q(UNDELIVERED, {sid});
  if (b["keepalive"]) {
    // Background loops (`mlp run` and the like) keep the session alive without consuming user notes
    // or commands meant for the agent chat.
    int unread_notes = 0, unread_cmds = 0;
    for (auto& r : rows) {
      const str& kind = r["kind"].s();
      if (kind == "note") unread_notes++;
      else if (kind == "command" && !_superseded(r["payload"])) unread_cmds++;
      else if (kind == "job_change" || kind == "lease_change") deliver(out, out_key(r["kind"], ""), r["payload"]);
    }
    out.set("unread_notes", unread_notes);
    out.set("unread_commands", unread_cmds);
  } else {
    // A reminder is advisory, never a control command or a note from the user. Helpers that merely keep a session
    // alive must not consume it.
    V missing = db.q("SELECT id AS job_id, label FROM jobs WHERE session_id=? "
                     "AND archived_at IS NULL AND state IN ('running','resuming') "
                     "AND COALESCE(explanation,'')='' ORDER BY created_at DESC LIMIT 10", {sid});
    if (missing) out.set("explanation_requests", missing);
    for (auto& r : rows) {
      if (r["kind"].s() == "command" && _superseded(r["payload"])) continue;    // (marked delivered below, like the rest: it is never sent)
      deliver(out, out_key(r["kind"], "commands"), r["payload"]);
    }
    if (rows) db.x(DELIVERED, {now(), sid, rows.at(rows.size() - 1)["id"]});
  }
  changed();
  return out;
}

// Read undelivered outbox messages for session `sid`. peek leaves them unread.
V Core::inbox(const V& sid, const V& peek) {
  session(sid);
  V out = V::obj({{"ok", true}, {"session_id", sid}, {"peek", bool(peek)}, {"commands", V::arr()}, {"notes", V::arr()},
                  {"job_changes", V::arr()}, {"flags", V::arr()}, {"lease_changes", V::arr()}});
  V rows = db.q(UNDELIVERED, {sid});
  for (auto& r : rows) {
    if (r["kind"].s() == "command" && _superseded(r["payload"])) continue;
    deliver(out, out_key(r["kind"], "commands"), r["payload"]);
  }
  if (!peek && rows) {
    db.x(DELIVERED, {now(), sid, rows.at(rows.size() - 1)["id"]});
    changed();
  }
  return out;
}

// A `relaunch` or `stop_job` command that waited in the outbox while things moved on is not delivered: the job was
// paused, cancelled or resumed again since, or it is no longer asked to stop.
V Core::_superseded(const V& c) {
  if (!one_of(c["kind"], {"relaunch", "stop_job"}) || !c["job_id"]) return false;
  V j = job(c["job_id"], false);
  if (j.is_null() || j["state"].s() == "finished" || j["archived_at"]) return true;      // (an archived job is started by nothing)
  if (c["kind"].s() == "relaunch") {
    if (j["state"].s() != "needs_relaunch" || j["desired"].s() != "running") return true;
    return !c["launch_gen"].is_null() && to_int(c["launch_gen"]) < to_int(j["launch_gen"]);
  }
  if (c["reason"].s() == "heat")           // asked to pause for the fan limit (no save-and-exit, no generation)
    return bool(j["exited"]) || j["desired"].s() != "paused" || j["reason"].s() != "heat";
  if (j["exited"] || !(j["exit_after_save"] && j["desired"].s() == "paused")) return true;
  return !c["stop_gen"].is_null() && to_int(c["stop_gen"]) != to_int(j["stop_gen"]);
}

V Core::public_settings_for_sessions() {
  V s = settings(), o = V::obj();
  for (auto k : {"backends", "ram_headroom_gb", "guard_mode", "pause_cloud_on_sleep", "keep_warm_minutes", "max_cpu_cores", "max_ram_gb",
                 "max_mac_jobs", "mac_gpu_slots"}) o.set(k, s[k]);
  return o;
}

V Core::end_session(const V& sid) {
  V s = session(sid);
  int kept = 0;
  for (auto& l : db.q("SELECT * FROM leases WHERE session_id=? AND status IN ('granted','queued')", {sid})) {
    if (_lease_job_alive(l)) {
      // the job runs on: its lease stays until the job exits or goes quiet (reap). The line below may be
      // published: it counts publishable leases only.
      kept += l["private"] || _private_owner(V(), V(), l["job_id"]) ? 0 : 1;
    } else release_lease(l["id"], "session ended");
  }
  db.update("sessions", "id", sid, V::obj({{"status", "ended"}, {"ended_at", now()}}));
  event("Session '" + pstr(s["name"]) + "' finished" + (kept ? fmt("; %d lease(s) stay with jobs that are still running", kept) : str()), "info", "claude", sid);
  return V::obj({{"ok", true}});
}

V Core::set_priority(const V& sid, const V& pr_) {
  V s = session(sid);
  V pr = clamp_priority(fnum(pr_, 2));
  db.update("sessions", "id", sid, V::obj({{"priority", pr}}));
  outbox(sid, "command", V::obj({{"kind", "set_priority"}, {"value", pr}, {"at", now()}}));
  event("Priority of '" + pstr(s["name"]) + "' set to " + pstr(pr), "info", "user", sid);
  schedule();
  return V::obj({{"ok", true}, {"priority", pr}});
}

V Core::add_note(const V& sid, const V& text_) {
  V s = session(sid);
  str t = text_ ? ustrip(pstr(text_)) : str();
  if (t.empty()) throw ApiError{400, "empty note"};
  outbox(sid, "note", V::obj({{"text", usub(t, 0, 4000)}, {"source", "user"}, {"at", now()}}));
  event("You sent a note to '" + pstr(s["name"]) + "'", "info", "user", sid);
  return V::obj({{"ok", true}});
}

V Core::add_command(const V& sid, const V& b) {
  session(sid);
  V kind = b["kind"], jid = b["job_id"];
  if (!one_of(kind, {"pause", "resume", "stop_after_epoch", "stop_after_save", "cancel", "set_priority"})) throw ApiError{400, "unknown command kind"};
  const str& k = kind.s();
  if (k == "set_priority") return set_priority(sid, b["value"]);
  if (jid) {
    if (job(jid)["session_id"] != sid) throw ApiError{400, "job " + pstr(jid) + " does not belong to session " + pstr(sid)};
    if (k == "pause") return request_pause(jid, "user");
    if (k == "resume") return request_resume(jid);
    if (k == "cancel") return cancel(jid);
    return stop_after_epoch(jid);
  }
  if (k == "pause") return pause_session(sid);
  if (k == "resume") return resume_session(sid);
  outbox(sid, "command", V::obj({{"kind", kind}, {"at", now()}}));
  return V::obj({{"ok", true}});
}

V Core::pause_session(const V& sid, const V& reason) {
  session(sid);
  // also jobs that are already paused (for sleep, by the guard) or waiting for a relaunch: they get the user hold
  // too, so a wake or a returning notebook can't start them again (never an archived orphan)
  for (auto& j : db.q("SELECT id FROM jobs WHERE session_id=? AND state IN "
                      "('running','resuming','pausing','paused','needs_relaunch') AND archived_at IS NULL", {sid}))
    request_pause(j["id"], reason);
  return V::obj({{"ok", true}});
}

V Core::resume_session(const V& sid) {
  session(sid);
  for (auto& j : db.q("SELECT id FROM jobs WHERE session_id=? AND state IN ('paused','pausing','needs_relaunch') "
                      "AND archived_at IS NULL", {sid}))
    request_resume(j["id"]);
  return V::obj({{"ok", true}});
}

V Core::set_capacity(const V& c) {
  V backend = c["backend"];
  if (!one_of(backend, {"colab", "kaggle"})) throw ApiError{400, "capacity backend must be colab or kaggle"};
  V data = V::obj();
  for (auto k : {"gpu", "gpu_count", "vram_total_gb", "vram_used_gb", "runtime_left_min", "weekly_quota_left_h", "weekly_quota_total_h"})
    if (!c[k].is_null()) data.set(k, c[k]);
  data.set("reported_at", now());
  bool priv = bool(c["private"]);          // honoured: the card stays off the public site, and so does its VRAM flag
  db.insert("capacity", V::obj({{"backend", backend}, {"data", data}, {"session_id", c["session_id"]}, {"private", priv}, {"updated_at", now()}}), true);
  V tot = fnum(data["vram_total_gb"]), used = fnum(data["vram_used_gb"]);
  if (tot && !used.is_null() && used.d() / tot.d() > 0.9)
    flag("vram", backend.s() + "|vram", backend.s() + fmt(" VRAM is above 90%% (%.1f of %.1f GB)", used.d(), tot.d()), c["session_id"],
         V(), V(), 600, priv);
  changed();
  return V::obj({{"ok", true}});
}

// ------------------------------------------------------------------ tabs
V Core::create_tab(const V& b) {
  V sid = b["session_id"];
  if (sid) session(sid);
  str title = ustrip(text(b["title"]).s());
  if (title.empty()) throw ApiError{400, "title required"};
  V tid = u::new_id("t");
  db.insert("tabs", V::obj({{"id", tid}, {"session_id", sid}, {"title", usub(title, 0, 200)}, {"source", src(b["source"])},
                            {"private", bool(b["private"])}, {"created_at", now()}, {"updated_at", now()},
                            {"plan", V::arr()}, {"health", V::arr()}, {"facts", V::arr()}}));
  event("New tab: " + title, "info", "claude", sid, tid);
  return V::obj({{"tab_id", tid}});
}

V Core::tab_set(const V& tid, const V& field, const V& value) {
  tab(tid);
  const str& f = field.s();
  V fields = V::obj({{field.c(), value}, {"updated_at", now()}});
  if (f == "health") fields.set("health_checked_at", now());
  else if (f == "plan" || f == "facts") fields.set(f + "_at", now());       // (see visibility_boundary)
  db.update("tabs", "id", tid, fields);
  changed();
  return V::obj({{"ok", true}});
}

V Core::set_idea(const V& tid, const V& b) {
  if (!b.is_obj()) throw ApiError{400, "idea must be an object"};
  return tab_set(tid, "idea", u::clean_idea(b));
}

// A list can be sent as it is or inside an object ({"plan": [...]}, {"items": [...]}, ...). "private": true on that
// object holds for every item in it.
V Core::set_plan(const V& tid, const V& b_) {
  V b = b_, steps = V::arr();
  bool wrap = false;
  if (b.is_obj()) { wrap = bool(b["private"]); b = b_["plan"].or_(b_["steps"]).or_(V::arr()); }
  for (auto& s_ : as_list(b, "plan")) {
    V s = s_.is_str() ? V::obj({{"step", s_}}) : s_;
    if (!s.is_obj()) throw ApiError{400, "each plan item must be an object or a string"};
    if (wrap) { s = s.copy(); s.set("private", true); }
    steps.push(u::clean_plan_item(s));
  }
  return tab_set(tid, "plan", steps);
}

V Core::set_health(const V& tid, const V& b_) {
  V b = b_, rows = V::arr();
  bool wrap = false;
  if (b.is_obj()) { wrap = bool(b["private"]); b = b_["health"].or_(b_["rows"]).or_(V::arr()); }
  V t = now();
  for (auto& r_ : as_list(b, "health")) {
    if (!r_.is_obj()) throw ApiError{400, "each health row must be an object"};
    V r = r_.copy();
    r.set("checked_at", t);
    if (wrap) r.set("private", true);
    rows.push(u::clean_health_item(r));
  }
  return tab_set(tid, "health", rows);
}

V Core::set_facts(const V& tid, const V& b_) {
  V b = b_, facts = V::arr();
  bool wrap = false;
  if (b.is_obj()) { wrap = bool(b["private"]); b = b_["facts"].or_(V::arr()); }
  for (auto& f : as_list(b, "facts")) if (f.is_obj())
    facts.push(V::obj({{"label", text(f["label"], 300)}, {"value", scalar(f["value"])}, {"source", src(f["source"])},
                       {"private", wrap || bool(f["private"])}}));
  return tab_set(tid, "facts", facts);
}

V Core::add_recap(const V& tid, const V& b_) {
  tab(tid);
  V b = b_;
  bool wrap = false;
  if (b.is_obj()) { wrap = bool(b["private"]); b = b_["items"] ? b_["items"] : V::arr({b_}); }
  V items = as_list(b, "recap");
  for (size_t i = 0; i < items.size() && i < 4; i++) {
    V it = items.at(i).is_str() ? V::obj({{"msg", items.at(i)}}) : items.at(i);
    if (!it.is_obj()) throw ApiError{400, "each recap item must be an object or a string"};
    db.insert("recaps", V::obj({{"tab_id", tid}, {"msg", text(it["msg"], 1000)}, {"source", src(it["source"])},
                                {"private", wrap || bool(it["private"])}, {"created_at", now()}}));
  }
  db.update("tabs", "id", tid, V::obj({{"updated_at", now()}}));
  changed();
  return V::obj({{"ok", true}});
}

V Core::add_decision(const V& b) {
  V tid = b["tab_id"];
  if (tid) tab(tid);
  int64_t rid = db.insert("decisions", V::obj({{"tab_id", tid}, {"session_id", b["session_id"]}, {"what", text(b["what"], 1000)},
                                               {"why", text(b["why"], 2000)}, {"source", src(b["source"])}, {"private", bool(b["private"])},
                                               {"created_at", now()}}));
  changed();
  return V::obj({{"ok", true}, {"id", (long long)rid}});
}

// ------------------------------------------------------------------ records
V Core::add_event(const V& b) {
  V jid = b["job_id"];                     // kept: an event about a private job stays private with it
  event(b.get("msg", ""), b.get("level", "info"), b.get("source", "claude"), b["session_id"], b["tab_id"], bool(b["private"]),
        jid ? V(usub(pstr(jid), 0, 100)) : V());
  return V::obj({{"ok", true}});
}

V Core::add_metrics(const V& b) {
  bool priv = false;
  V owner = V::obj(), items = b;
  if (b.is_obj()) {
    // {private: true, metrics: [...]}: what holds for the envelope holds for every metric in it, and so does the
    // envelope's owner (session_id, tab_id, job_id) for a metric that names none
    if (b["metrics"].is_arr()) {
      priv = bool(b["private"]);
      for (auto k : {"session_id", "tab_id", "job_id"}) if (b[k]) owner.set(k, b[k]);
      items = b["metrics"];
    } else items = V::arr({b});
  }
  items = as_list(items, "metrics");
  for (auto& m : items) if (!m.is_obj()) throw ApiError{400, "each metric must be an object"};
  int n = 0;
  // one transaction for the batch (a commit per row blocked the loop for 0.1 ms each); rows before a bad one stay, as ever
  Tx tx(db);
  auto insert = [&](const V& m_) {
    if (m_["name"].is_null()) return;
    V m = m_;
    if (owner || priv) m = m_.copy();
    for (auto& p : owner.kv()) if (!m[p.first.s()]) m.set(p.first, p.second);
    if (priv) m.set("private", true);
    insert_metric(m);
    n++;
  };
  try { for (auto& m : items) insert(m); } catch (...) { tx.commit(); throw; }
  tx.commit();                             // (a full disk shows up here: the client has to hear that nothing was stored)
  return V::obj({{"ok", true}, {"count", n}});
}

V Core::insert_metric(const V& m) {
  V val = fnum(m["value"], NAN);
  V row = V::obj({{"session_id", m["session_id"]}, {"tab_id", m["tab_id"]}, {"job_id", m["job_id"]}, {"run", text(m["run"].or_("run"), 1000)},
                  {"version", m["version"]}, {"step", fnum(m["step"], 0)}, {"name", text(m["name"], 1000)},
                  {"value", std::isfinite(val.d()) ? val : V()}, {"source", src(m["source"])}, {"created_at", now()}});
  row.set("private", bool(m["private"]) || bool(_private_owner(m["session_id"], m["tab_id"], m["job_id"])));
  row.set("id", (long long)db.insert("metrics", row));
  check_metric(row, val);
  return changed();
}

V Core::add_version(const V& b) {
  auto opt = [](const V& v) { return v.is_null() ? V() : text(v); };        // (a structured value is redacted, then becomes text)
  db.insert("versions", V::obj({{"artifact", text(b["artifact"])}, {"version", text(b["version"])}, {"kind", opt(b["kind"])},
                                {"session_id", b["session_id"]}, {"tab_id", b["tab_id"]}, {"where_", opt(b["where"])},
                                {"metric", opt(b["metric"])}, {"change", opt(b["change"])}, {"source", src(b["source"])},
                                {"private", bool(b["private"])}, {"created_at", now()}}));
  changed();
  return V::obj({{"ok", true}});
}

V Core::add_baseline(const V& b) {
  V data = V::obj();
  for (auto k : {"metric", "value", "source_url", "title", "authors", "year", "comparable", "setup", "note", "run"}) if (b.has(k)) data.set(k, b[k]);
  int64_t rid = db.insert("baselines", V::obj({{"tab_id", b["tab_id"]}, {"session_id", b["session_id"]}, {"data", u::clean_baseline(data)},
                                               {"source", src(b["source"], "research")}, {"private", bool(b["private"])}, {"created_at", now()}}));
  changed();
  return V::obj({{"ok", true}, {"id", (long long)rid}});
}

V Core::upsert_panel(const V& b) {
  str pid = ustrip(text(b["panel_id"]).s());
  if (pid.empty()) throw ApiError{400, "panel_id required"};
  // an unknown kind or zone is kept as it was sent (the dashboard says "unknown panel kind"); only something that is
  // not text at all falls back to the default
  str kind = b["kind"].s().empty() ? str("text") : usub(b["kind"].s(), 0, 50);
  str zone = !b["zone"].s().empty() ? usub(b["zone"].s(), 0, 50) : kind == "line" ? "curves" : kind == "comparison" ? "research" : "tiles";
  db.insert("panels", V::obj({{"panel_id", usub(pid, 0, 200)}, {"tab_id", b["tab_id"]}, {"session_id", b["session_id"]},
                              {"title", text(b["title"], 300)}, {"kind", kind}, {"spec", u::clean_spec(kind, b["spec"])},
                              {"source", src(b["source"])}, {"zone", zone}, {"private", bool(b["private"])}, {"updated_at", now()}}), true);
  changed();
  return V::obj({{"ok", true}, {"panel_id", pid}});
}

// ------------------------------------------------------------------ anomalies
// private: the record that raised the flag is private; the flag and its event are then private too. level: of its
// event. inputs_from: for a flag computed from metric rows, the lowest id among them.
V Core::flag(const V& rule, const V& key, const V& msg, const V& session_id, const V& job_id, const V& tab_id, const V& cooldown,
             const V& private_, const V& level, const V& inputs_from) {
  if (!db.one("SELECT id FROM flags WHERE key=? AND resolved_at IS NULL", {key}).is_null() ||
      now().d() - _flag_last[ks(key)].d() < cooldown.d()) return V();
  bool priv = private_ || _private_owner(session_id, tab_id, job_id);
  V fid = V((long long)db.insert("flags", V::obj({{"session_id", session_id}, {"job_id", job_id}, {"tab_id", tab_id}, {"rule", rule}, {"key", key},
                                                  {"msg", msg}, {"private", priv}, {"created_at", now()}, {"inputs_from", inputs_from}})));
  const str k = ks(key);
  V was = _flag_last.get(k);
  db.if_undone([this, k, was] { if (was.is_null()) _flag_last.pop(k); else _flag_last.set(k, was); });      // (nobody was told: the next one counts)
  _flag_last.set(k, now());
  outbox(session_id, "flag", V::obj({{"id", fid}, {"rule", rule}, {"msg", msg}, {"job_id", job_id}, {"tab_id", tab_id}, {"at", now()}}));
  event("Anomaly flag: " + pstr(msg), level, "claude", session_id, tab_id, priv, job_id, inputs_from);
  return V();
}

V Core::resolve_flags(const V& job_id, const V& rule, const V& key) {
  str sql = "UPDATE flags SET resolved_at=? WHERE resolved_at IS NULL";
  Args args{now()};
  if (job_id) { sql += " AND job_id=?"; args.push_back(job_id); }
  if (rule) { sql += " AND rule=?"; args.push_back(rule); }
  if (key) { sql += " AND key=?"; args.push_back(key); }
  db.x(sql, args);
  return V();
}

V Core::check_metric(const V& row, const V& val) {
  // private and public rows of one series are judged apart (own key, own median): a public flag must not quote numbers
  // from rows the public snapshot withholds, and a private one must not block a public one. "Public" is exactly what the
  // published series is made of (_visible_sql), for the new row as for every sample that feeds the flag.
  bool finite = std::isfinite(val.d()), loss = has_sub(lower(row["name"].s()), "loss");
  if (finite && !loss) return V();         // (nothing to judge: no query per metric row of a bulk insert)
  str vis = _visible_sql().s();
  bool priv = db.one("SELECT 1 AS x FROM metrics m WHERE m.id=? AND " + vis, {row["id"]}).is_null();
  const str &run = row["run"].s(), &name = row["name"].s();
  str key = run + "|" + name + (priv ? "|private" : "");
  if (!finite) {
    flag("nan", key + "|nan", name + " in run '" + run + "' is " + pstr(val) + fmt(" at step %g", row["step"].d()),
         row["session_id"], row["job_id"], row["tab_id"], 600, priv, "warn", row["id"]);
    return V();
  }
  // served by the metrics_recent index (run, name, id). At most the 400 latest samples are looked at.
  std::vector<double> prev;
  int64_t lo = INT64_MAX;
  db.each("SELECT id, value FROM (SELECT * FROM metrics WHERE run=? AND name=? AND id < ? AND value IS NOT NULL "
          "ORDER BY id DESC LIMIT 400) m WHERE " + str(priv ? "NOT " : "") + "(" + vis + ") ORDER BY id DESC LIMIT 51",
          {row["run"], row["name"], row["id"]}, [&](V& r) {
            prev.push_back(r["value"].d());
            lo = std::min(lo, r["id"].i());
            return true;
          });
  size_t n = prev.size();
  if (n < 10) return V();
  std::sort(prev.begin(), prev.end());
  double med = n % 2 ? prev[n / 2] : (prev[n / 2 - 1] + prev[n / 2]) / 2;
  if (med > 0 && val.d() > 3 * med)
    flag("loss_spike", key + "|spike", name + fmt(" jumped to %.4g, over 3x its rolling median %.4g (run '", val.d(), med) + run + "')",
         row["session_id"], row["job_id"], row["tab_id"], 600, priv, "warn", V((long long)lo));
  return V();
}

// SQL over metrics rows (alias m): the row is one the public snapshot publishes. Its stored owners are public now
// (PUBLIC_ROW); while anything is private, it is not an old batch that names no owner (legacy_metrics); and unless
// the user included them, it is not from before the visibility boundary.
V Core::_visible_sql(DB* db_) {
  DB& d = db_ ? *db_ : db;
  str rows = PUBLIC_ROW;
  if (!d.one("SELECT 1 AS x WHERE EXISTS (SELECT 1 FROM sessions WHERE private=1) OR "
             "EXISTS (SELECT 1 FROM tabs WHERE private=1) OR EXISTS (SELECT 1 FROM jobs WHERE private=1)").is_null())
    rows = "(" + rows + fmt(" AND NOT (m.id <= %lld AND COALESCE(m.session_id,'')='' AND COALESCE(m.tab_id,'')='' "
                            "AND COALESCE(m.job_id,'')=''))", (long long)legacy_metrics);
  if (!settings()["publish_unmarked"]) rows = "(" + rows + fmt(" AND m.id > %lld)", (long long)boundary["metrics"].i());
  return V(rows);
}

// May a flag (or its line) computed from metric rows from id `lo` on be published? Not if that is unknown, and not if
// those rows include any that are withheld now as a class. (Owner privacy is the flag's own.)
V Core::_inputs_public(const V& lo, const V& any_private, const V& old_ok) {
  if (lo.is_null()) return false;
  if (!old_ok && before(lo, boundary["metrics"].i())) return false;
  return !(any_private && before(lo, legacy_metrics));
}

static bool lower_is_better(const str& name) {
  str s = lower(name);
  for (auto w : {"loss", "err", "perplex", "ppl", "mse", "mae", "rmse", "wer", "cer", "nll"}) if (has_sub(s, w)) return true;
  return false;
}

V Core::periodic_checks() {
  // stalled metrics: no new best for N steps (series updated in the last 30 min). Per privacy class, like check_metric:
  // rows the public snapshot withholds neither feed nor hide a public flag.
  double n = settings()["stall_steps"].d(), cut = now().d() - 1800;
  str vis = _visible_sql().s();
  // (created_at has no index: the rows that were already too old the last time are skipped by their id instead of
  // reading the whole table every minute)
  const long long others = db.others();
  if (cut < _metric_cut || others != _metric_others) _metric_from = NO_ID;      // (another program may have changed the old ones)
  V top = db.count("SELECT MAX(id) FROM metrics");
  V recent = top.is_null() || top.i() < _metric_from ? V::arr() : db.q(
      "SELECT run, name, CASE WHEN " + vis + " THEN 0 ELSE 1 END AS private, MAX(step) AS last_step, "
      "MIN(step) AS first_step, MAX(session_id) AS session_id, MAX(job_id) AS job_id, "
      "MAX(tab_id) AS tab_id, MIN(id) AS lo "
      "FROM metrics m WHERE created_at > ? AND m.id >= ? GROUP BY run, name, 3", {cut, (long long)_metric_from});
  int64_t from = top.is_null() ? NO_ID : top.i() < INT64_MAX ? top.i() + 1 : INT64_MAX;
  for (auto& s : recent) from = std::min<int64_t>(from, s["lo"].i());
  _metric_from = from;
  _metric_cut = cut;
  _metric_others = others;
  for (auto& s : recent) {
    if (n <= 0 || num(s["last_step"]) - num(s["first_step"]) < n) continue;
    bool lower_ = lower_is_better(s["name"].s()), priv = bool(s["private"]);
    str agg = lower_ ? "MIN" : "MAX", cls = str(priv ? "NOT " : "") + "(" + vis + ")";
    double split = s["last_step"].d() - n;
    V before = db.count("SELECT " + agg + "(value) AS v FROM metrics m WHERE run=? AND name=? AND step <= ? AND value IS NOT NULL AND " + cls,
                        {s["run"], s["name"], split});
    V after = db.count("SELECT " + agg + "(value) AS v FROM metrics m WHERE run=? AND name=? AND step > ? AND value IS NOT NULL AND " + cls,
                       {s["run"], s["name"], split});
    if (before.is_null() || after.is_null()) continue;
    bool improved = lower_ ? after.d() < before.d() : after.d() > before.d();
    str key = s["run"].s() + "|" + s["name"].s() + "|stall" + (priv ? "|private" : "");
    if (improved) { resolve_flags(V(), V(), key); continue; }
    V lo = db.count("SELECT MIN(id) AS lo FROM metrics m WHERE run=? AND name=? AND value IS NOT NULL AND " + cls, {s["run"], s["name"]});
    flag("stalled", key, s["name"].s() + " in run '" + s["run"].s() + fmt("' has not improved for %lld steps", (long long)n),
         s["session_id"], s["job_id"], s["tab_id"], 3600, priv, "warn", lo);
  }
  // Recover obsolete notices from earlier installations, including jobs that were already paused/stopped when the
  // server came up.
  db.x("UPDATE flags SET resolved_at=? WHERE rule='checkpoint' AND resolved_at IS NULL "
       "AND job_id IN (SELECT id FROM jobs WHERE state IN ('paused','needs_relaunch','finished') "
       "OR archived_at IS NOT NULL)", {now()});
  // A lease request is not a training run. The checkpoint clock starts when work can actually begin, even after hours
  // in the queue.
  V slots = V::obj();
  db.each("SELECT job_id, MAX(granted_at) AS start FROM leases WHERE status IN ('queued','granted') "
          "AND job_id IS NOT NULL GROUP BY job_id", {}, [&](V& r) { slots.set(ks(r["job_id"]), r); return true; });
  for (auto& j : db.q("SELECT * FROM jobs WHERE state='running' AND archived_at IS NULL")) {
    V slot = slots[j["id"].s()];
    if ((slot && !slot["start"] && !j["pid"] && !j["reported"]) || (!lifecycle::checkpoint_context(j) && !j["pid_self"])) {
      resolve_flags(j["id"], "checkpoint");
      continue;
    }
    double ref = std::max(num(j["last_checkpoint_at"]), num(j["running_since"].or_(j["created_at"])));
    if (slot && !j["last_checkpoint_at"]) ref = std::max(ref, num(slot["start"]));
    if (now().d() - ref > CKPT_MAX_AGE_S)
      flag("checkpoint", j["id"].s() + "|ckpt", "'" + pstr(j["label"]) + fmt("' has not saved a checkpoint for %lld min (limit 15)", (long long)((now().d() - ref) / 60)),
           j["session_id"], j["id"], j["tab_id"], 900);
  }
  // auto-resolve old flags after 6 h
  db.x("UPDATE flags SET resolved_at=? WHERE resolved_at IS NULL AND created_at < ?", {now(), now().d() - 21600});
  return V();
}

// ------------------------------------------------------------------ series
static V cell(sqlite3_stmt* s, int c) {
  switch (sqlite3_column_type(s, c)) {
    case SQLITE_FLOAT: return V(sqlite3_column_double(s, c));
    case SQLITE_INTEGER: return V((long long)sqlite3_column_int64(s, c));
    case SQLITE_TEXT: return V(DB::text(s, c));
    default: return V();
  }
}
struct Stmt {
  DB& db; sqlite3_stmt* s;
  Stmt(DB& d, const str& sql, const Args& a) : db(d), s(d.prep(sql, a)) {}
  ~Stmt() { sqlite3_finalize(s); }
  bool step() { int rc = sqlite3_step(s); db.check(rc); return rc == SQLITE_ROW; }
};

static V aggregate(DB& db, const Args& a, const str& where) {
  return db.one("SELECT COUNT(*) AS n, MIN(value) AS lo, MAX(value) AS hi, MAX(tab_id) AS tab_id, MAX(source) AS source, "
                "MAX(private) AS private, MIN(job_id) AS j0, MAX(job_id) AS j1, COUNT(job_id) AS jn, MAX(id) AS top "
                "FROM metrics m WHERE run=? AND name=?" + where, a);
}
// Rows that another program took out or changed: what was counted before is worth nothing. Asked on both sides of the moment in which the reader takes its
// view. The same number twice: the view has exactly the changes up to it. Otherwise nobody knows whether it has the last one: what is counted now is good for
// this transaction only.
void Core::_look_for_others(bool begun) {
  long long v = db.others();
  if (!begun) { _others_before = v; return; }
  if (v != _others || v != _others_before) _long_series = V();
  _others = v == _others_before ? v : -1;
}
// The same for all rows of a series. Rows are only ever added, so for a long series only the new ones are read when a
// running job adds a point every few seconds; the aggregates of the 32 long series looked at last are kept.
static V aggregate_all(DB& db, V& kept, const V& run, const V& name) {
  static constexpr int LONG = 1000, KEEP = 32;
  if (kept.is_null()) kept = V::arr();
  auto& l = kept.mut();
  auto it = std::find_if(l.begin(), l.end(), [&](const V& g) { return g["run"] == run && g["name"] == name; });
  if (it == l.end()) {
    V g = aggregate(db, {run, name}, "");
    if (g["n"].i() < LONG) return g;
    g.set("run", run);
    g.set("name", name);
    l.insert(l.begin(), g);
    if (l.size() > KEEP) l.pop_back();
    return g;
  }
  std::rotate(l.begin(), it, it + 1);
  V g = l[0], more = aggregate(db, {run, name, g["top"]}, " AND id > ?");
  if (!more["n"]) return g;
  auto number = [](const V& v) { return v.is_num() || v.is_bool(); };
  auto alike = [&](const char* k) { return g[k].is_null() || more[k].is_null() || (number(g[k]) && number(more[k])) || (g[k].is_str() && more[k].is_str()); };
  bool plain = !g["lo"].is_str() && !g["hi"].is_str() && !more["lo"].is_str() && !more["hi"].is_str();
  for (auto k : {"lo", "hi", "j0", "j1", "tab_id", "source", "private"}) plain = plain && alike(k);
  if (!plain) {                                   // (a value that is no number, a mark of another kind: only SQLite knows which of them comes first)
    g = aggregate(db, {run, name}, "");
    g.set("run", run);
    g.set("name", name);
    if (g["n"].i() < LONG) l.erase(l.begin()); else l[0] = g;
    return g;
  }
  for (auto k : {"n", "jn"}) g.set(k, V((long long)(g[k].i() + more[k].i())));
  for (auto k : {"lo", "j0"}) if (!more[k].is_null() && (g[k].is_null() || lt(more[k], g[k]))) g.set(k, more[k]);
  for (auto k : {"hi", "j1", "tab_id", "source", "private", "top"}) if (!more[k].is_null() && (g[k].is_null() || lt(g[k], more[k]))) g.set(k, more[k]);
  return g;
}

// One metric series from the rows matching `where` (all rows, or only the publishable ones): at most ~400 downsampled
// points; `last` and `best` come from the whole series, not from the points that survived downsampling.
V Core::_series(DB& db, const V& run, const V& name, const V& where, const V& args) {
  const str& w = where.s();
  Args a{run, name};
  for (auto& x : args) a.push_back(x);
  std::optional<ReadTx> tx;                        // (the sums and the points are of one view)
  if (&db == &rdb) tx.emplace(db);
  V agg = w.empty() && &db == &rdb ? aggregate_all(db, _long_series, run, name) : aggregate(db, a, w);
  int64_t n = agg["n"].i();
  if (!n) return V();
  int64_t every = std::max<int64_t>(1, (n + 399) / 400), rn = 0;
  V pts = V::arr();
  pts.mut().reserve(n / every + 2);
  // The same points as ROW_NUMBER() OVER (ORDER BY step, id): the index metrics_series has them in that order, nothing is
  // sorted or kept. In a long series the value is only looked up for the points that are used.
  bool sparse = every > 1 && w.empty();
  Stmt rows(db, str(sparse ? "SELECT step, id" : "SELECT step, value") + " FROM metrics m WHERE run=? AND name=?" + w + " ORDER BY step, id", a);
  std::optional<Stmt> value;
  if (sparse) value.emplace(db, "SELECT value FROM metrics WHERE id=?", Args{0});
  while (rows.step()) {
    rn++;
    if ((rn - 1) % every && rn != n) continue;
    V v;
    if (sparse) {
      sqlite3_reset(value->s);
      DB::bind(value->s, 1, (long long)sqlite3_column_int64(rows.s, 1));
      if (value->step()) v = cell(value->s, 0);
    } else v = cell(rows.s, 1);
    pts.push(V::arr({cell(rows.s, 0), v}));
  }
  V last = db.count("SELECT value FROM metrics m WHERE run=? AND name=? AND value IS NOT NULL" + w + " ORDER BY step DESC, id DESC LIMIT 1", a);
  V m = V::obj({{"run", run}, {"name", name}, {"tab_id", agg["tab_id"]}, {"source", agg["source"]}});
  if (w.empty()) m.set("job_id", agg["jn"].i() == n && agg["j0"] == agg["j1"] ? agg["j0"] : V());    // (the one job all of it is from)
  m.set("private", bool(agg["private"]));
  m.set("points", pts);
  m.set("last", last);
  m.set("best", lower_is_better(name.s()) ? agg["lo"] : agg["hi"]);
  return m;
}

V Core::metric_keys_since(int64_t id, int64_t& top) {
  V keys = V::arr();
  V m = rdb.count("SELECT MAX(id) FROM metrics");
  top = m.is_null() ? NO_ID : m.i();
  if (m.is_null() || (id != NO_ID && top <= id)) return keys;
  if (id != NO_ID) {
    rdb.each("SELECT DISTINCT run, name FROM metrics WHERE id > ? AND id <= ? AND run < x'' AND name < x''", {(long long)id, (long long)top},
             [&](V& r) { keys.push(V::arr({r["run"], r["name"]})); return true; });
    return keys;
  }
  // All of them, in the same order (first appearance), without reading the table: from pair to pair in the index
  // (run, name, id), whose first entry for a pair is its first row. (< x'': texts only. They come before every blob; one of those,
  // read as a text, would not lead on to the next pair but to itself again.)
  std::vector<std::pair<int64_t, V>> all;
  Stmt first(rdb, "SELECT run, name, id FROM metrics WHERE run < x'' AND name < x'' ORDER BY run, name, id LIMIT 1", {});
  Stmt next(rdb, "SELECT run, name, id FROM metrics WHERE (run, name) > (?, ?) AND run < x'' AND name < x'' ORDER BY run, name, id LIMIT 1", {"", ""});
  for (sqlite3_stmt* s = first.s; ; s = next.s) {
    int rc = sqlite3_step(s);
    rdb.check(rc);
    if (rc != SQLITE_ROW) break;
    str run = DB::text(s, 0), name = DB::text(s, 1);
    int64_t at = sqlite3_column_int64(s, 2);
    sqlite3_reset(next.s);
    DB::bind(next.s, 1, run);
    DB::bind(next.s, 2, name);
    all.emplace_back(at, V::arr({std::move(run), std::move(name)}));
  }
  std::sort(all.begin(), all.end(), [](auto& x, auto& y) { return x.first < y.first; });
  for (auto& k : all) keys.push(k.second);
  return keys;
}

V Core::metric_one(const str& run, const str& name) { return _series(rdb, run, name); }

V Core::metric_series() {
  V out = V::obj();
  int64_t top;
  for (auto& k : metric_keys_since(NO_ID, top)) {
    V m = metric_one(k[0].s(), k[1].s());
    if (m) out.set(k[0].s() + "|" + k[1].s(), m);        // the state (and the dashboard) know a series as "<run>|<name>"
  }
  return out;
}

// Series for the public snapshot, as a list: each one is built from the rows that are publishable for exactly that
// (run, name) pair, every row checked against its stored owners now, all in one read transaction.
V Core::public_metric_series() {
  V out = V::arr();
  ReadTx tx(rdb);
  str rows = _visible_sql(&rdb).s();
  for (auto& r : rdb.q("SELECT run, name, COUNT(*) AS n FROM metrics m WHERE " + rows + " GROUP BY run, name")) {
    // (a series that is public as a whole, nearly every one, does not need every row checked again)
    bool all = rdb.count("SELECT COUNT(*) FROM metrics WHERE run=? AND name=?", {r["run"], r["name"]}) == r["n"];
    V m = _series(rdb, r["run"], r["name"], all ? str() : " AND " + rows);
    m.del("job_id");
    if (m) out.push(m);
  }
  return out;
}
