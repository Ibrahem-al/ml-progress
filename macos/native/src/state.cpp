// The state as the API and the dashboard see it (core.py: build_state, job_view, jobs_page, job_details, job_history),
// written row by row, and the live feeds: full frames, patches of what changed, the menu bar's few numbers.
#include "app.h"
#include "sys.h"
#include <algorithm>
#include <coroutine>
#include <ctime>
#include <exception>
#include <sqlite3.h>
#include <unistd.h>

namespace {
// ------------------------------------------------------------------ what was written, per table
enum { SESSIONS, TABS, RECAPS, DECISIONS, JOBS, LEASES, EVENTS, METRICS, VERSIONS, BASELINES, PANELS, FLAGS, CAPACITY, TABLES };
const char* const TABLE[TABLES] = {"sessions", "tabs", "recaps", "decisions", "jobs", "leases", "events", "metrics", "versions",
                                   "baselines", "panels", "flags", "capacity"};
uint32_t written[TABLES];
void on_write(void*, int, const char*, const char* table, sqlite3_int64) {
  for (int i = 0; i < TABLES; i++) if (!strcmp(table, TABLE[i])) { written[i]++; return; }
}
DB* own = nullptr;                         // the connection that writes
void look_for_others() noexcept;           // counts what other programs have written as well
double clock_s() { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW) * 1e-9; }      // (not the test clock)

struct Hash {                              // FNV-1a
  uint64_t h = 0xcbf29ce484222325;
  void add(const str& s) { for (unsigned char c : s) h = (h ^ c) * 0x100000001b3; h = (h ^ 0xff) * 0x100000001b3; }
};
uint64_t hash(const str& s) { Hash h; h.add(s); return h.h; }

// ------------------------------------------------------------------ rows without building lists
struct Stmt {
  DB& db; sqlite3_stmt* s; std::vector<Key> cols;
  Stmt(DB& d, const str& sql, const Args& a = {}) : db(d), s(d.prep(sql, a)) {}
  Stmt(const Stmt&) = delete;
  ~Stmt() { sqlite3_finalize(s); }
  bool step() { int rc = sqlite3_step(s); db.check(rc); return rc == SQLITE_ROW; }
  V row() { return DB::row(s, cols); }
  str text(int c) { return DB::text(s, c); }
  bool by(int64_t id) { sqlite3_reset(s); DB::bind(s, 1, (long long)id); return step(); }
  void with(int n, const str& t) { sqlite3_reset(s); DB::bind(s, n, t); }
};
// Sorting whole rows would hold all of them at once: the order comes from the row ids, the rows are read one by one.
std::vector<int64_t> ids(DB& db, const str& sql, const Args& a = {}) {
  std::vector<int64_t> o;
  Stmt s(db, sql, a);
  while (s.step()) o.push_back(sqlite3_column_int64(s.s, 0));
  return o;
}
using Pairs = std::vector<std::pair<str, str>>;
Pairs pairs(DB& db, const str& sql, const Args& a = {}) {
  Pairs o;
  Stmt s(db, sql, a);
  while (s.step()) o.emplace_back(s.text(0), s.text(1));
  return o;
}

// ------------------------------------------------------------------ sections of the state
// Where a section goes: JSON text, a value, or each row of a list to a function.
struct Sink {
  str* out = nullptr;
  V* val = nullptr;
  std::function<void(const V&)> each;
  size_t lim = SIZE_MAX;                   // a section pauses when this much text has gathered
  bool first = true;
  void open(char c) { first = true; if (val) *val = c == '[' ? V::arr() : V::obj(); else if (out) *out += c; }
  void close(char c) { if (!val && out) *out += c; }
  void comma() { if (!first) *out += ','; first = false; }
  void item(const V& v) {
    if (each) return each(v);
    if (val) return val->push(v);
    comma(); dump_to(*out, v);
  }
  void entry(const str& k, const V& v) {
    if (val) { val->set(k, v); return; }
    comma(); dump_to(*out, V(k)); *out += ':'; dump_to(*out, v);
  }
  void value(const V& v) { if (val) *val = v; else dump_to(*out, v); }
  bool full() const { return out && out->size() >= lim; }
};
// A section is a coroutine: it can stop between two rows and go on when the client has taken what there was.
struct Gen {
  struct promise_type {
    std::exception_ptr e;
    Gen get_return_object() { return Gen(std::coroutine_handle<promise_type>::from_promise(*this)); }
    std::suspend_always initial_suspend() noexcept { return {}; }
    std::suspend_always final_suspend() noexcept { return {}; }
    std::suspend_always yield_value(int) noexcept { return {}; }
    void return_void() {}
    void unhandled_exception() { e = std::current_exception(); }
  };
  std::coroutine_handle<promise_type> h;
  explicit Gen(std::coroutine_handle<promise_type> h) : h(h) {}
  Gen(Gen&& g) noexcept : h(g.h) { g.h = nullptr; }
  Gen(const Gen&) = delete;
  ~Gen() { if (h) h.destroy(); }
  bool next() {                            // -> false: finished
    h.resume();
    if (h.promise().e) std::rethrow_exception(h.promise().e);
    return !h.done();
  }
  void run() { while (next()) {} }
};
struct Ctx {
  Core& c; DB& db; bool compact; double t; Sink out;
  double due = 1e300;                      // when this section changes although nothing is written
};

const char* const COMPACT_LAST = "SELECT %s FROM jobs WHERE archived_at IS NULL AND state='finished' "
                                 "ORDER BY COALESCE(ended_at,updated_at,created_at) DESC,id DESC LIMIT 20";
str last_finished(const char* what) { return replace_all(COMPACT_LAST, "%s", what); }
const char* const FULL_JOBS = "archived_at IS NULL AND (state != 'finished' OR updated_at > ?)";

