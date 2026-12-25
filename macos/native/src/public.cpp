// The public snapshot (allowlist) and the control document of a cloud job.
// This is the privacy boundary: whatever is not listed and checked here stays on the Mac.
#include "core.h"
#include "re.h"
#include <cstring>
#include <unistd.h>
#include <unordered_set>

using Set = std::unordered_set<str>;
#define PUB_S_ "SELECT id FROM sessions WHERE COALESCE(private,0)=0"
#define PUB_T_ "SELECT id FROM tabs WHERE COALESCE(private,0)=0 AND (COALESCE(session_id,'')='' OR session_id IN (" PUB_S_ "))"
#define PUB_J_ "SELECT id FROM jobs WHERE COALESCE(private,0)=0 AND (COALESCE(session_id,'')='' OR session_id IN (" PUB_S_ ")) " \
               "AND (COALESCE(tab_id,'')='' OR tab_id IN (" PUB_T_ "))"
// an anomaly line from before its inputs were recorded, told by its words
static constinit Re METRIC_FLAG_RE{R"~(^Anomaly flag: .*(?: in run '.*' is [-\w.]+ at step | jumped to .*, over 3x its rolling median )~"
                                   R"~(| in run '.*' has not improved for \d+ steps))~", Re::S};
static constinit Re FLAG_KEY_RE{R"~(\|(?:nan|spike|stall)(?:\|private)?$)~"};
static constinit Re SLUG_RE{R"~(^[\w.-]+/[\w.-]+$)~"};

// ------------------------------------------------------------------ literal strings that never leave the Mac
// The regex of core.py ("longest|shorter|...", re.I) has one alternative per job token, thousands of them: here the
// literals are looked up by their first four bytes instead. Same matches: leftmost, then longest.
struct Literals {
  enum Kind : uint8_t { SECRET, USER, HOST };
  struct Lit { str key, canon; Kind kind; };       // key: as Python's dict has it; canon: one spelling for what re.I takes as equal
  std::vector<Lit> v; std::unordered_map<str, size_t> at;
  std::vector<std::pair<uint32_t, uint32_t>> index; std::vector<uint32_t> few; std::vector<uint64_t> bloom;

