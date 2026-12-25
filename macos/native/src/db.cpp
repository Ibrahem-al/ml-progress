#include "db.h"
#include "schema.inc"
#include "core.h"
#include <sqlite3.h>
#include <cstring>
#include <unistd.h>

struct Dec { bool json, boolean; };
static Dec dec(const str& k) {
  for (auto c : JSON_COLS) if (k == c) return {true, false};
  for (auto c : BOOL_COLS) if (k == c) return {false, true};
  return {false, false};
}
void (*DB::reader_opened)() = nullptr;
void DB::open() {
  static bool once = false;
  if (!once) { once = true; sqlite3_config(SQLITE_CONFIG_SINGLETHREAD); sqlite3_config(SQLITE_CONFIG_LOOKASIDE, 0, 0); sqlite3_config(SQLITE_CONFIG_MEMSTATUS, 0); }
  if (int rc = sqlite3_open_v2(path.c_str(), &h, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE, nullptr)) {
    str why = str("sqlite: ") + (h ? sqlite3_errmsg(h) : sqlite3_errstr(rc));
    sqlite3_close_v2(h); h = nullptr;
    throw std::runtime_error(why);
  }
  sqlite3_busy_timeout(h, 5000);
}
void DB::ready() {                                          // before every use: a reader may be closed at the moment
  used = true;
  if (h) return;
  open();
  try { x("PRAGMA query_only=ON"); x("PRAGMA cache_size=-64"); } catch (...) { sqlite3_close_v2(h); h = nullptr; throw; }
  if (reader_opened) reader_opened();
}
bool DB::rest() {
  if (!h || !reader || used || !sqlite3_get_autocommit(h) || sqlite3_next_stmt(h, nullptr)) { used = false; return !h; }
  sqlite3_close_v2(h); h = nullptr;
  return true;
}
DB::DB(const str& p, bool reader) : path(p), reader(reader) {
  if (reader) return;
  open();
  x("PRAGMA journal_mode=WAL"); x("PRAGMA synchronous=NORMAL"); x("PRAGMA cache_size=-96");
  check(sqlite3_exec(h, SCHEMA, nullptr, nullptr, nullptr));
  str table; V have;                                       // "ALTER TABLE t ADD COLUMN c ...": only when t has no c (a failed one is logged by macOS)
  for (auto m : MIGRATIONS) {
    char t[64], c[64];
    if (sscanf(m, "ALTER TABLE %63s ADD COLUMN %63s", t, c) == 2) {
      if (table != t) { table = t; have = V::obj(); each(str("SELECT name FROM pragma_table_info('") + t + "')", {}, [&](V& r) { have.set(r["name"].s(), true); return true; }); }
      if (have.has(c)) continue;
      have.set(c, true);
    }
    x(m);
  }
}
DB::~DB() { if (h) sqlite3_close_v2(h); }
void DB::check(int rc) {
  if (rc == SQLITE_OK || rc == SQLITE_ROW || rc == SQLITE_DONE) return;
  throw std::runtime_error(str("sqlite: ") + (h ? sqlite3_errmsg(h) : "open failed"));
}
struct Fin { sqlite3_stmt* s; ~Fin() { sqlite3_finalize(s); } };
[[noreturn]] static void failed(sqlite3_stmt* s) { throw std::runtime_error(str("sqlite: ") + sqlite3_errmsg(sqlite3_db_handle(s))); }
void DB::bind(sqlite3_stmt* s, int n, const V& v) {
  int rc = 0;
  switch (v.t) {
    case V::NUL: rc = sqlite3_bind_null(s, n); break;
    case V::BOOL: rc = sqlite3_bind_int(s, n, v.b_); break;
    case V::INT: rc = sqlite3_bind_int64(s, n, v.i_); break;
    case V::DBL: rc = sqlite3_bind_double(s, n, v.d_); break;
    case V::STR: rc = sqlite3_bind_text(s, n, v.s().data(), (int)v.s().size(), SQLITE_TRANSIENT); break;
    default: throw BadInput{fmt("Error binding parameter %d - probably unsupported type.", n - 1)};
  }
  if (rc) failed(s);
}
str DB::text(sqlite3_stmt* s, int c) {
  auto* p = (const char*)(sqlite3_column_type(s, c) == SQLITE_BLOB ? sqlite3_column_blob(s, c) : sqlite3_column_text(s, c));
  int n = sqlite3_column_bytes(s, c);
  if (!p && (n || sqlite3_errcode(sqlite3_db_handle(s)) == SQLITE_NOMEM)) failed(s);
  return p ? str(p, n) : str();
}
sqlite3_stmt* DB::prep(const str& sql, const Args& a) {
  Fin s{nullptr};
  ready();
  check(sqlite3_prepare_v2(h, sql.c_str(), (int)sql.size() + 1, &s.s, nullptr));
  int n = 0;
  for (auto& v : a) bind(s.s, ++n, v);
  return std::exchange(s.s, nullptr);
}
V DB::row(sqlite3_stmt* s, std::vector<Key>& cols) {
  int n = sqlite3_column_count(s);
  if (cols.empty()) for (int i = 0; i < n; i++) { auto* name = sqlite3_column_name(s, i); if (!name) { cols.clear(); failed(s); } cols.emplace_back(str(name)); }
  V o = V::obj(); o.o_->v.reserve(n);
  for (int i = 0; i < n; i++) {
    V v;
    switch (sqlite3_column_type(s, i)) {
      case SQLITE_INTEGER: v = V((long long)sqlite3_column_int64(s, i)); if (dec(cols[i]).boolean) v = V(v.i_ != 0); break;
      case SQLITE_FLOAT: v = V(sqlite3_column_double(s, i)); if (dec(cols[i]).boolean) v = V(v.d_ != 0); break;
      case SQLITE_TEXT: {
        str t = text(s, i); Dec d = dec(cols[i]);
        if (d.json) { try { v = parse_json(t); } catch (JsonError&) { v = V(std::move(t)); } }
        else if (d.boolean) v = V(!t.empty()); else v = V(std::move(t));
        break;
      }
      case SQLITE_BLOB: v = V(text(s, i)); break;
      default: break;
    }
    bool dup = false; for (int k = 0; k < i && !dup; k++) if (cols[k].s() == cols[i].s()) { o.set(cols[i], v); dup = true; }
    if (!dup) o.o_->v.emplace_back(cols[i], v);
  }
  return o;
}
void DB::each(const str& sql, const Args& a, const std::function<bool(V&)>& f) {
  Fin s{prep(sql, a)}; std::vector<Key> cols; int rc;
  while ((rc = sqlite3_step(s.s)) == SQLITE_ROW) { V r = row(s.s, cols); if (!f(r)) return; }
  check(rc);
}
V DB::q(const str& sql, const Args& a) { V o = V::arr(); each(sql, a, [&](V& r) { o.push(r); return true; }); return o; }
V DB::one(const str& sql, const Args& a) { V o; each(sql, a, [&](V& r) { o = r; return false; }); return o; }
V DB::count(const str& sql, const Args& a) { V r = one(sql, a); return r.kv().empty() ? V() : r.kv()[0].second; }
int64_t DB::x(const str& sql, const Args& a) {
  Fin s{prep(sql, a)}; int rc; while ((rc = sqlite3_step(s.s)) == SQLITE_ROW) {} check(rc); writes++;
  return sqlite3_last_insert_rowid(h);
}
static V enc(const str& k, const V& v) {
  if (!v.is_null() && !v.is_str() && dec(k).json) return V(dumps_db(v));
  if (v.is_bool()) return V((int)v.b_);
  return v;
}
int64_t DB::insert(const str& table, const V& row, bool replace) {
  str c, m; Args a;
  for (auto& p : row.kv()) { if (!a.empty()) { c += ","; m += ","; } c += p.first.s(); m += "?"; a.push_back(enc(p.first, p.second)); }
  return x(str("INSERT ") + (replace ? "OR REPLACE" : "") + " INTO " + table + " (" + c + ") VALUES (" + m + ")", a);
}
void DB::update(const str& table, const str& key_col, const V& key, const V& fields) {
  if (!fields) return;
  str c; Args a;
  for (auto& p : fields.kv()) { if (!a.empty()) c += ","; c += p.first.s() + "=?"; a.push_back(enc(p.first, p.second)); }
  a.push_back(key);
  x("UPDATE " + table + " SET " + c + " WHERE " + key_col + "=?", a);
}
V DB::kv_get(const str& key, const V& def) { V r = one("SELECT value FROM kv WHERE key=?", {key}); return r.is_null() ? def : r["value"]; }
void DB::kv_set(const str& key, const V& value) { x("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", {key, dumps_db(value)}); }
void DB::release() { if (h) sqlite3_db_release_memory(h); }

