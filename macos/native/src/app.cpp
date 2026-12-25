// The application: local-only HTTP API, dashboard files, background loops, sleep and wake. Port of app.py.
#include "app.h"
#include "sys.h"
#include <algorithm>
#include <cerrno>
#include <climits>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

bool app_running = false;

namespace {
constexpr int MAX_JSON_DEPTH = 64;                      // arrays/objects nested deeper than this get 400
constexpr double QUIET_S = 10;                          // the tick while there is nothing to look after
Core* core = nullptr;
bool stopping = false;
double requested = 0;                                   // when the last request came (real clock)
int deferred = 0;                                       // answers that wait for something (sleep)

double clock_s() { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW) * 1e-9; }      // (not the test clock)
template <class F> bool guarded(const char* what, F&& f) {                         // except Exception: LOG.exception(what)
  try { f(); return true; }
  catch (const ApiError& e) { u::log("ERROR", str(what) + ": " + e.msg); }
  catch (const BadInput& e) { u::log("ERROR", str(what) + ": " + e.msg); }
  catch (const JsonError& e) { u::log("ERROR", str(what) + ": " + e.msg); }
  catch (const std::exception& e) { u::log("ERROR", str(what) + ": " + e.what()); }
  return false;
}
void retime();
void after_work() { state::changed(); relay::kick(); retime(); }       // after everything that may have changed something

// ------------------------------------------------------------------ security: local only
bool allowed_origin(const str& o) {
  static const str port = std::to_string(conf.port);
  if (o == "http://127.0.0.1:" + port || o == "http://localhost:" + port) return true;
  static const bool dev = [] { const char* e = getenv("MLP_DEV"); return e && !strcmp(e, "1"); }();
  return dev && (o == "http://localhost:5173" || o == "http://127.0.0.1:5173");      // the Vite dev server, for dashboard work only
}
const str NO;
const str& hdr(const Req& q, const char* name) { const str* h = q.header(name); return h ? *h : NO; }
// Not a local request: wrong Host (DNS rebinding), a foreign Origin, or made by another site. Browsers say where a request
// comes from; only a plain top-level page load (a link to the dashboard clicked elsewhere) is let through: it reads nothing
// back and cannot be framed.
bool refused(const Req& q) {
  const str &host = hdr(q, "host"), &origin = hdr(q, "origin"), port = std::to_string(conf.port);
  if (host != "127.0.0.1:" + port && host != "localhost:" + port) return true;
  if (!origin.empty() && !allowed_origin(origin)) return true;
  if (hdr(q, "sec-fetch-site") != "cross-site" || !origin.empty()) return false;
  return !(q.method == "GET" && hdr(q, "sec-fetch-mode") == "navigate" && hdr(q, "sec-fetch-dest") == "document");
}

// ------------------------------------------------------------------ a request
bool too_deep(const V& v, int d = 1) {
  if (d > MAX_JSON_DEPTH) return true;
  for (auto& x : v.items()) if ((x.is_arr() || x.is_obj()) && too_deep(x, d + 1)) return true;
  for (auto& p : v.kv()) if ((p.second.is_arr() || p.second.is_obj()) && too_deep(p.second, d + 1)) return true;
  return false;
}
[[noreturn]] void invalid(const char* name, const char* why) { throw ApiError{422, str(name) + ": Input should be a valid " + why}; }
struct R {
  std::shared_ptr<Req> q; Res res; str id;
  void ok(const V& v, int status = 200) const { res.json(v, status); }
  // The request body as JSON; what is no JSON is the bare text. More than 2 MB is refused with 413.
  V body() const {
    if (q->over) throw ApiError{413, "request body larger than 2 MB"};
    str raw = std::move(q->raw);
    if (strip(raw).empty()) return V::obj();
    const char* deep = "JSON nested too deeply (more than 64 levels)";
    if (starts(raw, "\xEF\xBB\xBF")) raw.erase(0, 3);
    try {
      if (!u::utf8(raw)) throw JsonError{"not UTF-8"};
      V b = parse_json(raw, MAX_JSON_DEPTH + 1);
      if ((b.is_arr() || b.is_obj()) && std::count_if(raw.begin(), raw.end(), [](char c) { return c == '[' || c == '{'; }) > MAX_JSON_DEPTH && too_deep(b))
        throw ApiError{400, deep};
      return b;
    } catch (const JsonError& e) { if (e.deep) throw ApiError{400, deep}; }
    utf8_fix(raw);
    str t = strip(raw);
    size_t a = 0, z = t.size();
    while (a < z && t[a] == '"') a++;
    while (z > a && t[z - 1] == '"') z--;
    return V(t.substr(a, z - a));
  }
  V obj() const { V b = body(); if (!b.is_obj()) throw ApiError{400, "expected a JSON object"}; return b; }
  V field(const char* k) const { V b = body(); return b.is_obj() ? V(b[k]) : b; }                       // {k: value} or the bare value
  V reason() const { V b = body(); return b.is_obj() ? b.get("reason", "user") : V("user"); }
  // query parameters: the last one counts; one that does not parse is a 422, like FastAPI's
  const str* arg(const char* name) const { const str* v = nullptr; for (auto& p : q->query) if (p.first == name) v = &p.second; return v; }
  V text(const char* name, const V& def) const { auto* s = arg(name); return s ? V(*s) : def; }
  bool flag(const char* name) const {
    auto* s = arg(name);
    if (!s) return false;
    str v = lower(*s);
    for (auto x : {"1", "on", "t", "true", "y", "yes"}) if (v == x) return true;
    for (auto x : {"0", "off", "f", "false", "n", "no"}) if (v == x) return false;
    invalid(name, "boolean, unable to interpret input");
  }
  V integer(const char* name, const V& def) const {
    auto* s = arg(name);
    if (!s) return def;
    str v = strip(*s), d;
    size_t dot = v.find('.');
    if (dot != str::npos && v.find_first_not_of('0', dot + 1) == str::npos) v.erase(dot);
    for (size_t i = 0; i < v.size(); i++) {
      bool digit = isdigit((unsigned char)v[i]);
      if (v[i] == '_' && i && isdigit((unsigned char)v[i - 1]) && i + 1 < v.size() && isdigit((unsigned char)v[i + 1])) continue;
      if (!digit && !(i == 0 && v.size() > 1 && (v[i] == '-' || v[i] == '+'))) invalid(name, "integer, unable to parse string as an integer");
      d += v[i];
    }
    if (d.empty()) invalid(name, "integer, unable to parse string as an integer");
    errno = 0;
    long long n = strtoll(d.c_str(), nullptr, 10);
    if (errno == ERANGE) throw BadInput{"Python int too large to convert to SQLite INTEGER"};
    return n;
  }
  V number(const char* name, const V& def) const {
    auto* s = arg(name);
    if (!s) return def;
    str v = strip(*s);
    char* e = nullptr;
    double x = strtod(v.c_str(), &e);
    if (v.empty() || *e || v.find_first_of("xXpP") != str::npos || v.find('(') != str::npos) invalid(name, "number, unable to parse string as a number");
    return x;
  }
};