Gen sec_sessions(Ctx& x) {
  DB& db = x.db;
  Pairs jobs, tabs = pairs(db, "SELECT session_id, id FROM tabs ORDER BY created_at");
  std::vector<int64_t> rows;
  if (x.compact) {
    // Keep context for current work even when its owner has signed off. Old inactive sessions without work are
    // looked up with their runs in History.
    rows = ids(db, "SELECT rowid FROM sessions WHERE status='active' OR last_heartbeat>? OR id IN (SELECT session_id FROM tabs) "
                   "OR id IN (SELECT session_id FROM jobs WHERE archived_at IS NULL AND state!='finished') "
                   "OR id IN (SELECT session_id FROM leases WHERE status IN ('granted','queued')) "
                   "OR id IN (" + last_finished("session_id") + ") ORDER BY created_at", {x.t - 3600});
    jobs = pairs(db, "SELECT session_id, id FROM jobs WHERE archived_at IS NULL AND state!='finished' ORDER BY created_at DESC");
    for (auto& j : pairs(db, last_finished("session_id, id"))) jobs.push_back(j);
  } else rows = ids(db, "SELECT rowid FROM sessions WHERE status != 'ended' OR ended_at > ? ORDER BY created_at", {x.t - 86400});
  Stmt one(db, "SELECT * FROM sessions WHERE rowid=?", {0});
  Stmt held(db, "SELECT id FROM leases WHERE session_id=? AND status='granted' ORDER BY created_at, rowid", {""});
  Stmt theirs(db, str("SELECT id FROM jobs WHERE session_id=? AND ") + FULL_JOBS + " ORDER BY created_at DESC, rowid", {"", x.t - 7 * 86400.0});
  x.out.open('[');
  for (int64_t id : rows) {
    if (!one.by(id)) continue;
    V s = one.row(), l = V::arr(), j = V::arr(), t = V::arr();
    const str& sid = s["id"].s();
    for (held.with(1, sid); held.step();) l.push(held.text(0));
    if (x.compact) { for (auto& p : jobs) if (p.first == sid) j.push(p.second); }
    else for (theirs.with(1, sid); theirs.step();) j.push(theirs.text(0));
    for (auto& p : tabs) if (p.first == sid) t.push(p.second);
    s.set("leases", l); s.set("jobs", j); s.set("tab_ids", t);
    if (x.compact && s["last_heartbeat"].d() > x.t - 3600) x.due = std::min(x.due, s["last_heartbeat"].d() + 3600);
    x.out.item(s);
    if (x.out.full()) co_yield 0;
  }
  x.out.close(']');
}

V baseline_view(const V& b) {
  V d = b["data"] ? b["data"].copy() : V::obj();
  for (auto k : {"id", "tab_id", "session_id", "source", "private", "created_at"}) d.set(k, b[k]);
  return d;
}
struct Children {                          // rows of a table by tab: only their ids are kept
  std::vector<std::pair<str, int64_t>> all; Stmt one;
  Children(DB& db, const str& table) : one(db, "SELECT * FROM " + table + " WHERE rowid=?", {0}) {
    Stmt s(db, "SELECT tab_id, rowid FROM " + table + " ORDER BY created_at");
    while (s.step()) all.emplace_back(s.text(0), sqlite3_column_int64(s.s, 1));
  }
  V of(const str& tab, bool baselines = false) {
    V o = V::arr();
    for (auto& p : all) if (p.first == tab && one.by(p.second)) o.push(baselines ? baseline_view(one.row()) : one.row());
    return o;
  }
};
Gen sec_tabs(Ctx& x) {
  Children recaps(x.db, "recaps"), decisions(x.db, "decisions"), baselines(x.db, "baselines");
  Stmt one(x.db, "SELECT * FROM tabs WHERE rowid=?", {0});
  x.out.open('[');
  for (int64_t id : ids(x.db, "SELECT rowid FROM tabs ORDER BY created_at")) {
    if (!one.by(id)) continue;
    V t = one.row();
    const str tid = t["id"].s();
    for (auto k : {"plan", "health", "facts"}) if (!t[k]) t.set(k, V::arr());
    t.set("recap", recaps.of(tid)); t.set("decisions", decisions.of(tid)); t.set("baselines", baselines.of(tid, true));
    x.out.item(t);
    if (x.out.full()) co_yield 0;
  }
  x.out.close(']');
}

bool slowed(Core& c) { return bool(c._throttled) || bool(c._frozen); }
Gen sec_jobs(Ctx& x) {
  std::vector<int64_t> rows;
  if (x.compact) {
    rows = ids(x.db, "SELECT rowid FROM jobs WHERE archived_at IS NULL AND state!='finished' ORDER BY created_at DESC");
    for (int64_t id : ids(x.db, last_finished("rowid"))) rows.push_back(id);
    for (auto& p : x.c._frozen.kv())       // (what is held stopped is never left out, however long ago it ended)
      for (int64_t id : ids(x.db, "SELECT rowid FROM jobs WHERE id=?", {p.first.s()})) if (std::find(rows.begin(), rows.end(), id) == rows.end()) rows.push_back(id);
    if (slowed(x.c)) x.due = 0;            // (how far a job is slowed is not in the database)
  } else rows = ids(x.db, str("SELECT rowid FROM jobs WHERE ") + FULL_JOBS + " ORDER BY created_at DESC, rowid", {x.t - 7 * 86400.0});
  Stmt one(x.db, "SELECT * FROM jobs WHERE rowid=?", {0});
  Stmt reserved(x.db, "SELECT 1 FROM leases WHERE job_id=? AND status IN ('queued','granted')", {""});
  x.out.open('[');
  for (int64_t id : rows) {
    if (!one.by(id)) continue;
    V j = x.c.job_view(one.row());
    const str& st = j["state"].s();
    if ((st == "running" || st == "pausing") && j["backend"].s() == "mac" && !j["pid"] && !j["launch_pgid"]) {
      reserved.with(1, j["id"].s());
      if (!reserved.step()) {
        // A disconnected launcher is not proof of either execution or completion.
        double heard = std::max(j["last_progress_at"].d(), j["created_at"].d());
        if (x.t - heard > HEARTBEAT_TIMEOUT_S) j.set("unverified", true);
        else x.due = std::min(x.due, heard + HEARTBEAT_TIMEOUT_S);
      }
    }
    if (x.compact) Core::_dashboard_job(j);
    x.out.item(j);
    if (x.out.full()) co_yield 0;
  }
  x.out.close(']');
}