  void set(const str& key, Kind k, bool keep = false) {
    if (key.empty()) return;                       // (it would be found everywhere, for ever)
    auto it = at.find(key);
    if (it == at.end()) { at[key] = v.size(); v.push_back({key, "", k}); } else if (!keep) v[it->second].kind = k;
  }
  static uint32_t four(const char* p) { uint32_t x; memcpy(&x, p, 4); return x; }
  static uint32_t hash(uint32_t x) { return x * 2654435761u >> 16; }
  static void canonical(const str& s, str& o, std::vector<uint32_t>* back) {     // back: offset in s of every byte of o
    o.reserve(s.size());
    for (size_t i = 0; i < s.size();) {
      unsigned char c = s[i]; int n = 1; size_t was = o.size();
      if (c < 0x80) o += (char)uc::lower1(c);
      else { uint32_t u = uc::at(s, i, n); if (n == 1) o += (char)c; else uc::put(o, uc::fold1(u)); }
      if (back) for (size_t k = was; k < o.size(); k++) back->push_back((uint32_t)i);
      i += (size_t)n;
    }
  }
  void done() {
    std::stable_sort(v.begin(), v.end(), [](const Lit& a, const Lit& b) { return ulen(a.key) > ulen(b.key); });
    at.clear(); bloom.assign(1024, 0);
    for (size_t i = 0; i < v.size(); i++) {
      at[v[i].key] = i; canonical(v[i].key, v[i].canon, nullptr);
      if (v[i].canon.size() < 4) { few.push_back((uint32_t)i); continue; }
      uint32_t f = four(v[i].canon.data()), h = hash(f); index.push_back({f, (uint32_t)i}); bloom[h >> 6] |= 1ull << (h & 63);
    }
    std::sort(index.begin(), index.end());
  }
  str replace(const str& s) const {
    str c; std::vector<uint32_t> back; bool plain = uc::ascii(s);
    canonical(s, c, plain ? nullptr : &back);
    auto orig = [&](size_t i) { return plain ? i : i < back.size() ? back[i] : s.size(); };
    auto alnum = [&](size_t i) { unsigned char x = i < c.size() ? c[i] : 0; return (x >= 'a' && x <= 'z') || (x >= '0' && x <= '9'); };
    auto fits = [&](const Lit& l, size_t p) {
      if (c.size() - p < l.canon.size() || memcmp(c.data() + p, l.canon.data(), l.canon.size())) return false;
      // a user name only as a whole word: a short one would otherwise eat parts of other words
      return l.kind != USER || !((p && alnum(p - 1)) || alnum(p + l.canon.size()));
    };
    str o; size_t done = 0; bool any = false;
    for (size_t p = 0; p < c.size();) {
      uint32_t best = UINT32_MAX;
      for (uint32_t i : few) if (i < best && fits(v[i], p)) best = i;
      if (c.size() - p >= 4) {
        uint32_t f = four(c.data() + p), h = hash(f);
        if (bloom[h >> 6] >> (h & 63) & 1)
          for (auto it = std::lower_bound(index.begin(), index.end(), std::pair<uint32_t, uint32_t>(f, 0)); it != index.end() && it->first == f && it->second < best; ++it)
            if (fits(v[it->second], p)) best = it->second;
      }
      if (best == UINT32_MAX) { p++; continue; }
      size_t a = orig(p), b = orig(p + v[best].canon.size());
      // the replacement is looked up by the text that was found, which can be spelled with other letters than the key
      str found = uc::lower(s.substr(a, b - a)); Kind k = v[best].kind;
      if (found != v[best].key) { auto it = at.find(found); k = it == at.end() ? SECRET : v[it->second].kind; }
      o.append(s, done, a - done); o += k == USER ? "[user]" : k == HOST ? "[host]" : "[secret]"; any = true;
      done = b; p += v[best].canon.size();
    }
    if (!any) return s;
    o.append(s, done);
    return o;
  }
};

// Every job token in the DB, the macOS user name, and the Mac's host / computer names. Rebuilt for each snapshot
// (public_snapshot reads the names again first).
V Core::scrub_literals() {
  auto l = std::make_shared<Literals>();
  V names = u::machine_names();
  for (auto& p : names.kv()) l->set(p.first, p.second == "[user]" ? Literals::USER : Literals::HOST);
  for (auto& h : {hostname, hostname.substr(0, hostname.find('.'))}) if (ulen(h) > 2) l->set(uc::lower(h), Literals::HOST, true);
  rdb.each("SELECT job_token FROM jobs WHERE job_token IS NOT NULL AND job_token != ''", {}, [&](V& r) { l->set(uc::lower(pstr(r["job_token"])), Literals::SECRET); return true; });
  for (auto& p : secrets.kv()) if (ulen(p.first) >= 8) l->set(uc::lower(p.first), Literals::SECRET);     // the publish token: it has no telling prefix
  l->done();
  _lit = l;
  return V();
}

// What leaves the Mac in a public snapshot goes through here. Best effort, not a guarantee: it knows the usual shapes of paths,
// addresses, names and credentials, and anything it does not recognise gets through. What must not be public is marked private;
// this is the second line. (Lists that need no change come back as they are, not as a copy.)
V Core::scrub(const V& v) {
  if (v.is_str()) {
    if (!_lit) scrub_literals();
    str s = u::scrub_text(V(_lit->replace(v.s()))).s();
    return s == v.s() ? v : V(std::move(s));
  }
  if (v.is_arr()) {
    V o;
    for (size_t i = 0; i < v.size(); i++) { V x = scrub(v.at(i)); if (!x.same(v.at(i))) { if (o.is_null()) o = v.copy(); o.mut()[i] = x; } }
    return o.is_null() ? v : o;
  }
  if (v.is_obj()) {                                // (a value under a credential-like key is replaced whole: an opaque password matches no pattern)
    V o = V::obj();
    for (auto& p : v.kv()) o.set(scrub(V(p.first)).s(), in_set(SECRET_KEYS, uc::lower(uc::strip(p.first))) ? V("[secret]") : scrub(p.second));
    return o;
  }
  return v;
}