// ------------------------------------------------------------------ the Mac's numbers
double tick_ran = 0, fans_at = -1e9;                    // real clock
void read_fans(double max_age) {
  if (!conf.allow_fanwatch || clock_s() - fans_at < max_age) return;
  fans_at = clock_s();
  guarded("fan readings", [] { core->fan_sample(sys::fan_sample()); });
}

// ------------------------------------------------------------------ background loops
double last_wall = 0, last_mono = 0, slow_at = 0;
long long ticks = 0;
uint64_t timer = 0;
double timer_period = 0;

// One tick of the fan limit. On its own: if it fails, everything it slowed is let go, and the rest of the loop carries on.
void heat_step() {
  if (stopping) return;                                 // on the way out: everything was let go, nothing is slowed again
  if (guarded("fan limit", [] { core->heat_tick(); core->throttle_kick(); })) return;
  guarded("fan limit: release", [] { core->heat_release_all("an error in the fan limit; see logs/coordinator.log"); });
}
// Sample, guard, throttle, schedule. `n`: how many of the original's 2 s ticks this one stands for.
void tick_body(int n = 1) {
  guarded("fast loop", [n] {
    double wall = u::now().d(), mono = u::mono();
    // the monotonic clock stops during sleep; the wall clock does not
    if ((wall - last_wall) - (mono - last_mono) > 20) core->on_wake(fmt("clock gap of %llds", (long long)(wall - last_wall)));
    last_wall = wall; last_mono = mono; tick_ran = clock_s();
    core->check_awake();
    if (core->fan_limit_rpm() || state::listeners(false)) read_fans(1); else read_fans(30);
    V sample = sys::sample(core->gpu_cap["limit_pct"].d() > 0);
    core->guard_tick(sample);
    heat_step();
    core->schedule();
    long long was = ticks;
    ticks += n;
    if (ticks / 3 != was / 3) core->check_jobs();
    if (ticks / 5 != was / 5) core->reap();
    if (ticks / 30 != was / 30) core->periodic_checks();
    if (state::listeners(true)) state::tick(V::obj({{"mac", core->mac_view()}, {"guard", core->guard}, {"heat", core->heat},
                                                    {"cpu_cap", core->cpu_cap}, {"gpu_cap", core->gpu_cap}, {"ts", wall}}));
  });
}
void kaggle_dispatch();
void slow_body() {
  guarded("housekeeping", [] { core->housekeeping(); });      // retention; does nothing more than once an hour
  relay::slow_step([] { guarded("slow loop", kaggle_dispatch); after_work(); });
}