Gen sec_leases(Ctx& x) {
  Stmt one(x.db, "SELECT * FROM leases WHERE rowid=?", {0});
  x.out.open('[');
  for (int64_t id : ids(x.db, "SELECT rowid FROM leases WHERE status IN ('granted','queued') OR released_at > ? ORDER BY created_at", {x.t - 3600})) {
    if (!one.by(id)) continue;
    V l = one.row();
    const str& st = l["status"].s();
    l.set("waiting_since", st == "queued" ? V(l["created_at"]) : V());
    if (st != "queued" && st != "granted") x.due = std::min(x.due, l["released_at"].d() + 3600);
    x.out.item(l);
    if (x.out.full()) co_yield 0;
  }
  x.out.close(']');
}

// A list that is just the rows of a query; `fix` may change each row.
Gen sec_rows(Ctx& x, const char* order, const char* table, V (*fix)(const V&)) {
  Stmt one(x.db, str("SELECT * FROM ") + table + " WHERE rowid=?", {0});
  x.out.open('[');
  for (int64_t id : ids(x.db, str("SELECT rowid FROM ") + table + " " + order)) {
    if (!one.by(id)) continue;
    x.out.item(fix ? fix(one.row()) : one.row());
    if (x.out.full()) co_yield 0;
  }
  x.out.close(']');
}
V version_view(const V& v_) { V v = v_; v.set("where", v.pop("where_")); return v; }
Gen sec_events(Ctx& x) { return sec_rows(x, "ORDER BY id DESC LIMIT 200", "events", nullptr); }
Gen sec_flags(Ctx& x) { return sec_rows(x, "WHERE resolved_at IS NULL ORDER BY id DESC", "flags", nullptr); }
Gen sec_versions(Ctx& x) { return sec_rows(x, "ORDER BY created_at DESC LIMIT 500", "versions", version_view); }
Gen sec_baselines(Ctx& x) { return sec_rows(x, "ORDER BY created_at", "baselines", baseline_view); }
Gen sec_panels(Ctx& x) { return sec_rows(x, "ORDER BY updated_at", "panels", nullptr); }

Gen sec_metrics(Ctx& x) {
  int64_t top;
  V keys = x.c.metric_keys_since(Core::NO_ID, top);
  x.out.open('{');
  for (auto& k : keys) {
    V m = x.c.metric_one(k[0].s(), k[1].s());
    if (m) x.out.entry(k[0].s() + "|" + k[1].s(), m);
    if (x.out.full()) co_yield 0;
  }
  x.out.close('}');
}

// Everything that is one value
enum Kind { SERVER, PLATFORM, MAC, GUARD, HEAT, MAC_HISTORY, CPU_CAP, GPU_CAP, CLOUD, SETTINGS, S_SESSIONS, S_TABS, S_JOBS, S_LEASES, HISTORY,
            QUEUE, S_EVENTS, S_FLAGS, S_VERSIONS, S_BASELINES, S_PANELS, S_METRICS, KINDS };
V server_view(Core& c, DB& db, double t) {
  double rss = sys::rss_mb();
  V site = c.settings()["public_site_url"], started = c.started_at;
  return V::obj({{"version", VERSION}, {"started_at", started}, {"pid", (int)getpid()}, {"rss_mb", rss > 0 ? V(round_nd(rss, 1)) : V()},
                 {"uptime_s", (long long)llrint(t - started.d())}, {"relay_quarantined", db.count("SELECT COUNT(*) FROM quarantine")},
                 {"mac_awake", c.mac_awake}, {"last_wake_at", c.last_wake_at}, {"public", false},
                 {"publish", V::obj({{"last_at", c.publish["last_at"]}, {"last_ok", c.publish["last_ok"]}, {"last_error", c.publish["last_error"]},
                                     {"site_url", site}, {"configured", bool(site)}})}});
}
V value_of(int k, Ctx& x) {
  Core& c = x.c;
  switch (k) {
    case SERVER: return server_view(c, x.db, x.t);
    case PLATFORM: return "macos";            // (the Python version also runs on Windows and Linux)
    case MAC: return c.mac_view();
    case GUARD: return c.guard;
    case HEAT: return c.heat;
    case MAC_HISTORY: return x.compact && c.mac_history ? V(c.mac_history) : V::arr();
    case CPU_CAP: return c.cpu_cap;
    case GPU_CAP: return c.gpu_cap;
    case SETTINGS: return c.settings();
    case CLOUD: {
      V caps = V::obj({{"colab", V()}, {"kaggle", V()}});
      for (V r : x.db.q("SELECT * FROM capacity")) {
        const str& b = r["backend"].s();
        if (!caps.has(b)) continue;
        V d = r["data"] ? r["data"].copy() : V::obj();
        d.set("session_id", r["session_id"]); d.set("private", bool(r["private"]));
        caps.set(b, d);
      }
      return caps;
    }
    case HISTORY:
      return x.db.one("SELECT (SELECT COUNT(*) FROM jobs WHERE state='finished' AND archived_at IS NULL) AS finished, "
                      "(SELECT COUNT(*) FROM jobs WHERE archived_at IS NOT NULL) AS archived, "
                      "(SELECT MAX(archived_at) FROM jobs) AS last_archive_at");
    case QUEUE: return c.queue(&x.db);
  }
  return V();
}

#define W(t) (1u << t)
struct Section {
  const char* key;
  Gen (*gen)(Ctx&);                        // a list or dict written row by row, or null: value_of()
  uint32_t from;                           // tables it is made of; 0: kept in memory, looked at every time
};
const Section SECTION[KINDS] = {
  {"server", nullptr, 0}, {"platform", nullptr, 0}, {"mac", nullptr, 0}, {"guard", nullptr, 0}, {"heat", nullptr, 0}, {"mac_history", nullptr, 0},
  {"cpu_cap", nullptr, 0}, {"gpu_cap", nullptr, 0}, {"cloud", nullptr, W(CAPACITY)}, {"settings", nullptr, 0},
  {"sessions", sec_sessions, W(SESSIONS) | W(TABS) | W(LEASES) | W(JOBS)}, {"tabs", sec_tabs, W(TABS) | W(RECAPS) | W(DECISIONS) | W(BASELINES)},
  {"jobs", sec_jobs, W(JOBS) | W(LEASES)}, {"leases", sec_leases, W(LEASES)}, {"history", nullptr, W(JOBS)},
  {"queue", nullptr, W(LEASES) | W(SESSIONS)}, {"events", sec_events, W(EVENTS)}, {"flags", sec_flags, W(FLAGS)},
  {"versions", sec_versions, W(VERSIONS)}, {"baselines", sec_baselines, W(BASELINES)}, {"panels", sec_panels, W(PANELS)},
  {"metrics", sec_metrics, W(METRICS)}};
