// Publishing (manual only) and the control relay of the cloud jobs: the network half of app.py. Requests go through
// /usr/bin/curl; the token and the body reach it on stdin, never in its arguments. One publish and one control push at a
// time, each built only when its turn has come: an older one can never land after a newer one.
#include "app.h"
#include <CommonCrypto/CommonDigest.h>
#include <algorithm>
#include <cstdlib>
#include <deque>
#include <utility>

namespace {
constexpr size_t MAX_SNAPSHOT_BYTES = 4 << 20;   // the public site does not take more: refuse before sending
constexpr double RELAY_REFRESH_S = 12 * 3600;    // control docs expire at the relay after 30 days: re-push them
constexpr double FINAL_DRAIN_S = 7 * 86400;      // the relay's lists expire after this: a final drain is not waited for longer
constexpr double PUSH_RETRY_S = 5;               // how long to wait after a push that could not be made
constexpr int DRAIN_MAX_BYTES = 2 * 1000 * 1000, DRAIN_MAX_PAGES = 100;    // per request; per round (the next one goes on where this one stopped)
constexpr double DRAIN_MAX_S = 30;
const char* const PUBLISHED = "Published snapshot to the public site";
const char* const FAILED = "Publishing failed";

double wall() { return u::now().d(); }
Core* core = nullptr;
str site() { return core->settings()["public_site_url"].s(); }

// ------------------------------------------------------------------ the publish token
struct { str v; double t = 0, none = -1e9; } cache;
void get_token(bool now, std::function<void(str)> f) {
  double t = u::mono();
  if (!cache.v.empty() && t - cache.t <= 600) return f(cache.v);
  if (conf.test) if (const char* e = getenv("MLP_TEST_TOKEN")) { sadd(core->secrets, e); return f(e); }
  if (!conf.allow_keychain || (!now && t - cache.none < 60)) return f("");      // a test instance never reads the real token
  if (const char* e = getenv("MLP_PUBLISH_TOKEN"); e && *e) { sadd(core->secrets, e); return f(e); }
  loop::spawn({{"/usr/bin/security", "find-generic-password", "-s", "mlprogress-publish", "-a", "mlprogress", "-w"}, "", "", {}, 5}, [f](loop::Out o) {
    cache.v = o.timeout || o.more || o.rc != 0 || !u::utf8(o.out) ? str() : strip(o.out);
    (cache.v.empty() ? cache.none : cache.t) = u::mono();
    if (!cache.v.empty()) sadd(core->secrets, cache.v);      // never published, wherever it may have been pasted
    f(cache.v);
  });
}

// ------------------------------------------------------------------ http_json()
struct Reply { bool ok = false; int code = 0; V body; str error, raw; };
str last_line(const str& text, const char* start) {      // the last line that starts with this
  str found;
  for (auto& l : split(text, '\n')) if (starts(l, start)) found = strip(l);
  return found;
}
void quoted(str& o, const str& s) {              // a curl config string
  o += '"';
  for (char c : s) { if (c == '"' || c == '\\') o += '\\'; if (c == '\n') o += "\\n"; else if (c != '\r') o += c; }
  o += "\"\n";
}
bool test_url(const str& url) { return conf.test && starts(url, "http://127.0.0.1:") && url.find('@') == str::npos; }
void http_json(const char* method, const str& url, const str& body, const str& token, std::function<void(Reply)> f) {
  if (!token.empty() && !starts(lower(url), "https://") && !test_url(url)) {
    Reply r;
    r.error = "refusing to send the publish token to a non-https address";
    return loop::post([f, r] { f(r); });
  }
  loop::Proc p;
  p.argv = {"/usr/bin/curl", "-q", "--config", "-"};
  p.timeout_s = 25;
  str& c = p.in;
  c.reserve(body.size() + body.size() / 8 + 600);
  c = str("silent\nshow-error\ngloboff\nhttp1.1\nmax-time = 20\nproto = \"") + (test_url(url) ? "=http" : "=https") +
      "\"\nwrite-out = \"\\n%{http_code}\"\ndump-header = \"/dev/stderr\"\nuser-agent = \"ml-progress-coordinator\"\nheader = \"Content-Type: application/json\"\nheader = \"Expect:\"\n";
  c += "request = "; quoted(c, method);
  c += "url = "; quoted(c, url);
  if (!token.empty()) { c += "header = "; quoted(c, "Authorization: Bearer " + token); }
  if (!body.empty()) { c += "data-raw = "; quoted(c, body); }
  loop::spawn(p, [f](loop::Out o) {              // (no `location`: a redirect is not followed, it would get the token too)
    Reply r;
    // The last line is the status: three digits and nothing else. Without it, or when not all of the answer is there, there is no answer: what
    // is left of it may well look like one, and would be acted on.
    size_t nl = o.out.rfind('\n');
    const char* s = o.out.c_str() + (nl == str::npos ? o.out.size() : nl + 1);
    auto digit = [](char c) { return c >= '0' && c <= '9'; };
    if (o.rc == 0 && !o.timeout && !o.more && digit(s[0]) && digit(s[1]) && digit(s[2]) && nl + 4 == o.out.size()) { r.code = atoi(s); r.raw = o.out.substr(0, nl); }
    utf8_fix(o.err);
    if (o.more) r.error = "the answer is larger than 8 MB";
    else if (o.rc == 0 && !o.timeout && !r.code) r.error = "the answer is not complete";
    else if (!r.code) {
      str why = last_line(o.err, "curl: (");
      size_t at = why.find(") ");
      why.erase(0, at == str::npos ? 0 : at + 2);
      r.error = "<urlopen error " + (o.not_found ? str("[Errno 2] No such file or directory: '/usr/bin/curl'") : o.rc < 0 && !o.err.empty() ? o.err : o.rc == 7 ? str("[Errno 61] Connection refused")
                : o.rc == 28 || o.timeout ? str("timed out") : o.rc == 6 ? str("[Errno 8] nodename nor servname provided, or not known") : why) + ">";
    } else if (r.code < 200 || r.code >= 300) {
      str line = last_line(o.err, "HTTP/");      // HTTP/1.1 409 Conflict
      r.error = fmt("HTTP Error %d: ", r.code) + (line.size() > 13 ? line.substr(13) : str());
    }
    else if (!u::utf8(r.raw)) r.error = "the answer is not valid UTF-8";
    else {
      try { r.body = r.raw.empty() ? V::obj() : parse_json(r.raw); r.ok = true; str().swap(r.raw); }
      catch (const JsonError& e) { r.error = e.msg + ": line 1 column 1 (char 0)"; }
    }
    f(std::move(r));
  });
}
// A 401 from the public site means the publish token was rotated: forget the cached one, so the new token is read from
// the Keychain on the next request instead of 10 minutes later.
str relay_error(const Reply& r) {
  if (r.code == 401) { cache.v.clear(); cache.none = -1e9; }
  return usub(r.error, 0, 300);
}

// `f` runs once: when it is called, or, on a later turn of the loop, when nobody is left who could call it. A callback that
// threw (a database error) must not keep a lane or a flag for good.
loop::Fn once(loop::Fn f) {
  struct Last { loop::Fn f; ~Last() { if (f) loop::post(std::move(f)); } };
  auto l = std::make_shared<Last>();
  l->f = std::move(f);
  return [l] { if (loop::Fn g = std::exchange(l->f, nullptr)) g(); };
}
struct Lane {                                    // a lock whose holder works in callbacks
  using Turn = std::function<void(loop::Fn done)>;
  bool held = false; std::deque<Turn> waiting;
  void enter(Turn f) { waiting.push_back(std::move(f)); if (!held) next(); }
  void next() {
    held = !waiting.empty();
    if (!held) { std::deque<Turn>().swap(waiting); return; }
    Turn f = std::move(waiting.front());
    waiting.pop_front();
    loop::Fn done = once([this] { loop::post([this] { next(); }); });
    try { f(done); }
    catch (const std::exception& e) { u::log("ERROR", str("relay: ") + e.what()); done(); }
    catch (const ApiError& e) { u::log("ERROR", "relay: " + e.msg); done(); }
    catch (const BadInput& e) { u::log("ERROR", "relay: " + e.msg); done(); }
  }
} publishing, pushes;

// ------------------------------------------------------------------ publishing
// What auto-publish compared to decide whether anything changed (kept with the status). Left out: everything that moves on
// an idle dashboard and the publisher's own activity lines.
V without(const V& list, const char* key) {
  V o = V::arr();
  for (auto& x : list) { V y = x.copy(); y.pop(key); o.push(y); }
  return o;
}
str snapshot_hash(const V& snap) {
  V s = V::obj(), g = V::obj(), cloud = V::obj(), events = V::arr();
  for (auto& p : snap.kv()) { const str& k = p.first.s(); if (k != "generated_at" && k != "server" && k != "mac" && k != "rev") s.set(k, p.second); }
  for (auto& p : snap["guard"].kv()) { const str& k = p.first.s(); if (k == "mode" || k == "status" || k == "headroom_gb") g.set(k, p.second); }
  s.set("guard", g);
  s.set("sessions", without(snap["sessions"], "last_heartbeat"));
  s.set("jobs", without(snap["jobs"], "last_progress_at"));
  for (auto& p : snap["cloud"].kv()) { V c = p.second ? p.second.copy() : V(); if (c) c.pop("reported_at"); cloud.set(p.first.s(), c); }
  s.set("cloud", cloud);
  for (auto& e : snap["events"]) { str m = e["msg"] ? pstr(e["msg"]) : str(); if (!starts(m, PUBLISHED) && !starts(m, FAILED)) events.push(e); }
  s.set("events", events);
  str t = dumps_ascii(s), hex;
  unsigned char md[CC_SHA256_DIGEST_LENGTH];
  CC_SHA256(t.data(), (CC_LONG)t.size(), md);
  for (unsigned char b : md) hex += fmt("%02x", b);
  return hex;
}
// The next snapshot revision: always higher than the last one (kept in kv, so a restart goes on from there) and than
// `above`, and never lower than the clock in ms, so that a database restored from a backup does not start below what the
// public site already holds.
long long next_rev(long long above = 0) {
  long long rev = std::max<long long>(u::fnum(core->db.kv_get("publish_rev", 0), 0).near(), above) + 1;
  rev = std::max(rev, (long long)(wall() * 1000));
  core->db.kv_set("publish_rev", rev);
  return rev;
}
void publish_done(V res, const std::function<void(V)>& f) {
  core->db.kv_set("publish_status", core->publish);
  core->event(res["ok"] ? V(PUBLISHED) : V(str(FAILED) + ": " + res["error"].s()), res["ok"] ? "info" : "warn", "user");
  state::changed();
  f(res);
}
void publish_turn(const str& url, const str& token, std::function<void(V)> f, loop::Fn done) {
  struct Job { str text, hash; size_t size; long long rev; int tries = 0; std::function<void()> send; };
  auto j = std::make_shared<Job>();
  {
    V snap = core->public_snapshot();
    snap.pop("rev");
    j->hash = snapshot_hash(snap);
    j->text = dumps_ascii(snap);
  }
  j->size = j->text.size();
  V& p = core->publish;
  if (j->size > MAX_SNAPSHOT_BYTES) {
    str why = fmt("the snapshot is %.1f MB, over the 4 MB the public site accepts; nothing was sent. "
                  "Shrink or mark private the largest panels, tables or tabs.", j->size / 1048576.0);
    p.set("last_ok", false); p.set("last_error", why);
    done();
    return publish_done(V::obj({{"ok", false}, {"status", 413}, {"error", why}}), f);
  }
  j->text.pop_back();                            // (its revision goes in as the last key: a second try has another one)
  j->rev = next_rev();
  j->send = [j, url, token, f, done] {
    str rev = std::to_string(j->rev);
    http_json("POST", url + "/api/snapshot", "{\"snapshot\":" + j->text + ",\"rev\":" + rev + "},\"rev\":" + rev + "}", token, [j, f, done](Reply r) {
      auto again = std::exchange(j->send, nullptr);      // (it holds itself, and `done` with it)
      V& p = core->publish;
      if (r.code == 409 && !j->tries++) {
        // The site holds a higher revision than this database knows of (it was restored from a backup, or another
        // coordinator published). This snapshot is the current state: go on from the site's number and try once more.
        long long theirs = 0;
        try { theirs = u::fnum(parse_json(r.raw.empty() ? "{}" : r.raw)["rev"], 0).i(); } catch (...) {}
        u::log("WARNING", fmt("publish: the public site holds revision %lld, ours was %lld; publishing again above it", theirs, j->rev));
        j->rev = next_rev(std::max(j->rev, theirs));
        j->send = std::move(again);
        return j->send();
      }
      V res;
      if (r.ok) {
        p.set("last_at", u::now()); p.set("last_ok", true); p.set("last_error", ""); p.set("last_hash", j->hash);
        res = V::obj({{"ok", true}, {"bytes", (long long)j->size}, {"rev", j->rev}});
      } else {
        p.set("last_ok", false); p.set("last_error", relay_error(r));
        res = V::obj({{"ok", false}, {"error", p["last_error"]}, {"status", 502}});
      }
      done();
      publish_done(res, f);
    });
  };
  j->send();
}

// ------------------------------------------------------------------ control relay sync (cloud jobs)
double last_mac_push = 0, last_drain = 0, last_full = 0, push_failed = -1e9;
size_t drain_from = 0;

// Cloud jobs whose progress we drain: not released, or released but being resumed (re-pushed), or only taken to be released
// because they were silent (Core::check_silent): for a day such a job is still listened for. And finished ones whose lists
// at the relay may still hold what they sent before the end (jobs.final_drain), until a complete drain finds nothing there.
V cloud_jobs_live() {
  V live = V::arr();
  double t = wall();
  for (auto& j : core->active_jobs(true))
    if (!j["released"] || j["desired"].s() == "running" || (j["presumed_gone"] && j["updated_at"].d() > t - 86400)) live.push(j);
  live.extend(core->archived_listen_jobs());     // archived notebooks can still have buffered results: a fresh report revives them
  live.extend(core->db.q("SELECT * FROM jobs INDEXED BY jobs_final_drain WHERE state='finished' AND final_drain=1 AND backend IN ('colab','kaggle') "
                         "AND COALESCE(ended_at, updated_at, 0) > ? ORDER BY created_at", {t - FINAL_DRAIN_S}));
  return live;
}
bool cloud_any() {                               // (time only takes jobs off that list: a "no" holds until a job row is written)
  static uint32_t seen = UINT32_MAX;
  static bool any = false;
  uint32_t now = state::jobs_written();
  if (any || seen != now) { any = bool(cloud_jobs_live()); seen = now; }
  return any;
}
struct Mac { bool needed, beat; };
Mac relay_mac(bool force) {                      // a live cloud job depends on the Mac being seen; the 'Mac seen' heartbeat is due now
  if (!cloud_any()) return {false, false};
  bool any = false, needs = false;
  for (auto& j : cloud_jobs_live()) if (j["state"].s() != "finished" && !j["archived_at"]) { any = true; needs = needs || j["needs_mac"]; }
  bool needed = needs || (any && core->settings()["pause_cloud_on_sleep"]);
  return {needed, needed && (force || wall() - last_mac_push > 60)};
}
void push_turn(const str& url, const str& token, bool force, std::function<void(bool)> f, loop::Fn done) {
  // Take the marks before reading the jobs, not after the request: a job that changes again while the request is in
  // flight is marked again and pushed next round.
  V dirty = core->relay_dirty.copy(), jobs = V::obj();
  Mac mac = relay_mac(force);                    // (before the marks are taken: it can fail)
  for (auto& p : dirty.kv()) core->relay_dirty.del(p.first.s());
  if (!dirty && !mac.beat) { done(); return f(true); }
  try {
    for (auto& p : dirty.kv()) {
      V j = core->job(V(p.first), false);
      if (j && j["token_hash"] && !j["archived_at"]) jobs.set(j["token_hash"].s(), core->relay_control_doc(j));
    }
  } catch (...) { core->relay_dirty.update(dirty); throw; }       // (a Pause must not be forgotten because of a database error)
  V control = V::obj({{"jobs", jobs}});
  bool with_mac = mac.needed || force;
  if (with_mac) control.set("mac", V::obj({{"last_seen", u::now()}, {"asleep", !core->mac_awake}}));
  http_json("POST", url + "/api/snapshot", dumps_ascii(V::obj({{"control", control}})), token, [dirty, with_mac, f, done](Reply r) {
    if (r.ok) { if (with_mac) last_mac_push = wall(); }
    else {
      core->relay_dirty.update(dirty);           // push again later
      push_failed = u::mono();
      u::log("WARNING", "relay push failed: " + relay_error(r));
    }
    done();
    f(r.ok);
  });
}

// Fetch buffered cloud progress (only while a cloud job is live). The relay keeps what it hands out until it is
// acknowledged: a page is read (`start` says where in the job list to go on), applied (each item once, see
// Core::apply_relay_items), and only then acknowledged, by the number of items read per list, so that items the job
// appended meanwhile stay. What gets lost on the way costs nothing: the same items come again and are skipped. An older
// relay (no `read` in its answer) has already deleted what it returned: one request, everything applied, no acknowledgement.
struct Drain {
  str url, token;
  std::vector<str> hashes; V by_hash = V::obj(), had = V::obj();     // had: jobs for which this round fetched anything
  size_t k = 0; int64_t start = 0; int pages = 0; double t0 = u::mono();
  bool complete = false, whole = true;           // whole: no page said that the relay could not read a job's buffer (`failed`)
  loop::Fn done;
  // the page being applied
  V res, read, acks, mets; bool clean = true; size_t at = 0, met = 0;
};
using D = std::shared_ptr<Drain>;
void drain_page(D d);
void drain_end(D d) {
  size_t n = std::max<size_t>(1, d->hashes.size());
  drain_from = d->complete ? 0 : (d->k + d->start) % n;
  V covered = V::arr(), empty = V::arr();
  for (auto& p : d->by_hash.kv()) { covered.push(p.second); if (!shas(d->had, V(p.first))) empty.push(p.second); }
  core->drain_pass(d->complete, covered);        // (the jobs this pass asked the relay about)
  if (d->complete) core->final_drained(empty);   // its lists are empty: a finished job's final drain is done
  state::changed();
  d->done();
}
void drain_applied(D d) {
  V res = std::move(d->res);
  d->res = V();
  if (d->read.is_null()) { d->complete = d->clean && d->whole; return drain_end(d); }
  auto go_on = [d, next = V(res["next"])] {
    if (next.is_null()) { d->complete = d->clean && d->whole; return drain_end(d); }
    // an answer that makes no sense, a failed job, or no way forward
    if (!next.is_int() || next.i() < 0 || next.i() >= (int64_t)d->hashes.size() || !d->clean || (next.i() <= d->start && !d->acks)) return drain_end(d);
    d->start = next.i();
    drain_page(d);
  };
  if (!d->acks) return go_on();
  http_json("POST", d->url + "/api/progress-drain", dumps_ascii(V::obj({{"ack", d->acks}})), d->token, [d, go_on](Reply r) {
    if (r.ok) return go_on();
    u::log("WARNING", "relay drain: acknowledgement failed (the items come again and are skipped): " + relay_error(r));
    drain_end(d);
  });
}
// One job's items after the other: state, progress and event items at once, then the metrics, which are nearly all of the
// volume, one item (one transaction) per turn of the loop, so that everything else keeps being answered.
void drain_apply(D d) {
  auto& all = d->res["items"].kv();
  for (;;) {
    if (d->at >= all.size()) return drain_applied(d);
    const str& h = all[d->at].first.s();
    const V& items = all[d->at].second;
    V jid = d->by_hash[h];
    if (!jid || !items.is_arr()) { d->at++; continue; }
    if (d->mets.is_null()) {
      if (items) sadd(d->had, h);
      V now = V::arr();
      d->mets = V::arr(); d->met = 0;
      for (auto& it : items) if (it.is_obj()) { if (it["kind"].is_str() && it["kind"].s() == "metrics") d->mets.push(it); else now.push(it); }
      if (!core->apply_relay_items(jid, now, "p")) d->mets = V(false);
    }
    if (d->mets.is_arr() && d->met < d->mets.size()) {
      if (!core->apply_relay_items(jid, V::arr({d->mets.at(d->met++)}), "m")) d->mets = V(false);
      if (d->mets.is_arr() && d->met < d->mets.size()) { state::changed(); return loop::post([d] { drain_apply(d); }); }
    }
    if (d->mets.is_bool()) d->clean = false;     // (never acknowledged: its items are fetched again)
    else if (d->read[h].is_obj()) d->acks.set(h, d->read[h]);
    d->mets = V();
    d->at++;
  }
}
void drain_page(D d) {
  if (d->pages++ >= DRAIN_MAX_PAGES || u::mono() - d->t0 > DRAIN_MAX_S) return drain_end(d);
  V hashes = V::arr();
  for (auto& h : d->hashes) hashes.push(h);
  str body = dumps_ascii(V::obj({{"jobs", hashes}, {"max_bytes", DRAIN_MAX_BYTES}, {"start", (long long)d->start}}));
  http_json("POST", d->url + "/api/progress-drain", body, d->token, [d](Reply r) {
    if (!r.ok) { u::log("WARNING", "relay drain failed: " + relay_error(r)); return drain_end(d); }
    if (!r.body.is_obj()) return drain_end(d);
    // Not an answer at all: read as one without items, it would say that every job has been silent.
    if (r.body["items"] && !r.body["items"].is_obj()) { u::log("WARNING", "relay drain: an answer that makes no sense"); return drain_end(d); }
    d->res = r.body;
    d->read = d->res["read"].is_obj() ? V(d->res["read"]) : V();
    d->acks = V::obj(); d->mets = V(); d->clean = true; d->at = d->met = 0;
    // A job whose buffer the relay could not read is not in `items`, and what it sent is still there: such a round
    // proves nothing about a job being silent, whatever else it fetched.
    const V& failed = d->res["failed"];
    if (failed.is_num() && failed.d() > 0) d->whole = false;
    drain_apply(d);
  });
}
void drain(loop::Fn done) {
  V live = cloud_any() ? cloud_jobs_live() : V();
  if (!live) return done();
  str url = site();
  if (url.empty()) { core->drain_pass(false); return done(); }       // a drain that cannot run: what earlier drains showed says nothing about now
  get_token(false, [live, url, done](str token) {
    if (token.empty()) { core->drain_pass(false); return done(); }
    auto d = std::make_shared<Drain>();
    d->url = url; d->token = token; d->done = done;
    for (auto& j : live) if (j["token_hash"]) d->by_hash.set(j["token_hash"].s(), j["id"]);
    for (auto& p : d->by_hash.kv()) d->hashes.push_back(p.first.s());
    std::sort(d->hashes.begin(), d->hashes.end());
    d->k = drain_from % std::max<size_t>(1, d->hashes.size());       // where the last round had to stop (0: it finished)
    std::rotate(d->hashes.begin(), d->hashes.begin() + d->k, d->hashes.end());
    drain_page(d);
  });
}
bool slow = false, kicked = false;
}  // namespace