bool open_leases() {
  static uint32_t seen = UINT32_MAX; static bool any = false;
  uint32_t now = state::leases_written();                // (taken as seen only when the answer is there: the query can fail)
  if (seen != now) { any = bool(core->db.count("SELECT 1 FROM leases WHERE status IN ('granted','queued') LIMIT 1")); seen = now; }
  return any;
}
// Nothing moves: no job runs, stops or waits, nothing is leased, nobody looks. What is left is for sessions that expire
// (120 s) and a wake nobody announced: a slow tick does. A bad memory sample ends this at once.
bool quiet() {
  if (!core->mac_awake || state::listeners(false) || open_leases() || core->guard["status"].s() == "tripped" || core->_guard_bad || core->_stops ||
      core->_frozen || core->_stopped_now || core->pending_kaggle || core->throttle_active() || !core->_heat["above"].is_null()) return false;
  static uint32_t seen = UINT32_MAX; static bool any = false;
  uint32_t now = state::jobs_written();
  if (seen != now) {
    any = bool(core->db.count("SELECT 1 FROM jobs WHERE archived_at IS NULL AND state!='finished' AND (state IN ('running','pausing','resuming') "
                              "OR resume_owed=1 OR relaunch_wait=1 OR cancel_requested=1 OR linger_since IS NOT NULL) LIMIT 1"));
    seen = now;
  }
  return !any;
}
double period() { return core->throttle_active() ? 1.0 : quiet() ? QUIET_S : 2.0; }
void tick();
void arm(double in) {
  loop::cancel(timer);
  timer = 0;
  if (!app_running) return;
  timer_period = in;
  timer = loop::after(in, tick);
}
void tick() {
  timer = 0;
  if (!app_running) return;
  tick_body(timer_period > 2 ? (int)(timer_period / 2) : 1);
  // (whatever fails here, a database error for one: the next tick comes, or nobody watches the memory and the jobs any more)
  if (clock_s() - slow_at >= 4.5) { slow_at = clock_s(); guarded("slow loop", slow_body); }
  guarded("after a tick", after_work);
  double next = 2;
  guarded("next tick", [&] { next = period(); });
  arm(next);
}
void retime() { if (timer && timer_period > 2 && period() <= 2) arm(std::max(0.0, std::min(2.0, tick_ran + 2 - clock_s()))); }
// While the tick is slow, whatever looks at the Mac's memory gets a new sample first. One bad sample does not trip the
// guard, but here the ones before it are missing: it is asked twice.
void fresh() {
  double age = clock_s() - tick_ran;
  if (!app_running || timer_period <= 2 || age <= 2) return;
  tick_body();
  if (core->_guard_bad.i() == 1 && age > 4) guarded("guard", [] { core->guard_tick(sys::sample()); });
}

// ------------------------------------------------------------------ Kaggle re-pushes
V kaggle_running = V::obj();
// The job still waits for its re-push: not paused, cancelled or finished since it was queued (and, with `gen`, not resumed
// again since: that is another launch).
V kaggle_wanted(const V& jid, int64_t gen = -1) {
  V j = core->job(jid, false);
  if (!j || j["backend"].s() != "kaggle" || j["state"].s() != "resuming" || j["desired"].s() != "running") return V();
  return gen < 0 || j["launch_gen"].i() == gen ? j : V();
}
// Re-push one Kaggle notebook. The job is read again right before the push and right after it: a pause or cancel that
// arrived in between wins, and a failed push never touches a job that is no longer waiting for it.
void kaggle_repush(const str& jid) {
  V j = kaggle_wanted(jid);
  if (shas(kaggle_running, jid) || !j) return;
  int64_t gen = j["launch_gen"].i();                    // this task pushes this launch and no other (see Core::kaggle_push)
  sadd(kaggle_running, jid);
  auto done = [jid, gen](V ok, str msg) {
    sdel(kaggle_running, jid);
    guarded(("kaggle re-push of " + jid).c_str(), [&] {
      V j = kaggle_wanted(jid, gen);
      if (!j || ok.is_null()) return;                   // called off, or a newer Resume owns the job now
      if (ok.is_str() && ok.s() == "wait") { core->kaggle_wait(jid, (long long)gen, msg); return; }      // not admitted any more: back in the line
      if (!ok) {
        core->_job_update(j, V::obj({{"state", "needs_relaunch"}}), "Kaggle re-push failed for '" + j["label"].s() + "': " + msg, "warn");
        core->release_job_leases(jid, "job stopped");
      } else core->event("Kaggle notebook for '" + j["label"].s() + "' re-pushed with its previous output attached; it reports the step "
                         "it resumes from when it starts", "info", "claude", j["session_id"], j["tab_id"], bool(j["private"]), jid);
    });
    after_work();
  };
  try { core->kaggle_push_async(jid, gen, done); }
  catch (const std::exception& e) { done(false, e.what()); }
  catch (const ApiError& e) { done(false, e.msg); }
}
void kaggle_dispatch() {
  V ids = core->pending_kaggle.copy();
  for (auto& p : ids.kv()) {
    V jid(p.first);
    if (shas(kaggle_running, jid)) continue;            // a newer Resume while a push is under way: it stays queued until that one is done
    kaggle_wanted(jid);                                   // (throws while the database cannot be read: then it stays queued)
    sdel(core->pending_kaggle, jid);
    kaggle_repush(jid.s());
  }
}