// ------------------------------------------------------------------ the snapshot
// Everything is read in one read transaction: owners, records and metric rows all come from the same state of the database.
V Core::public_snapshot(const V& state) {
  // the Computer Name and host name as they are now (the Mac may have been renamed)
  u::machine_names(true);
  char h[256] = ""; if (gethostname(h, sizeof h - 1) == 0 && *h) hostname = h;
  struct Free { Core& c; ~Free() { c._lit.reset(); re_release(); } } free{*this};      // (nothing of this is needed until the next one)
  ReadTx tx(rdb);
  return _public_snapshot(state);
}

V Core::_public_snapshot(const V& state) {
  V s = state ? state : build_state();
  scrub_literals();
  auto pick = [&](const V& d, std::initializer_list<const char*> keys) { V o = V::obj(); for (auto k : keys) if (d.has(k)) o.set(k, scrub(d[k])); return o; };
  // A record is hidden if it is private itself or if its session, tab or job is private or no longer exists. Owners are resolved
  // here, from the DB, every time a snapshot is built: not from the flag stored when the record was written (older rows predate
  // that check, and an owner can change afterwards), and not from the state, which lists only recent sessions and jobs.
  auto ids = [&](const str& sql) { Set o; rdb.each(sql, {}, [&](V& r) { o.insert(ks(r.kv()[0].second)); return true; }); return o; };
  const Set pub_s = ids(PUB_S_), pub_t = ids(PUB_T_), pub_j = ids(PUB_J_);
  auto in = [](const Set& a, const V& k) { return a.count(ks(k)) > 0; };
  auto hidden = [&](const V& r) {
    return (bool)r["private"] || (r["session_id"] && !in(pub_s, r["session_id"])) || (r["tab_id"] && !in(pub_t, r["tab_id"])) ||
           (r["job_id"] && !in(pub_j, r["job_id"]));
  };
  auto ok = [&](const V& rows) { V o = V::arr(); for (auto& r : rows) if (!hidden(r)) o.push(r); return o; };
  Set job_ids, tab_ids;
  for (auto& j : s["jobs"]) if (in(pub_j, j["id"])) job_ids.insert(ks(j["id"]));
  for (auto& t : s["tabs"]) if (in(pub_t, t["id"])) tab_ids.insert(ks(t["id"]));
  // activity written before events carried a job id can only be tied to a hidden job by its quoted label ("'label' is paused"):
  // leave such lines out
  Set hidden_labels;
  rdb.each("SELECT id, label FROM jobs", {}, [&](V& j) { if (!in(pub_j, j["id"]) && ulen(j["label"].s()) > 2) hidden_labels.insert("'" + j["label"].s() + "'"); return true; });
  auto quotes_hidden = [&](const str& msg) {
    std::vector<size_t> q; for (size_t i = msg.find('\''); i != str::npos; i = msg.find('\'', i + 1)) q.push_back(i);
    if (q.size() > 40) { for (auto& l : hidden_labels) if (has_sub(msg, l)) return true; return false; }
    for (size_t a = 0; a < q.size(); a++) for (size_t b = a + 1; b < q.size(); b++) if (hidden_labels.count(msg.substr(q[a], q[b] - q[a] + 1))) return true;
    return false;
  };
  // ...and a line from that time that names no job (a relayed message, free text) may still be about one: if its session owns
  // anything private, it is withheld
  const Set mixed = ids("SELECT session_id FROM jobs WHERE id NOT IN (" PUB_J_ ") UNION SELECT session_id FROM tabs WHERE id NOT IN (" PUB_T_ ")");
  auto legacy = [&](const V& e) { return before(e["id"], legacy_events) && !e["job_id"] && in(mixed, e["session_id"]); };
  // Records from before owners were recorded (see legacy_rows_before) that name no owner at all, Overview panels and baselines:
  // nothing says whose they were, so while anything is private they are withheld. Anomaly flags from that time were stored
  // without their metric's privacy: one whose series has any row that is not publishable is withheld, and its activity line too.
  const V cut = legacy_rows_before;
  const bool any_private = (bool)rdb.one("SELECT 1 AS x WHERE EXISTS (SELECT 1 FROM sessions WHERE private=1) OR "
                                         "EXISTS (SELECT 1 FROM tabs WHERE private=1) OR EXISTS (SELECT 1 FROM jobs WHERE private=1)");
  auto orphan = [&](const V& r, const char* at) { return any_private && lt(r[at].or_(0), cut) && !(r["session_id"] || r["tab_id"] || r["job_id"]); };
  Set hidden_flags, hidden_flag_lines;
  V old_flags = rdb.q("SELECT id, rule, key, msg FROM flags WHERE created_at < ? AND rule IN ('loss_spike','nan','stalled')", {cut});
  if (old_flags) {
    Set hidden_series;
    rdb.each(str("SELECT DISTINCT run, name FROM metrics m WHERE NOT ") + PUBLIC_ROW, {}, [&](V& r) { hidden_series.insert(pstr(r["run"]) + "|" + pstr(r["name"])); return true; });
    for (auto& f : old_flags) if (hidden_series.count(FLAG_KEY_RE.sub("", f["key"].s()))) { hidden_flags.insert(ks(f["id"])); hidden_flag_lines.insert("Anomaly flag: " + pstr(f["msg"])); }
  }
  // (a relaunch that waited for its lease used to quote why: a quota or a reservation that may have been private)
  auto quoted = [&](const V& e) { return before(e["id"], quoted_events) && has_sub(e["msg"].s(), "; waiting: its lease is queued ("); };
  const bool old_ok = (bool)(s["settings"] ? s["settings"] : settings())["publish_unmarked"];     // the user's word (a local setting)
  // An anomaly computed from metric rows is published only while all of its inputs would be (_inputs_public); a line from before
  // that was recorded is told by its words, and withheld
  auto made_public = [&](const V& lo) { return (bool)_inputs_public(lo, any_private, old_ok); };
  auto anomaly_ok = [&](const V& e) { return e["inputs_from"].is_null() ? !METRIC_FLAG_RE.match(e["msg"].s()) : made_public(e["inputs_from"]); };
  V events = V::arr();
  rdb.each("SELECT * FROM events ORDER BY id DESC LIMIT 600", {}, [&](V& e) {
    if (!hidden(e) && !legacy(e) && !quoted(e) && !quotes_hidden(e["msg"].s()) &&
        !(before(e["id"], legacy_events) && hidden_flag_lines.count(e["msg"].s())) && anomaly_ok(e)) events.push(e);
    return events.size() < 150;
  });
  // The queue as the public sees it: positions count publishable leases only. The stored reason is not published at all: it may
  // have been worked out from a capacity report or a lease that is private (or was, when it was written). The public reason is
  // worked out here, from what this snapshot itself shows: the publishable capacity cards and leases, the Mac's numbers and the guard.
  auto card = [&](const V& c) { return c && !hidden(V::obj({{"session_id", c["session_id"]}, {"private", c["private"]}})); };
  V pub_caps = V::obj(); for (auto& p : s["cloud"].kv()) pub_caps.set(p.first, card(p.second) ? p.second : V());
  V pub_granted = V::arr(); for (auto& l : ok(s["leases"])) if (l["status"] == "granted") pub_granted.push(l);
  Set paused, ahead;
  for (auto& j : s["jobs"]) if (in(pub_j, j["id"]) && (j["desired"] == "paused" || j["state"] == "paused" || j["state"] == "pausing")) paused.insert(ks(j["id"]));
  V queue = V::arr();
  for (auto& l_ : ok(s["queue"])) {
    V l = l_.copy(); l.set("position", queue.size() + 1);
    if (in(paused, l["job_id"])) { l.set("reason", "paused while waiting"); queue.push(l); continue; }
    V r = _can_grant(l, pub_granted, pub_caps); V why = r[1]; const str b = pstr(l["backend"]);
    if (ahead.count(b)) why = "waiting behind an earlier request";
    else if (r[0]) why = b == "kaggle" ? "waiting for Kaggle quota" : b == "colab" ? "waiting for Colab quota" : "waiting";     // what holds it back is not something this snapshot shows
    ahead.insert(b);
    l.set("reason", why); queue.push(l);
  }
  auto list = [&](const V& rows, std::initializer_list<const char*> keys) { V o = V::arr(); for (auto& r : rows) o.push(pick(r, keys)); return o; };
  const auto bkeys = {"id", "tab_id", "metric", "value", "source", "source_url", "title", "authors", "year", "comparable", "setup", "note", "run", "created_at"};

  V snap = V::obj({{"generated_at", u::now()},
                   {"server", V::obj({{"version", VERSION}, {"public", true}, {"mac_awake", s["server"]["mac_awake"]}, {"started_at", s["server"]["started_at"]},
                                      {"publish", V::obj({{"last_at", u::now()}})}})},
                   {"platform", "macos"}});
  snap.set("mac", pick(s["mac"], {"cpu_pct", "cores", "ram_total_gb", "ram_available_gb", "ram_used_pct", "pressure", "swap_used_mb", "swap_total_mb", "gpu_pct", "ts"}));
  snap.set("guard", pick(s["guard"], {"mode", "status", "reason", "headroom_gb", "free_gb"}));
  V cloud = V::obj();
  for (auto& p : s["cloud"].kv())
    cloud.set(p.first, card(p.second) ? pick(p.second, {"gpu", "gpu_count", "vram_total_gb", "vram_used_gb", "runtime_left_min", "weekly_quota_left_h", "weekly_quota_total_h", "reported_at"}) : V());
  snap.set("cloud", cloud);
  snap.set("sessions", list(ok(s["sessions"]), {"id", "name", "task", "priority", "status", "last_heartbeat", "created_at", "holding", "leases", "jobs", "tab_ids"}));
  snap.set("tabs", V::arr());
  V jobs = V::arr();                               // (a pause for the fan limit is published as a pause, without its reason; see _public_reason)
  for (auto& j : s["jobs"]) if (in(job_ids, j["id"])) {
    V c = j.copy(); c.set("reason", _public_reason(j["reason"]));
    jobs.push(pick(c, {"id", "session_id", "tab_id", "backend", "label", "state", "reason", "end_reason", "needs_mac", "step", "total_steps", "epoch", "progress",
                       "last_checkpoint_at", "last_progress_at", "compute_s", "vram_pct", "created_at", "updated_at"}));
  }
  snap.set("jobs", jobs);
  snap.set("leases", list(ok(s["leases"]), {"id", "session_id", "job_id", "backend", "cpu_cores", "ram_gb", "gpu", "vram_gb", "est_minutes", "status", "created_at", "granted_at"}));
  snap.set("queue", list(queue, {"id", "session_id", "session_name", "job_id", "backend", "cpu_cores", "ram_gb", "gpu", "vram_gb", "est_minutes", "status", "reason", "position",
                                 "priority", "created_at"}));
  snap.set("events", list(events, {"id", "session_id", "tab_id", "msg", "level", "source", "created_at"}));
  V flags = V::arr();
  for (auto& f : ok(s["flags"]))
    if (!in(hidden_flags, f["id"]) && (!in_set(METRIC_RULES, f["rule"].s()) || made_public(f["inputs_from"]))) flags.push(pick(f, {"id", "session_id", "job_id", "tab_id", "rule", "msg", "created_at"}));
  snap.set("flags", flags);
  snap.set("versions", list(ok(s["versions"]), {"id", "artifact", "version", "kind", "session_id", "tab_id", "metric", "change", "source", "created_at"}));
  snap.set("baselines", V::arr()); snap.set("panels", V::arr()); snap.set("metrics", V::obj());

  // don't list ids of hidden jobs/tabs/leases either
  Set lease_ids; for (auto& l : snap["leases"]) lease_ids.insert(ks(l["id"]));
  auto only = [&](const V& l, const Set& a) { V o = V::arr(); for (auto& i : l) if (in(a, i)) o.push(i); return o; };
  for (auto& x_ : snap["sessions"]) { V x = x_; x.set("jobs", only(x["jobs"], job_ids)); x.set("tab_ids", only(x["tab_ids"], tab_ids)); x.set("leases", only(x["leases"], lease_ids)); }

  auto dicts = [](const V& rows) { V o = V::arr(); for (auto& r : rows) if (r.is_obj()) o.push(r); return o; };
  auto baselines = [&](const V& rows, bool top) { V o = V::arr(); for (auto& b : ok(rows)) if (!top || !orphan(b, "created_at")) o.push(pick(u::clean_baseline(b), bkeys)); return o; };
  V tabs = V::arr();
  for (auto& t : s["tabs"]) {
    if (!in(tab_ids, t["id"])) continue;
    // what the tab held before the visibility boundary stays on the Mac unless the user included it
    auto fresh = [&](const char* at) { return old_ok || !lt(t[at].or_(0), boundary["at"]); };
    // (rows stored before text fields were coerced on write get the same treatment here)
    V idea = t["idea"].is_obj() && !t["idea"]["private"] ? t["idea"] : V(), plan = V::arr(), health = V::arr(), recap = V::arr(), facts = V::arr();
    if (fresh("plan_at")) for (auto& p : ok(dicts(t["plan"]))) plan.push(pick(u::clean_plan_item(p), {"step", "state", "note", "source"}));
    if (fresh("health_checked_at")) for (auto& h : ok(dicts(t["health"]))) health.push(pick(u::clean_health_item(h), {"metric", "now", "expected", "verdict", "why", "checked_at", "source"}));
    for (auto& r : ok(t["recap"])) if (old_ok || !before(r["id"], boundary["recaps"].i())) recap.push(pick(r, {"msg", "source", "created_at"}));
    if (fresh("facts_at")) for (auto& f_ : ok(dicts(t["facts"]))) {
      V f = f_.copy(); f.set("label", u::text(f["label"], 300)); f.set("value", u::scalar(f["value"]));
      facts.push(pick(f, {"label", "value", "source"}));
    }
    tabs.push(V::obj({{"id", t["id"]}, {"session_id", t["session_id"]}, {"title", scrub(u::text(t["title"], 300))}, {"source", t["source"]},
                      {"created_at", t["created_at"]}, {"updated_at", t["updated_at"]},
                      {"idea", idea ? pick(u::clean_idea(idea), {"idea", "why", "success", "source"}) : V()}, {"plan", plan}, {"health", health},
                      {"health_checked_at", fresh("health_checked_at") ? t["health_checked_at"] : V()}, {"recap", recap},
                      {"decisions", list(ok(t["decisions"]), {"id", "what", "why", "source", "created_at"})}, {"facts", facts}, {"baselines", baselines(t["baselines"], false)}}));
  }
  snap.set("tabs", tabs);
  snap.set("baselines", baselines(s["baselines"], true));
  V panels = V::arr();
  for (auto& p_ : ok(s["panels"])) if (!orphan(p_, "updated_at")) {
    V p = p_.copy(); p.set("title", u::text(p["title"], 300)); p.set("spec", u::public_spec(p["kind"], p["spec"]));
    panels.push(pick(p, {"panel_id", "tab_id", "title", "kind", "spec", "source", "zone", "updated_at"}));
  }
  snap.set("panels", panels);
  // the key repeats the run name, so build it from the scrubbed parts (panels look series up by "<run>|<metric>" from their own
  // scrubbed spec)
  V metrics = V::obj(); std::unordered_map<str, size_t> at;
  for (auto& m : public_metric_series()) {
    str k = pstr(scrub(m["run"])) + "|" + pstr(scrub(m["name"])); V x = pick(m, {"run", "name", "tab_id", "source", "points", "last", "best"});
    auto [it, fresh] = at.try_emplace(k, metrics.size());
    if (fresh) metrics.o_->v.emplace_back(Key(k), x); else metrics.o_->v[it->second].second = x;
  }
  snap.set("metrics", metrics);
  return snap;
}