namespace relay {
void start(Core& c) {
  core = &c;
  last_full = wall();
  c.db.x("CREATE INDEX IF NOT EXISTS jobs_final_drain ON jobs(ended_at) WHERE final_drain=1");
}
void publish(std::function<void(V)> f) {
  get_token(true, [f](str token) {
    str url = site();
    if (url.empty() || token.empty()) {
      core->publish.set("last_ok", false);
      core->publish.set("last_error", "not configured: set the public site URL and store the publish token (see public-site/README.md)");
      core->changed();
      state::changed();
      return f(V::obj({{"ok", false}, {"error", core->publish["last_error"]}, {"status", 400}}));
    }
    publishing.enter([url, token, f](loop::Fn done) { publish_turn(url, token, f, done); });
  });
}
// Push control docs for changed cloud jobs. Writes only on change (plus a 60 s 'Mac seen' heartbeat while a cloud job
// depends on the Mac being awake, and a full refresh every 12 h). -> false when something was to be pushed and could not
// be (no relay, no publish token, the relay did not take it: it stays marked and is tried again), else true.
void push(bool force, std::function<void(bool)> f_) {
  auto f = [f_](bool ok) { state::changed(); if (f_) f_(ok); };
  str url = site();
  if (url.empty()) return f(!core->relay_dirty);
  if (wall() - last_full > RELAY_REFRESH_S) {
    last_full = wall();
    for (auto& j : core->active_jobs(true)) sadd(core->relay_dirty, j["id"]);
  }
  if (!core->relay_dirty && !relay_mac(force).beat) return f(true);
  get_token(false, [url, force, f](str token) {
    if (token.empty()) { push_failed = u::mono(); return f(false); }
    pushes.enter([url, token, force, f](loop::Fn done) { push_turn(url, token, force, f, done); });
  });
}
// A change a cloud job has to hear about (Pause, Resume, Cancel, the keep-warm time) goes to the relay at once, whatever
// else is going on: a notebook relaunched right after Resume must not read "paused" there. Only marked jobs are pushed
// here; the heartbeat and the 12 h refresh stay with slow_step(). Without a relay nothing is ever pushed.
void kick() {
  if (kicked || !app_running || !core->relay_dirty || site().empty()) return;
  kicked = true;
  loop::after(std::max(0.05, push_failed + PUSH_RETRY_S - u::mono()), [] {
    if (!app_running) { kicked = false; return; }
    auto pushed = std::make_shared<bool>(false);
    loop::Fn end = once([pushed] { kicked = false; if (!*pushed) push_failed = u::mono(); kick(); });
    push(false, [pushed, end](bool ok) { *pushed = ok; end(); });
  }, 0);
}
void slow_step(std::function<void()> then) {
  if (slow) return;
  slow = true;
  loop::Fn end = once([then] { slow = false; then(); });
  push(false, [end](bool) {
    if (wall() - last_drain < 60) return end();
    last_drain = wall();
    drain(end);
  });
}
bool wanted() { return !site().empty() && (core->relay_dirty || cloud_any()); }
bool busy() { return slow || kicked || publishing.held || pushes.held; }
}  // namespace relay