// ------------------------------------------------------------------ sleep and wake
struct Sleep { V waiting; double t0 = clock_s(); bool polling = false; std::function<void(V)> done; };
void sleep_poll(std::shared_ptr<Sleep> s) {
  // only a job with a process (mlp.py polls every 3 s) can confirm in time; a job its session runs by hand has no pid and
  // would hold every sleep for the full 20 s
  bool left = false;
  guarded("sleep", [&] { for (auto& id : s->waiting) { V j = core->job(id, false); left = left || (j && j["state"].s() == "pausing" && j["pid"]); } });
  if (left && clock_s() - s->t0 < 20) { loop::after(0.25, [s] { sleep_poll(s); }, 0); return; }
  V states = V::obj();
  guarded("sleep", [&] {
    core->finish_sleep(s->waiting);
    for (auto& id : s->waiting) { V j = core->job(id, false); states.set(id.s(), j ? V(j["state"]) : V()); }
  });
  deferred--;
  s->done(V::obj({{"ok", true}, {"jobs", states}}));
  after_work();
}
// Pause and checkpoint what runs on the Mac before it sleeps. The Mac waits about 30 s for its answer; a slow network at
// lid-close must not eat the time the jobs get to save (6 s for the relay, 20 s in all).
void system_sleep(std::function<void(V)> done) {
  auto s = std::make_shared<Sleep>();
  s->waiting = core->on_sleep();
  s->done = std::move(done);
  deferred++;
  auto go = [s] { if (!s->polling) { s->polling = true; sleep_poll(s); } };
  loop::after(6, go, 0);
  if (!guarded("sleep: relay", [&] { relay::push(true, [go](bool) { go(); }); })) go();
  after_work();
}
V system_wake() {
  V n = core->on_wake("wake notification");
  relay::push(true, nullptr);
  return V::obj({{"ok", true}, {"resumed", n}});
}
void watch_power() {
  if (conf.isolated || getenv("MLP_NO_SLEEPWATCH")) return;            // (a test instance has no say in it)
  sys::watch_power([](std::function<void()> allow) {
    u::log("INFO", "will sleep: checkpointing and pausing Mac jobs");
    if (stopping || !guarded("sleep", [&] { system_sleep([allow](V r) { u::log("INFO", "sleep allowed: " + dumps(r)); allow(); }); })) allow();
  }, [] {
    u::log("INFO", "woke up");
    guarded("wake", [] { system_wake(); });
    after_work();
  });
}

// ------------------------------------------------------------------ /_test (isolated instances with MLP_TEST=1)
void test_step(R& r) {
  V b = r.obj();
  if (b.has("auto")) { bool on = bool(b["auto"]); if (on != app_running && !stopping) { app_running = on; arm(2); } }
  if (b.has("clock_add")) u::clock_offset += b["clock_add"].d();
  if (b.has("wall_add")) u::wall_offset += b["wall_add"].d();
  if (b.has("sample")) sys::test_sample = b["sample"];
  if (b.has("fan")) core->fan_sample(b["fan"]);
  for (int64_t n = b["tick"].i(); n > 0; n--) tick_body();
  for (int64_t n = b["slow"].i(); n > 0; n--) core->housekeeping(true);
  r.ok(V::obj({{"ok", true}, {"now", u::now()}, {"guard", core->guard}, {"heat", core->heat}, {"cpu_cap", core->cpu_cap}, {"gpu_cap", core->gpu_cap}}));
}