#undef W

Gen all_sections(Ctx& x) {
  *x.out.out += '{';
  for (int k = 0; k < KINDS; k++) {
    *x.out.out += k ? ",\"" : "\""; *x.out.out += SECTION[k].key; *x.out.out += "\":";
    if (SECTION[k].gen) { Gen g = SECTION[k].gen(x); while (g.next()) co_yield 0; }
    else x.out.value(value_of(k, x));
    if (x.out.full()) co_yield 0;
  }
  *x.out.out += '}';
}

// ------------------------------------------------------------------ long answers
constexpr size_t PIECE = 32 << 10;
constexpr double STALL_S = 30;             // a client that takes nothing for this long loses its stream (and its read transaction)
struct Answer {                            // its own reader connection, one read transaction from the first piece to the last
  std::unique_ptr<DB> db; std::unique_ptr<ReadTx> tx;
  Ctx x; str buf; std::unique_ptr<Gen> g; double at = clock_s(); bool dropped = false;
  explicit Answer(Core& c, bool compact)
      : db(new DB(c.db.path, true)), tx(new ReadTx(*db)), x{c, *db, compact, u::now().d(), {}} { x.out.out = &buf; x.out.lim = PIECE; }
  void close() { g.reset(); tx.reset(); db.reset(); }
  bool more(str& out) {                    // -> false: that was the last piece
    at = clock_s();
    if (dropped) throw std::runtime_error("the client had stopped reading");      // (cuts the connection: the answer is not whole)
    bool on;
    try { on = g->next(); }
    catch (...) { close(); throw; }
    out += buf;
    buf.clear();
    if (!on) close();
    return on;
  }
};
std::vector<std::weak_ptr<Answer>> answers;
bool watching = false;
void watch_answers() {
  if (watching) return;
  watching = true;
  loop::after(10, [] {
    watching = false;
    std::erase_if(answers, [](auto& w) { auto a = w.lock(); return !a || !a->g; });
    for (auto& w : answers) if (auto a = w.lock(); a && clock_s() - a->at > STALL_S) { a->close(); a->dropped = true; }
    if (!answers.empty()) watch_answers();
  });
}
void watch_answer(const std::shared_ptr<Answer>& a) {
  answers.push_back(a);
  watch_answers();
}
// The first piece is made here, so that what fails at once is a 500 and what is short goes out whole.
void answer(Res res, const std::shared_ptr<Answer>& a) {
  str first;
  if (!a->more(first)) return res.body(std::move(first), "application/json");
  watch_answer(a);
  auto head = std::make_shared<str>(std::move(first));
  res.stream("application/json", [head, a](str& out) {
    if (!head->empty()) { out += *head; str().swap(*head); return true; }
    return a->more(out);
  });
}
Gen rows_of(Ctx& x, str sql, Args args) {
  Stmt s(x.db, sql, args);
  x.out.open('[');
  while (s.step()) { x.out.item(s.row()); if (x.out.full()) co_yield 0; }
  x.out.close(']');
}
}  // namespace

namespace state {
void watch(Core& c) { own = &c.db; sqlite3_update_hook(c.db.h, on_write, nullptr); look_for_others(); }
uint32_t jobs_written() { look_for_others(); return written[JOBS]; }
uint32_t leases_written() { look_for_others(); return written[LEASES]; }
void send_all(Core& c, Res res, bool compact) {
  auto a = std::make_shared<Answer>(c, compact);
  a->g.reset(new Gen(all_sections(a->x)));
  answer(res, a);
}
void send_part(Core& c, Res res, const char* key) {
  auto a = std::make_shared<Answer>(c, false);
  for (auto& s : SECTION) if (!strcmp(s.key, key)) a->g.reset(new Gen(s.gen(a->x)));
  answer(res, a);
}
void send_rows(Core& c, Res res, const str& sql, const Args& args) {
  auto a = std::make_shared<Answer>(c, false);
  a->g.reset(new Gen(rows_of(a->x, sql, args)));
  answer(res, a);
}
V tab(Core& c, const str& tid) {
  V found;
  ReadTx tx(c.rdb);
  Ctx x{c, c.rdb, false, u::now().d(), {}};
  x.out.each = [&](const V& t) { if (t["id"].s() == tid && !found) found = t; };
  sec_tabs(x).run();
  return found;
}
}  // namespace state

// Full API state, or the dashboard's live subset, as one value. (GET /state and the streams never build it: see above.)
V Core::build_state(const V& compact) {
  V o = V::obj();
  ReadTx tx(rdb);
  for (int k = 0; k < KINDS; k++) {
    Ctx x{*this, rdb, bool(compact), u::now().d(), {}};
    V v;
    x.out.val = &v;
    if (SECTION[k].gen) SECTION[k].gen(x).run(); else v = value_of(k, x).copy();
    o.set(SECTION[k].key, v);
  }
  return o;
}

// A job row as the local state and GET /jobs show it: with its progress (0-1), how far the fan limit slows it, when it
// ended (for a job that finished before that was recorded: its last change) and, only while its relaunch waits, since when.
V Core::job_view(const V& j_) {
  V j = j_;
  j.set("progress", job_progress(j));
  j.pop("process_db");
  V id = j["id"], slow = throttle_of(id);
  j.set("throttle", slow);
  if (slow) j.set("throttle_reasons", throttle_reasons(id));
  bool finished = j["state"].s() == "finished";
  j.set("frozen", shas(_frozen, id));
  j.set("stop_after_save", bool(j["stop_after_epoch"]));       // "Stop after next save" (local only)
  j.set("relaunches", V((long long)j["relaunches"].near()));
  j.set("ended_at", finished ? j["ended_at"].or_(j["updated_at"]) : V());
  j.set("waiting_since", j["relaunch_wait"] && j["state"].s() == "resuming" ? V(j["waiting_since"]) : V());
  return j;
}