// COMMIT and ROLLBACK can fail too (no memory). A reader left inside its transaction would show the state of that moment for ever, also to the
// public site; in a writer left inside one, every later commit would count as nested and nothing would reach the disk any more.
void DB::end() {
  for (int i = 0; i < 3 && !sqlite3_get_autocommit(h); i++) sqlite3_exec(h, "ROLLBACK", nullptr, nullptr, nullptr);
  if (sqlite3_get_autocommit(h)) return;
  if (reader) { sqlite3_close_v2(h); h = nullptr; return; }                  // (opened again when it is needed)
  u::log("ERROR", "the database is stuck in a transaction: starting over");  // launchd starts the next one, which reads what is on the disk
  _exit(1);
}
void DB::if_undone(std::function<void()> f) { if (!sqlite3_get_autocommit(h)) undo.push_back(std::move(f)); }
void DB::put_back(size_t from) { while (undo.size() > from) { auto f = std::move(undo.back()); undo.pop_back(); f(); } }
long long DB::others() { return count("PRAGMA data_version").i(); }
Tx::Tx(DB& d) : d(d) { outer = sqlite3_get_autocommit(d.h); if (outer) { d.x("BEGIN IMMEDIATE"); d.spoiled = false; d.undo.clear(); } }
void Tx::commit() {
  if (outer && d.spoiled) throw std::runtime_error("sqlite: a part of the transaction could not be undone");
  if (outer) { d.x("COMMIT"); d.undo.clear(); }
  done = true;
}
Tx::~Tx() { if (outer && !done) { d.end(); d.put_back(0); } }
ReadTx::ReadTx(DB& d) : d(d) {
  d.ready(); outer = sqlite3_get_autocommit(d.h);
  if (!outer) return;
  if (d.reading) { d.reading(false); d.ready(); }
  d.check(sqlite3_exec(d.h, "BEGIN", nullptr, nullptr, nullptr));
  if (d.reading) try { d.others(); d.reading(true); } catch (...) { d.end(); throw; }      // (BEGIN alone takes no view yet, the first reading does)
}
ReadTx::~ReadTx() { if (outer && (sqlite3_exec(d.h, "COMMIT", nullptr, nullptr, nullptr) || !sqlite3_get_autocommit(d.h))) d.end(); }
Savepoint::Savepoint(DB& d) : d(d), mark(d.undo.size()) { d.x("SAVEPOINT part"); }
void Savepoint::commit() { d.x("RELEASE part"); done = true; }
Savepoint::~Savepoint() {
  if (done) return;
  if (sqlite3_exec(d.h, "ROLLBACK TO part", nullptr, nullptr, nullptr) || sqlite3_exec(d.h, "RELEASE part", nullptr, nullptr, nullptr)) d.spoiled = true;
  d.put_back(mark);
}