// ------------------------------------------------------------------ website
const char* content_type(const str& path) {
  size_t dot = path.rfind('.');
  str e = dot == str::npos || path.find('/', dot) != str::npos ? "" : lower(path.substr(dot + 1));
  struct T { const char *ext, *type; };
  static constexpr T types[] = {
    {"html", "text/html; charset=utf-8"}, {"htm", "text/html; charset=utf-8"}, {"js", "text/javascript; charset=utf-8"}, {"mjs", "text/javascript; charset=utf-8"},
    {"css", "text/css; charset=utf-8"}, {"json", "application/json"}, {"map", "application/json"}, {"svg", "image/svg+xml"}, {"png", "image/png"},
    {"jpg", "image/jpeg"}, {"jpeg", "image/jpeg"}, {"gif", "image/gif"}, {"webp", "image/webp"}, {"avif", "image/avif"},
    {"ico", "image/vnd.microsoft.icon"}, {"woff2", "font/woff2"}, {"woff", "font/woff"}, {"ttf", "font/ttf"}, {"otf", "font/otf"},
    {"webmanifest", "application/manifest+json"}, {"wasm", "application/wasm"}, {"xml", "text/xml; charset=utf-8"}, {"pdf", "application/pdf"},
    {"br", "application/octet-stream"}, {"gz", "application/gzip"}, {"mp3", "audio/mpeg"}, {"mp4", "video/mp4"}, {"wav", "audio/x-wav"}};
  for (auto& t : types) if (e == t.ext) return t.type;
  return "text/plain; charset=utf-8";
}
bool accepts(const Req& q, const char* coding) {
  for (auto& part : split(lower(hdr(q, "accept-encoding")), ',')) {
    auto w = split(part, ';');
    if (strip(w[0]) != coding) continue;
    for (size_t i = 1; i < w.size(); i++) if (str p = strip(w[i]); starts(p, "q=") && atof(p.c_str() + 2) == 0) return false;
    return true;
  }
  return false;
}
void send_file(const R& r, const str& file, struct stat st, const str& path, int status = 200) {
  const Req& q = *r.q;
  const char* type = content_type(file);
  str real = file, extra;
  // Only below /assets/ does the name say what is in the file. Elsewhere (index.html) the compressed one may belong to an older dashboard that a new one was copied over.
  if (starts(path, "/assets/")) for (auto& c : {std::pair{"br", ".br"}, std::pair{"gzip", ".gz"}}) {
    struct stat z;
    if (stat((file + c.second).c_str(), &z) || !S_ISREG(z.st_mode)) continue;
    if (extra.empty()) extra = "Vary: Accept-Encoding\r\n";
    if (real == file && accepts(q, c.first)) { real = file + c.second; st = z; extra += str("Content-Encoding: ") + c.first + "\r\n"; }
  }
  str etag = fmt("\"%llx-%llx%s\"", (long long)st.st_mtimespec.tv_sec * 1000000000LL + st.st_mtimespec.tv_nsec, (long long)st.st_size, real == file ? "" : real.c_str() + file.size() + 1);
  char when[40];
  tm g; gmtime_r(&st.st_mtimespec.tv_sec, &g);
  strftime(when, sizeof when, "%a, %d %b %Y %H:%M:%S GMT", &g);
  extra += "ETag: " + etag + "\r\nLast-Modified: " + when + "\r\n";
  if (starts(path, "/assets/")) extra += "Cache-Control: public, max-age=31536000, immutable\r\n";       // (hashed names)
  else if (ends(file, "/index.html")) extra += "Cache-Control: no-cache\r\n";
  bool same = false;
  if (const str* tags = q.header("if-none-match")) {
    for (auto& t : split(*tags, ',')) { str x = strip(t); if (starts(x, "W/")) x.erase(0, 2); same = same || x == etag; }
  } else if (const str* since = q.header("if-modified-since")) {
    tm t{};
    same = strptime(since->c_str(), "%a, %d %b %Y %H:%M:%S", &t) && timegm(&t) >= st.st_mtimespec.tv_sec;
  }
  if (same && status == 200) return r.res.body("", nullptr, 304, extra);
  int fd = u::open_file(real);
  if (fd < 0) throw std::runtime_error("cannot open " + real);
  auto f = std::shared_ptr<void>(nullptr, [fd](void*) { close(fd); });
  if (st.st_size <= 65536 || status != 200) {
    str s(st.st_size, 0);
    ssize_t n;
    while ((n = read(fd, s.data(), s.size())) < 0 && errno == EINTR) {}
    if (n != (ssize_t)s.size()) throw std::runtime_error("cannot read " + real);      // (a half or empty page would be kept by the browser)
    return r.res.body(std::move(s), type, status, extra);
  }
  r.res.stream(type, [f, fd](str& out) {
    size_t at = out.size();
    out.resize(at + 32768);
    ssize_t n;
    while ((n = read(fd, out.data() + at, 32768)) < 0 && errno == EINTR) {}
    if (n < 0) throw std::runtime_error("cannot read a dashboard file");
    out.resize(at + n);
    return n > 0;
  }, extra);
}
void website(const R& r, bool known_path) {
  const Req& q = *r.q;
  auto detail = [&](int status, const char* what) { r.ok(V::obj({{"detail", what}}), status); };
  static const str dist = conf.base + "/web/dist";
  char root[PATH_MAX], full[PATH_MAX];
  struct stat st;
  if (!realpath(dist.c_str(), root) || stat(root, &st) || !S_ISDIR(st.st_mode)) {
    if (q.path == "/" && q.method == "GET")
      return r.res.text("<body style='background:#0b0d10;color:#ddd;font-family:sans-serif'><h1>ML Progress</h1><p>Coordinator running; dashboard not built yet "
                        "(in the ML Progress folder: cd web &amp;&amp; npm ci &amp;&amp; npm run build).</p></body>", 200, "text/html; charset=utf-8");
    return known_path || q.path == "/" ? detail(405, "Method Not Allowed") : detail(404, "Not Found");
  }
  if (q.method != "GET" && q.method != "HEAD") return detail(405, "Method Not Allowed");
  if (q.path.find('\0') != str::npos) throw BadInput{"embedded null byte"};
  std::vector<str> parts;
  bool outside = false;
  for (auto& p : split(q.path, '/')) {
    if (p.empty() || p == ".") continue;
    if (p != "..") parts.push_back(p); else if (parts.empty()) outside = true; else parts.pop_back();
  }
  auto lookup = [&](const str& rel) {                   // -> found, in `full` and `st`; nothing outside of the folder, also not through a link
    if (!realpath((str(root) + "/" + rel).c_str(), full) || stat(full, &st)) return false;
    return str(full) == root || starts(full, str(root) + "/");
  };
  str rel = join(parts, "/");
  if (!outside && lookup(rel)) {
    if (S_ISREG(st.st_mode)) return send_file(r, full, st, q.path);
    if (S_ISDIR(st.st_mode) && lookup(rel + "/index.html") && S_ISREG(st.st_mode)) {
      if (ends(q.path, "/")) return send_file(r, full, st, q.path);
      str to = "http://" + hdr(q, "host");              // a folder's address ends in "/"
      for (unsigned char c : q.path) if (isalnum(c) || strchr("/-._~!$&'()*+,;=:@", c)) to += (char)c; else to += fmt("%%%02X", c);
      return r.res.body("", nullptr, 307, "Location: " + to + "/\r\n");
    }
  }
  if (lookup("404.html") && S_ISREG(st.st_mode)) return send_file(r, full, st, q.path, 404);
  detail(404, "Not Found");
}