// A job's reason as the public snapshot shows it. A pause for the fan limit: none. A detached job: the generic words, also for a
// reason an older version stored with the other job's label in it (that job may be private). A relaunch that waits: only that it
// waits (what for can be a local matter: a cap).
V Core::_public_reason(const V& r) {
  if (!r.is_str()) return r;
  if (r == "heat") return V();
  if (starts(r.s(), DETACHED)) return V(DETACHED_REASON);
  if (starts(r.s(), WAITING)) return V(WAITING);
  return r;
}

// ------------------------------------------------------------------ cloud jobs
V Core::relay_control_doc(const V& j) {
  V st = settings();
  V doc = V::obj({{"job_id", j["id"]}, {"desired", j["desired"].or_("running")}, {"reason", j["reason"]}, {"state", j["state"]}, {"finished", j["state"] == "finished"},
                  {"cancel", (bool)j["cancel_requested"]}, {"stop_after_epoch", (bool)j["stop_after_epoch"]}, {"stop_after_save", (bool)j["stop_after_epoch"]},
                  {"exit_after_save", (bool)j["exit_after_save"]},
                  // A paused Kaggle job is never released for keep-warm (null = never): nothing has shown yet that a Kaggle relaunch finds its
                  // checkpoints again. It keeps its runtime until Resume, or until Kaggle's own session limit ends it. Colab is told the setting.
                  {"keep_warm_minutes", j["backend"] == "kaggle" ? V() : st["keep_warm_minutes"]}, {"needs_mac", (bool)j["needs_mac"]},
                  {"pause_on_sleep", (bool)st["pause_cloud_on_sleep"]}, {"mac_asleep", !mac_awake},
                  // (see control; the fan limit never slows a cloud job: its throttle is always 0)
                  {"expected_step", j["step"].near()}, {"fresh_start", (bool)j["fresh_start"]}, {"accept_older", (bool)j["accept_older"]}, {"throttle", throttle_of(j["id"])},
                  {"min_restore_step", min_restore_step(j)}, {"updated_at", u::now()}});
  V slug = kaggle_slug(j);
  if (slug) doc.set("kaggle_slug", slug);          // mlp.py restores from this notebook's own previous output under /kaggle/input, and from nothing else there
  return doc;
}

// "<user>/<notebook>" of a Kaggle job when the coordinator knows it: resume_cmd is the slug, or the notebook folder it names has
// one as `id` in kernel-metadata.json. Else None.
V Core::kaggle_slug(const V& j) {
  if (j["backend"] != "kaggle" || !j["resume_cmd"]) return V();
  V t = kaggle_target(j["resume_cmd"]), slug;
  if (t[0] == "slug") slug = t[1];
  else if (t[0] == "folder") {
    const str& dir = t[1].s();
    str s;
    if (u::read_file(dir + (ends(dir, "/") ? "" : "/") + "kernel-metadata.json", KAGGLE_META_MAX, s) && u::utf8(s))
      try { slug = parse_json(s)["id"]; } catch (JsonError&) {}
  }
  return slug.is_str() && SLUG_RE.match(slug.s()) && !has_sub(slug.s(), "..") ? slug : V();
}