// GET /jobs with parameters: jobs in `state` (any, if not given) that ended, or last changed, before `before`, newest first.
// The state lists finished jobs for 7 days only; this pages through all of them.
V Core::jobs_page(const V& state, const V& before, const V& limit_) {
  if (!state.is_null() && !in_set(JOB_STATES, state.s())) {
    V names = V::arr();
    for (auto s : JOB_STATES) names.push(s);
    throw ApiError{400, "state must be one of " + pstr(names)};
  }
  int64_t limit = limit_.i(50);
  if (limit < 1 || limit > 200) throw ApiError{400, "limit must be from 1 to 200"};
  const str when = "COALESCE(ended_at, updated_at, created_at)";
  str sql = "SELECT * FROM jobs WHERE archived_at IS NULL";
  Args args;
  if (!state.is_null()) { sql += " AND state=?"; args.push_back(state); }
  if (!before.is_null()) { sql += " AND " + when + " < ?"; args.push_back(before.d()); }
  args.push_back((long long)limit);
  V rows = db.q(sql + " ORDER BY " + when + " DESC, rowid DESC LIMIT ?", args);
  for (auto& j : rows) job_view(j);
  return rows;
}

// Do not stream launch scripts, relay secrets and filesystem paths to every open browser. Local technical details are
// loaded on demand.
V Core::_dashboard_job(const V& row_) {
  V row = row_;
  for (auto k : {"job_token", "token_hash", "resume_cmd", "checkpoint_dir", "cwd", "process_db", "relay_sent", "relay_seq"}) row.pop(k);
  return V();
}

// Local details for one job, including history outside the rolling dashboard window.
V Core::job_details(const V& jid, const V& before, const V& limit_) {
  int64_t limit = limit_.i(20);
  if (limit < 1 || limit > 100 || (!before.is_null() && before.i() < 1)) throw ApiError{400, "expected limit 1 to 100 and a positive event id"};
  ReadTx tx(rdb);
  V j = rdb.one("SELECT id,cwd,resume_cmd,checkpoint_dir FROM jobs WHERE id=?", {jid});
  if (j.is_null()) throw ApiError{404, "unknown job"};
  V rows = rdb.q("SELECT id,job_id,created_at,msg,level,source FROM events WHERE job_id=? AND id<? ORDER BY id DESC LIMIT ?",
                 {jid, before ? before : V((long long)INT64_MAX), (long long)limit + 1});
  bool more = (int64_t)rows.size() > limit;
  if (more) rows.mut().resize(limit);
  V page = V::obj({{"events", rows}, {"next", more ? rows.at(limit - 1)["id"] : V()}});
  if (before.is_null()) {
    const str cmd = j["resume_cmd"].s();
    j.set("resume_cmd", cmd.empty() ? V() : V(u::scrub_text(usub(cmd, 0, 4096)).s() + (ulen(cmd) > 4096 ? "…" : "")));
    page.set("technical", j);
    // Jobs may reuse the same run name and metric. Never combine separate attempts in a chart for one historical job.
    V m = V::arr();
    for (auto& r : rdb.q("SELECT run, name FROM metrics WHERE job_id=? AND run < x'' AND name < x'' GROUP BY run, name ORDER BY MAX(id) DESC LIMIT 4", {jid}))
      m.push(_series(rdb, r["run"], r["name"], " AND m.job_id=?", V::arr({jid})));
    page.set("metrics", m);
  }
  return page;
}

// Search all retained jobs. An id tie-breaker lets a batch archived together span any number of pages without repeats or
// skipped rows.
V Core::job_history(const V& kind_, const V& q, const V& outcome, const V& cursor, const V& limit_, const V& tab_id) {
  const str& kind = kind_.s();
  int64_t limit = limit_.i(30);
  bool archived = kind == "archived";
  if ((kind != "finished" && !archived) || limit < 1 || limit > 100) throw ApiError{400, "kind must be finished or archived and limit must be 1 to 100"};
  static const char* const OUTCOMES[] = {"done", "failed", "cancelled", "stopped", "refused"};
  if (outcome && (archived || !in_set(OUTCOMES, outcome.s()))) throw ApiError{400, "invalid history outcome"};
  if (ulen(q.s()) > 200) throw ApiError{400, "search is limited to 200 characters"};
  const str when = archived ? "j.archived_at" : "COALESCE(j.ended_at,j.updated_at,j.created_at)";
  str where = archived ? "j.archived_at IS NOT NULL" : "j.state='finished' AND j.archived_at IS NULL";
  Args args;
  if (outcome) { where += " AND COALESCE(j.end_reason,'done')=?"; args.push_back(outcome); }
  if (tab_id) { where += " AND j.tab_id=?"; args.push_back(tab_id); }
  str needle = strip(q.s());
  if (!needle.empty()) {
    str any;
    for (auto k : {"j.label", "j.explanation", "s.name", "j.id", "j.session_id", "j.backend", "t.title"}) {
      any += str(any.empty() ? "" : " OR ") + "instr(lower(" + k + "),lower(?))>0";
      args.push_back(needle);
    }
    where += " AND (" + any + ")";
  }
  if (cursor) {
    const str& c = cursor.s();
    size_t at = c.find(':');
    V stamp = at == str::npos ? V() : u::fnum(V(c.substr(0, at)));
    if (stamp.is_null() || at + 1 >= c.size()) throw ApiError{400, "invalid history cursor"};
    where += " AND (" + when + ", j.id) < (?, ?)";
    args.push_back(stamp);
    args.push_back(c.substr(at + 1));
  }
  args.push_back((long long)limit + 1);
  V rows = rdb.q("SELECT j.*, s.name AS session_name, s.task AS session_task, t.title AS tab_title, " + when +
                 " AS history_at FROM jobs j LEFT JOIN sessions s ON s.id=j.session_id LEFT JOIN tabs t ON t.id=j.tab_id "
                 "WHERE " + where + " ORDER BY " + when + " DESC, j.id DESC LIMIT ?", args);
  bool more = (int64_t)rows.size() > limit;
  if (more) rows.mut().resize(limit);
  for (auto& r : rows) { job_view(r); _dashboard_job(r); }
  V last = more ? rows.at(rows.size() - 1) : V();
  return V::obj({{"items", rows}, {"next", more ? V(pstr(last["history_at"]) + ":" + last["id"].s()) : V()}});
}