// ------------------------------------------------------------------ routes
struct Route { const char *method, *path; void (*run)(R& r); };       // {} in a path: one segment, r.id
#define DO(...) [](R& r) { Core& c = *core; (void)c; __VA_ARGS__; }
constexpr Route ROUTES[] = {
  {"GET", "/health", DO(r.res.text("ok"))},
  {"GET", "/state", DO(bool compact = r.flag("compact"); fresh(); read_fans(3); state::send_all(c, r.res, compact))},
  {"GET", "/stream", DO(bool compact = r.flag("compact"), delta = r.flag("delta"); fresh(); read_fans(3);
                        state::open(c, r.res, compact, compact && delta, r.text("view", "").s() == "menu"))},
  // sessions
  {"POST", "/sessions", DO(r.ok(c.register_session(r.obj())))},
  {"GET", "/sessions", DO(state::send_part(c, r.res, "sessions"))},
  {"POST", "/sessions/{}/heartbeat", DO(r.ok(c.heartbeat(r.id, r.body())))},
  {"GET", "/sessions/{}/inbox", DO(r.ok(c.inbox(r.id, bool(r.integer("peek", 1)))))},
  {"DELETE", "/sessions/{}", DO(r.ok(c.end_session(r.id)))},
  {"POST", "/sessions/{}/priority", DO(r.ok(c.set_priority(r.id, r.field("priority"))))},
  {"POST", "/sessions/{}/notes", DO(r.ok(c.add_note(r.id, r.field("text"))))},
  {"POST", "/sessions/{}/commands", DO(V b = r.obj(); fresh(); r.ok(c.add_command(r.id, b)))},
  {"POST", "/sessions/{}/pause", DO(r.ok(c.pause_session(r.id)))},
  {"POST", "/sessions/{}/resume", DO(fresh(); r.ok(c.resume_session(r.id)))},
  {"POST", "/capacity", DO(r.ok(c.set_capacity(r.obj())))},
  // tabs
  {"POST", "/tabs", DO(r.ok(c.create_tab(r.obj())))},
  {"GET", "/tabs", DO(state::send_part(c, r.res, "tabs"))},
  {"GET", "/tabs/{}", DO(c.tab(r.id); r.ok(state::tab(c, r.id)))},
  {"DELETE", "/tabs/{}", DO(c.tab(r.id); for (auto t : {"recaps", "decisions", "baselines", "panels"}) c.db.x(str("DELETE FROM ") + t + " WHERE tab_id=?", {r.id});
                            c.db.x("DELETE FROM tabs WHERE id=?", {r.id}); c.changed(); r.ok(V::obj({{"ok", true}})))},
  {"PUT", "/tabs/{}/idea", DO(r.ok(c.set_idea(r.id, r.body())))},
  {"PUT", "/tabs/{}/plan", DO(r.ok(c.set_plan(r.id, r.body())))},
  {"PUT", "/tabs/{}/health", DO(r.ok(c.set_health(r.id, r.body())))},
  {"PUT", "/tabs/{}/facts", DO(r.ok(c.set_facts(r.id, r.body())))},
  {"POST", "/tabs/{}/recap", DO(r.ok(c.add_recap(r.id, r.body())))},
  {"POST", "/decisions", DO(r.ok(c.add_decision(r.obj())))},
  // jobs
  {"POST", "/jobs", DO(r.ok(c.create_job(r.obj())))},
  {"GET", "/job-history", DO(V limit = r.integer("limit", 30); r.ok(c.job_history(r.text("kind", "finished"), r.text("q", ""), r.text("outcome", ""),
                             r.text("cursor", ""), limit, r.text("tab_id", ""))))},
  // A missing or malformed confirmation never applies changes.
  {"POST", "/jobs/cleanup", DO(V b = r.obj(); r.ok(c.archive_orphans(!(b["apply"].is_bool() && b["apply"]))))},
  {"POST", "/jobs/{}/restore", DO(r.ok(c.restore_archived(r.id)))},
  {"PUT", "/jobs/{}/explanation", DO(r.ok(c.explain_job(r.id, r.obj())))},
  {"GET", "/jobs", DO(V state = r.text("state", V()), before = r.number("before", V()), limit = r.integer("limit", V());
                      if (state.is_null() && before.is_null() && limit.is_null()) state::send_part(c, r.res, "jobs");
                      else r.ok(c.jobs_page(state, before, limit)))},
  {"GET", "/jobs/{}", DO(r.ok(c.job_view(c.job(r.id))))},       // one row, same shape as in the state
  {"GET", "/jobs/{}/details", DO(V before = r.integer("before", V()), limit = r.integer("limit", 20); r.ok(c.job_details(r.id, before, limit)))},
  {"POST", "/jobs/{}/pause", DO(r.ok(c.request_pause(r.id, r.reason())))},
  {"POST", "/jobs/{}/stop", DO(r.ok(c.request_stop(r.id, r.reason())))},
  {"POST", "/jobs/{}/resume", DO(fresh(); r.ok(c.request_resume(r.id)))},
  {"POST", "/pause-all", DO(r.ok(c.pause_all()))},
  {"POST", "/resume-all", DO(fresh(); r.ok(c.resume_all()))},
  {"POST", "/jobs/{}/state", DO(r.ok(c.report_state(r.id, r.body())))},
  {"POST", "/jobs/{}/progress", DO(r.ok(c.progress(r.id, r.obj())))},
  {"GET", "/jobs/{}/control", DO(r.ok(c.control(c.job(r.id))))},
  {"POST", "/jobs/{}/stop-after-epoch", DO(r.ok(c.stop_after_epoch(r.id)))},
  // "Stop after next save": pauses the job and frees its RAM right after its next checkpoint lands
  {"POST", "/jobs/{}/stop-after-save", DO(r.ok(c.stop_after_save(r.id)))},
  {"POST", "/jobs/{}/cancel", DO(r.ok(c.cancel(r.id)))},
  // leases
  {"POST", "/leases", DO(V b = r.obj(); fresh(); r.ok(c.request_lease(b)))},
  {"GET", "/leases", DO(V rows = c.db.q("SELECT * FROM leases WHERE status IN ('granted','queued') ORDER BY created_at");
                        for (V l : rows) l.set("waiting_since", l["status"].s() == "queued" ? V(l["created_at"]) : V());
                        r.ok(rows))},
  {"POST", "/leases/{}/claim", DO(r.ok(c.claim_lease(r.id, r.obj())))},
  {"DELETE", "/leases/{}", DO(r.ok(c.release_lease(r.id)))},
  // records
  {"POST", "/events", DO(r.ok(c.add_event(r.obj())))},
  {"GET", "/events", DO(V limit = r.integer("limit", 100), tab = r.text("tab_id", V());
                        if (tab) state::send_rows(c, r.res, "SELECT * FROM events WHERE tab_id=? ORDER BY id DESC LIMIT ?", {tab, limit});
                        else state::send_rows(c, r.res, "SELECT * FROM events ORDER BY id DESC LIMIT ?", {limit}))},
  {"POST", "/metrics", DO(r.ok(c.add_metrics(r.body())))},
  {"GET", "/metrics", DO(str sql = "SELECT * FROM metrics WHERE 1=1"; Args args; V limit = r.integer("limit", 5000);
                         for (auto k : {"run", "name", "tab_id"}) if (V v = r.text(k, V()); v) { sql += str(" AND ") + k + "=?"; args.push_back(v); }
                         args.push_back(limit); state::send_rows(c, r.res, sql + " ORDER BY step LIMIT ?", args))},
  {"POST", "/versions", DO(r.ok(c.add_version(r.obj())))},
  {"POST", "/baselines", DO(r.ok(c.add_baseline(r.obj())))},
  {"POST", "/panels", DO(r.ok(c.upsert_panel(r.obj())))},
  {"DELETE", "/panels/{}", DO(c.db.x("DELETE FROM panels WHERE panel_id=?", {r.id}); c.changed(); r.ok(V::obj({{"ok", true}})))},
  {"GET", "/settings", DO(r.ok(c.settings()))},
  {"PUT", "/settings", DO(r.ok(c.update_settings(r.body())))},
  // the Mac
  {"POST", "/system/sleep", DO(Res res = r.res; system_sleep([res](V v) { res.json(v); }))},
  {"POST", "/system/wake", DO(r.ok(system_wake()))},
  // publishing (manual only)
  {"POST", "/publish", DO(Res res = r.res; relay::publish([res](V v) { int st = (int)v["status"].i(200); v.pop("status"); res.json(v, st); }))},
  {"GET", "/publish/preview", DO(r.ok(c.public_snapshot()); sys::relieve())},
};
#undef DO
bool matches(const char* pat, const str& path, str& id) {
  const char* open = strchr(pat, '{');
  if (!open) return path == pat;
  size_t head = open - pat, tail = strlen(open + 2);
  if (path.size() <= head + tail || path.compare(0, head, pat, head) || path.compare(path.size() - tail, tail, open + 2)) return false;
  id = path.substr(head, path.size() - head - tail);
  return id.find('/') == str::npos;
}
void route(R& r) {
  const Req& q = *r.q;
  if (q.over && (q.method == "GET" || q.method == "DELETE" || q.method == "HEAD")) throw ApiError{413, "request body larger than 2 MB"};
  bool known = false;
  for (auto& x : ROUTES) {
    if (!matches(x.path, q.path, r.id)) continue;
    if (q.method == x.method) return x.run(r);
    known = true;
  }
  if (conf.test && q.path == "/_test" && q.method == "POST") return test_step(r);
  website(r, known);
}
}  // namespace

void app_handle(std::shared_ptr<Req> req, Res res) {
  requested = clock_s();
  if (refused(*req)) return res.text("forbidden: the coordinator only accepts local requests", 403);
  R r{req, res, ""};
  try { route(r); }
  catch (const ApiError& e) { res.json(V::obj({{e.status == 422 ? "detail" : "error", e.msg}}), e.status); }
  catch (const BadInput& e) {
    u::log("WARNING", "bad input on " + req->method + " " + req->path + ": " + e.msg);
    res.json(V::obj({{"error", "bad input: " + usub(e.msg, 0, 200)}}), 400);
  }
  catch (const JsonError& e) { res.json(V::obj({{"error", "bad input: " + usub(e.msg, 0, 200)}}), 400); }
  catch (const std::exception& e) {
    u::log("ERROR", req->method + " " + req->path + ": " + e.what());
    res.json(V::obj({{"error", "internal error (see logs/coordinator.log)"}}), 500);
  }
  guarded("after a request", after_work);
}

void app_start(Core& c) {
  core = &c;
  state::watch(c);
  relay::start(c);
  c.db.x("UPDATE sessions SET last_heartbeat=? WHERE status='active'", {u::now()});      // restart grace
  c.on_startup();                                       // relay marks and queued Kaggle pushes only lived in memory
  guarded("housekeeping", [&] { c.housekeeping(true); });
  // (coming back on demand after an idle exit is not news: the activity feed would fill up with it)
  if (V left = c.db.kv_get("idle_exit")) {
    c.db.x("DELETE FROM kv WHERE key='idle_exit'");
    if (left.is_obj() && left["guard"] == V("watch")) c.guard.set("status", "watch");      // (neither is what the guard said before)
    guarded("old alerts", [&] { c.periodic_checks(); });                                  // nobody took them down meanwhile
    // Nobody watched the memory meanwhile, and no job was there to fill it: the swap in use now is the new baseline (else the
    // guard would stop the job that is about to start for what others did), and the guard has its verdict before the request
    // that started this process is admitted. One bad sample does not trip it, so it is asked twice.
    guarded("guard", [&] {
      if (c.db.count("SELECT 1 FROM jobs WHERE archived_at IS NULL AND state!='finished' LIMIT 1")) return;
      c.db.x("DELETE FROM kv WHERE key='swap_baseline_mb'");
      c.guard_tick(sys::sample());
      if (c._guard_bad.i() == 1) c.guard_tick(sys::sample());
    });
  } else c.event(fmt("Coordinator started (pid %d)", (int)getpid()));
  c.heat_live = true;                                   // the real thing: keep a watchdog for whatever the fan limit slows
  last_wall = u::now().d(); last_mono = u::mono();
  requested = tick_ran = clock_s();
  slow_at = clock_s();
  app_running = true;
  watch_power();
  after_work();
  arm(2);
}