V Core::job_progress(const V& j) {
  if (j["total_steps"].d() != 0 && !j["step"].is_null()) {      // (what is no number: as if it was not there)
    double p = j["step"].d() / j["total_steps"].d();
    if (std::isnan(p)) return V();
    return p < 1.0 ? p : 1.0;
  }
  return j["state"].s() == "finished" ? V(1.0) : V();
}

// ------------------------------------------------------------------ live feeds
// Full frames for clients that ask for nothing else (at most one per 250 ms, like the original). ?delta=1: a full state,
// then only what changed. What the delta clients have is remembered as one hash per part, never as text.
namespace {
struct Client { Res res; int kind; bool compact, due = false, lost = false; double last = 0; };      // last: when a frame was begun / sent
enum { FULL, DELTA, MENU };
constexpr size_t MAX_STREAMS = 128;        // of the 200 connections of http.cpp: the rest stays free for requests
std::vector<std::shared_ptr<Client>> clients;
Core* core = nullptr;
struct Part { uint32_t seen = 0; double due = 0; uint64_t h = 0; double at = 0; } part[KINDS];
std::vector<std::pair<str, uint64_t>> tab_hash;      // in the order of the state
uint64_t tab_order = 0;
int64_t metric_top = Core::NO_ID;
bool was_slowed = false;
long long rev = 0;
uint64_t menu_hash = 0, menu_load = 0;
double menu_at = -1e9;
uint32_t menu_seen = 0;
double flushed = -1e9, cost = 0;
uint64_t flush_timer = 0;
constexpr size_t SLOW = 1 << 20;           // more than this not taken yet: the client gets a new full state when it has caught up

uint32_t writes_of(uint32_t from) { uint32_t n = 0; for (int i = 0; i < TABLES; i++) if (from >> i & 1) n += written[i]; return n; }
bool stale(int k, double t) {
  if (!SECTION[k].from) return true;
  return part[k].seen != writes_of(SECTION[k].from) || t >= part[k].due || t < part[k].at || (k == S_JOBS && (slowed(*core) || was_slowed));
}
// One part of the compact state as text; `changed`: it is not what the delta clients have.
str part_text(int k, double t, bool& changed) {
  Ctx x{*core, core->rdb, true, t, {}};
  str s;
  x.out.out = &s;
  uint64_t h;
  if (k == SERVER) {                       // its clock and its memory are no news
    V v = value_of(k, x), w = v.copy();
    w.pop("uptime_s"); w.pop("rss_mb");
    h = hash(dumps(w));
    dump_to(s, v);
  } else {
    if (SECTION[k].gen) SECTION[k].gen(x).run(); else x.out.value(value_of(k, x));
    h = hash(s);
  }
  changed = part[k].h != h;
  part[k] = {writes_of(SECTION[k].from), x.due, h, t};     // (at: a clock that was set back changes what has to do with the time as well)
  if (k == S_JOBS) was_slowed = slowed(*core);
  return s;
}
void add(str& to, const char* key, const str& value) { if (!to.empty()) to += ','; to += '"'; to += key; to += "\":"; to += value; }

// Only the tabs that changed, and the ids of all of them in order.
void tabs_patch(double t, str& changed, str& order) {
  Ctx x{*core, core->rdb, true, t, {}};
  std::vector<std::pair<str, uint64_t>> now;
  V list = V::arr();
  x.out.each = [&](const V& tab) {
    str s = dumps(tab);
    uint64_t h = hash(s);
    const str& id = tab["id"].s();
    bool same = false;
    for (auto& p : tab_hash) if (p.first == id) { same = p.second == h; break; }
    if (!same) { if (!changed.empty()) changed += ','; changed += s; }
    now.emplace_back(id, h);
    list.push(tab["id"]);
  };
  sec_tabs(x).run();
  str all = dumps(list);
  uint64_t h = hash(all);
  if (!changed.empty() || h != tab_order) order = all;
  tab_order = h;
  tab_hash = std::move(now);
  part[S_TABS].seen = writes_of(SECTION[S_TABS].from);
  part[S_TABS].due = x.due; part[S_TABS].at = t;
}
str changes() {
  double t = u::now().d();
  str set, tabs, order, metrics;
  ReadTx tx(core->rdb);
  for (int k = 0; k < KINDS; k++) {
    if (!stale(k, t)) continue;
    if (k == S_TABS) { tabs_patch(t, tabs, order); continue; }
    if (k == S_METRICS) {
      part[k] = {writes_of(SECTION[k].from), 1e300, 0};
      int64_t top, all;
      auto say = [&](const str& name, const str& m) { if (!metrics.empty()) metrics += ','; dump_to(metrics, V(name)); metrics += ':'; metrics += m; };
      std::map<str, str> twice;                // "a|b" + "c" and "a" + "b|c" have one name: what counts is the last of them in the full state
      for (auto& key : core->metric_keys_since(metric_top, top)) {
        if (!key[0].is_str() || !key[1].is_str()) continue;
        str name = key[0].s() + "|" + key[1].s();
        if (name.find('|', name.find('|') + 1) != str::npos) twice[name] = "null"; else say(name, dumps(core->metric_one(key[0].s(), key[1].s())));
      }
      if (!twice.empty()) for (auto& key : core->metric_keys_since(Core::NO_ID, all)) {      // (once for all of them: a batch can have thousands)
        auto it = key[0].is_str() && key[1].is_str() ? twice.find(key[0].s() + "|" + key[1].s()) : twice.end();
        if (it != twice.end()) if (V m = core->metric_one(key[0].s(), key[1].s())) it->second = dumps(m);
      }
      for (auto& [name, m] : twice) say(name, m);
      metric_top = top;
      continue;
    }
    bool changed;
    str s = part_text(k, t, changed);
    if (changed) add(set, SECTION[k].key, s);
  }
  if (set.empty() && order.empty() && metrics.empty()) return "";
  str o = fmt("event: patch\ndata: {\"rev\":%lld", ++rev);
  if (!set.empty()) o += ",\"set\":{" + set + "}";
  if (!order.empty()) o += ",\"tabs_set\":[" + tabs + "],\"tabs_ids\":" + order;
  if (!metrics.empty()) o += ",\"metrics\":{" + metrics + "}";
  return o += "}\n\n";
}
// What could not be read whole (a database error) is lost with what was already taken for sent: everybody gets the full state again.
str patch() {
  try { return changes(); }
  catch (...) { for (auto& c : clients) if (c->kind == DELTA) c->lost = true; throw; }
}
void cut(const Res& r) { r.pull([](str&) -> bool { throw std::runtime_error("the state could not be read"); }); }
// The full state for a new delta client. Everything but the metrics is written now, and is what the next patch is
// compared with; the metrics (half of it all) follow in pieces. What changes meanwhile comes after them as a patch.
void to_all(int kind, const str& s);
void full_delta(Client& c, bool retry) {
  c.lost = true;                           // (gets no patch before this)
  for (auto& o : clients) if (o->kind == DELTA && !o->lost) { to_all(DELTA, patch()); break; }      // what the others lack: from here on all have the same
  double t = u::now().d();
  c.lost = false;
  c.res.send(str(retry ? "retry: 2000\n" : "") + fmt("event: state\ndata: {\"rev\":%lld", rev));
  try {
    ReadTx tx(core->rdb);
    if (part[S_METRICS].seen != writes_of(SECTION[S_METRICS].from) || metric_top == Core::NO_ID) {
      core->metric_keys_since(INT64_MAX, metric_top);
      part[S_METRICS] = {writes_of(SECTION[S_METRICS].from), 1e300, 0};
    }
    for (int k = 0; k < KINDS; k++) {
      if (k == S_METRICS) continue;
      str s;
      if (k == S_TABS) {
        str order;
        tab_hash.clear();                  // (none is known: all of them come out)
        tabs_patch(t, s, order);
        s = "[" + s + "]";
      } else { bool changed; s = part_text(k, t, changed); }
      c.res.send(str(",\"") + SECTION[k].key + "\":" + s);
    }
  } catch (...) {                          // half a message is out: only a cut connection makes the client start again
    cut(c.res);
    throw;
  }
  c.res.send(str(",\"metrics\":"));
  struct Rest { Ctx x; str buf; std::unique_ptr<Gen> g; };
  auto r = std::make_shared<Rest>(Rest{{*core, core->rdb, true, t, {}}, {}, nullptr});
  r->x.out.out = &r->buf; r->x.out.lim = PIECE;
  r->g.reset(new Gen(sec_metrics(r->x)));
  c.res.pull([r](str& out) {
    bool on = r->g->next();
    out += r->buf;
    r->buf.clear();
    if (!on) { out += "}\n\n"; r->g.reset(); sys::relieve(); }
    return on;
  });
}
void full_frame(Client& c, bool retry) {
  auto a = std::make_shared<Answer>(*core, c.compact);
  a->g.reset(new Gen(all_sections(a->x)));
  watch_answer(a);
  c.due = false;
  c.last = clock_s();
  bool begun = false;
  c.res.pull([a, retry, begun](str& out) mutable {
    if (!begun) { begun = true; out += str(retry ? "retry: 2000\n" : "") + "event: state\ndata: "; }
    if (a->more(out)) return true;
    out += "\n\n";
    return false;
  });
}

V menu_view() {
  V jobs = V::arr();
  for (V r : core->rdb.q("SELECT j.id, j.label, j.state, j.step, j.total_steps, j.backend, s.name AS session_name, j.updated_at, j.last_progress_at, j.running_since, "
                         "j.explanation, j.reason, j.cancel_requested, j.stop_after_epoch, "
                         "EXISTS(SELECT 1 FROM leases l WHERE l.job_id=j.id AND l.status='queued') AS waiting "
                         "FROM jobs j LEFT JOIN sessions s ON s.id=j.session_id WHERE j.archived_at IS NULL AND j.state!='finished' "
                         // what needs the user (the 4 newest: they must not hide what runs), what runs, then what waits.
                         // Among running ones first what has a total, the longest running first: the app shows one of those in the bar.
                         "ORDER BY CASE WHEN j.state='needs_relaunch' THEN CASE WHEN j.id IN (SELECT id FROM jobs WHERE state='needs_relaunch' "
                         "AND archived_at IS NULL ORDER BY created_at DESC LIMIT 4) THEN 0 ELSE 4 END "
                         "WHEN j.state='paused' THEN 5 WHEN waiting THEN 3 WHEN j.state='resuming' THEN 2 ELSE 1 END, "
                         "CASE WHEN j.state IN ('running','pausing') AND NOT waiting THEN (COALESCE(j.total_steps,0)<=0 OR j.step IS NULL)*1e12 "
                         "+ COALESCE(j.running_since, j.created_at) ELSE -j.created_at END LIMIT 12")) {
    V j = V::obj({{"id", r["id"]}, {"label", r["label"]}, {"state", r["state"]}, {"progress", Core::job_progress(r)}});
    for (auto k : {"step", "total_steps", "backend", "session_name", "updated_at", "last_progress_at", "running_since", "explanation", "reason", "cancel_requested", "stop_after_epoch", "waiting"}) j.set(k, r[k]);
    jobs.push(j);
  }
  // (counted apart: the list ends at 12; `more`: how many it leaves out)
  auto unfinished = [](const char* state, const char* more = "") {
    return core->rdb.count(str("SELECT COUNT(*) FROM jobs j WHERE j.archived_at IS NULL AND ") + state + more);
  };
  return V::obj({{"jobs", jobs}, {"running", unfinished("j.state IN ('running','pausing')", " AND NOT EXISTS(SELECT 1 FROM leases l WHERE l.job_id=j.id AND l.status='queued')")},
                 {"needs_relaunch", unfinished("j.state='needs_relaunch'")}, {"queued", core->rdb.count("SELECT COUNT(*) FROM leases WHERE status='queued'")},
                 {"paused", core->rdb.count("SELECT COUNT(*) FROM jobs WHERE archived_at IS NULL AND state!='finished' AND state='paused'")},
                 {"more", unfinished("j.state!='finished'").i() - (long long)jobs.size()}, {"guard", core->guard["status"]}});
}
// What makes a frame worth sending. A sign of life alone ("still at step 7") is one only once a minute.
uint64_t menu_news(const V& v) {
  str s;
  for (auto& [k, x] : v.kv()) if (!(k == "jobs")) s += dumps(x) + "\n";
  for (auto& j : v["jobs"]) for (auto& [k, x] : j.kv()) s += (k == "last_progress_at" ? std::to_string((long long)(x.d() / 60)) : dumps(x)) + "\n";
  return hash(s);
}
str menu_frame(V v) {
  v.set("cpu_pct", core->mac["cpu_pct"]); v.set("ram_free_gb", core->mac["ram_available_gb"]);
  return "event: menu\ndata: " + dumps(v) + "\n\n";
}
uint64_t load_hash() { return hash(pstr(core->mac["cpu_pct"]) + " " + pstr(core->mac["ram_available_gb"])); }
void to_all(int kind, const str& s) {
  if (s.empty()) return;
  auto one = std::make_shared<const str>(s);
  for (auto& c : clients) if (c->kind == kind) {
    if (c->lost || c->res.queued() > SLOW) { c->lost = true; continue; }
    c->res.send(one);
    c->last = clock_s();
  }
}
bool any(int kind) { for (auto& c : clients) if (c->kind == kind) return true; return false; }
void menu_step(bool load_too) {
  if (!any(MENU)) return;
  uint32_t seen = written[JOBS] + written[SESSIONS] + written[LEASES];
  static uint64_t guard = 0;
  uint64_t g = hash(core->guard["status"].s());
  bool look = seen != menu_seen || g != guard, load = load_too && clock_s() - menu_at >= 9.5 && load_hash() != menu_load;
  if (!look && !load) return;
  V v = menu_view();
  uint64_t h = menu_news(v);
  menu_seen = seen; guard = g;
  if (h == menu_hash && !load) return;
  menu_hash = h; menu_load = load_hash(); menu_at = clock_s();
  to_all(MENU, menu_frame(v));
}
void catch_up() {                          // clients that could not be sent something: the whole state again, once they read
  for (auto& c : clients) if (c->lost && c->res.queued() == 0) {
    if (c->kind == DELTA) full_delta(*c, false);
    else { c->lost = false; c->res.send(menu_frame(menu_view())); }
  }
}
// Another program wrote to the database: nobody can say what, so it counts as a write to every table, and everybody gets the full state again.
void look_for_others() noexcept {
  static long long seen = -1;
  long long v;
  try { v = own->others(); } catch (...) { return; }      // (looked at again the next time)
  if (v == seen) return;
  if (seen >= 0) {
    for (auto& n : written) n++;
    metric_top = Core::NO_ID;
    for (auto& c : clients) if (c->kind == DELTA) c->lost = true;
    if (core) core->dirty = true;
  }
  seen = v;
}
void full_frames() {
  double t = clock_s(), wait = 1e300;
  for (size_t i = 0; i < clients.size(); i++) {
    auto c = clients[i];
    if (c->kind != FULL || !c->due) continue;
    if (c->res.queued()) wait = std::min(wait, 0.25);          // (still at the frame before)
    else if (t - c->last < 0.25) wait = std::min(wait, c->last + 0.25 - t);
    else full_frame(*c, false);
  }
  static uint64_t timer = 0;
  if (wait < 1e300 && !timer) timer = loop::after(wait + 0.001, [] { timer = 0; full_frames(); });
}
void flush() {
  loop::cancel(flush_timer);
  flush_timer = 0;
  look_for_others();
  if (!core->dirty) return;
  core->dirty = false;
  if (clients.empty()) return;
  double t0 = clock_s();
  for (auto& c : clients) if (c->kind == FULL) c->due = true;
  try {
    if (any(DELTA)) { catch_up(); to_all(DELTA, patch()); }
    menu_step(false);
    flushed = clock_s();
    cost = flushed - t0;
    full_frames();
  } catch (...) { core->dirty = true; flushed = clock_s(); throw; }      // (tried again after the next request or tick)
}
}  // namespace

namespace state {
// Called after everything that may have changed something. Changes go out on the next turn of the loop, at most every 30 ms
// (less often while a frame is expensive to make: at most a tenth of the time goes into them).
void changed() {
  if (!core || !core->dirty || flush_timer) return;
  if (clients.empty()) { core->dirty = false; return; }
  flush_timer = loop::after(std::max(0.0, flushed + std::max(0.03, std::min(cost * 9, 1.0)) - clock_s()), flush);
}
size_t listeners(bool menus_too) {
  size_t n = 0;
  for (auto& c : clients) n += menus_too || c->kind != MENU;
  return n;
}
void open(Core& c, Res res, bool compact, bool delta, bool menu) {
  core = &c;
  if (clients.size() >= MAX_STREAMS) throw ApiError{503, "too many open streams (" + std::to_string(MAX_STREAMS) + ")"};
  auto cl = std::make_shared<Client>(Client{res, menu ? MENU : delta ? DELTA : FULL, compact});
  std::weak_ptr<Client> w = cl;
  res.sse([w] { if (auto c = w.lock()) std::erase(clients, c); });
  clients.push_back(cl);
  cl->last = clock_s();
  try {
    if (menu) {
      menu_seen = 0; menu_hash = menu_load = 0; menu_at = -1e9;
      res.send(str("retry: 2000\n"));
      menu_step(true);
    } else if (delta) { look_for_others(); full_delta(*cl, true); }
    else full_frame(*cl, true);
  } catch (...) { cut(res); throw; }       // (it connects again)
}
void tick(const V& sys) {                  // the numbers of every sample
  if (clients.empty()) return;
  double t = clock_s();
  auto msg = std::make_shared<const str>("event: sys\ndata: " + dumps(sys) + "\n\n");
  bool delta = false;
  for (auto& c : clients) if (c->kind != MENU) {
    if (c->kind == DELTA ? c->lost || c->res.queued() > SLOW : c->res.queued() > 0) {
      if (c->kind == DELTA) c->lost = true;
      continue;                            // slow client: this sample is dropped
    }
    c->res.send(msg);
    if (c->kind == DELTA) c->last = t;
    delta = delta || c->kind == DELTA;
  }
  if (delta) for (int k : {MAC, GUARD, HEAT, CPU_CAP, GPU_CAP}) part[k].h = hash(dumps(sys[SECTION[k].key]));
  look_for_others();
  menu_step(true);
  catch_up();
  for (auto& c : clients) if (c->kind == MENU && t - c->last >= 15 && !c->res.queued()) { c->res.send(str(": keepalive\n\n")); c->last = t; }
}
void close_all() {
  auto all = std::move(clients);
  clients.clear();
  for (auto& c : all) c->res.end();
}
}  // namespace state