void app_stopping() {
  if (stopping || !core) return;
  stopping = true;
  app_running = false;
  loop::cancel(timer);
  timer = 0;
  state::close_all();                                   // a dashboard's stream never ends by itself
  guarded("fan limit: release on exit", [] { core->heat_shutdown(); });
}

// Sessions that still count as active keep the process: they expire by its clock (120 s after their last heartbeat), and a
// start would give them another 120 s.
bool app_idle() {
  if (!core || !app_running || deferred || clock_s() - requested < 60 || state::listeners(true) || loop::children()) return false;
  if (!quiet() || core->_throttled || core->_tier3 || kaggle_running || relay::busy()) return false;
  if (core->fan_limit_rpm()) return false;              // it also holds for what runs without us (agents' own processes): somebody must watch the fans
  bool idle = false;
  guarded("idle", [&] {
    idle = !core->db.count("SELECT 1 FROM jobs WHERE archived_at IS NULL AND state!='finished' LIMIT 1") &&
           !core->db.count("SELECT 1 FROM sessions WHERE status='active' LIMIT 1") && !relay::wanted();
  });
  return idle;
}
double app_next_due() {
  double due = -1;
  if (core) guarded("next due", [&] {
    V t = core->db.count("SELECT MIN(last_heartbeat) FROM sessions WHERE status='active'");
    if (!t.is_null()) due = std::max(0.0, t.d() + HEARTBEAT_TIMEOUT_S - u::now().d());
  });
  return due;
}
