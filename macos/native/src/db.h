// SQLite (WAL) storage: the port of coordinator/db.py. Same file format, same decoding rules:
// JSON_COLS come back parsed, BOOL_COLS as bools, REAL columns as float, INTEGER as int.
#pragma once
#include "v.h"
struct sqlite3; struct sqlite3_stmt;
using Args = std::vector<V>;

struct DB {
  sqlite3* h = nullptr;
  str path;
  uint64_t writes = 0;                 // bumped by every x()/insert()/update(): cheap "did anything change?"
  int depth = 0;                       // open transaction nesting
  explicit DB(const str& path, bool reader = false);            // a reader opens the file when it is first used (`h` is null until then)...
  bool rest();                                                  // ...and closes it here, unless it is in use or was used since the last call; -> closed
  static void (*reader_opened)();                               // told when a reader has opened the file
  ~DB();
  DB(const DB&) = delete;
  V q(const str& sql, const Args& a = {});                      // list of dict rows
  V one(const str& sql, const Args& a = {});                    // first row as dict, or None
  void each(const str& sql, const Args& a, const std::function<bool(V& row)>& f);   // row by row, constant memory; return false to stop
  int64_t x(const str& sql, const Args& a = {});                // execute, -> lastrowid
  int64_t insert(const str& table, const V& row, bool replace = false);
  void update(const str& table, const str& key_col, const V& key, const V& fields);
  V kv_get(const str& key, const V& def = V());
  void kv_set(const str& key, const V& value);
  V count(const str& sql, const Args& a = {});                  // first column of the first row

  sqlite3_stmt* prep(const str& sql, const Args& a);            // caller finalizes
  static V row(sqlite3_stmt* s, std::vector<Key>& cols);        // the current row as a dict
  // SQLite reports here that it had no memory for a value; without a look at it a row would be written or read without that value.
  static void bind(sqlite3_stmt* s, int n, const V& v);
  static str text(sqlite3_stmt* s, int column);                 // "" for NULL
  void release();                                               // give cached pages back
  // What changes in memory together with the database: f() puts it back when the transaction (or the savepoint) it happened in is undone.
  void if_undone(std::function<void()> f);
  long long others();                                           // another number as soon as another connection has written to this database
  std::function<void(bool)> reading;                            // called before a ReadTx begins (false), and when it has its view of the database (true)
  void check(int rc);
 private:
  friend struct Tx; friend struct ReadTx; friend struct Savepoint;
  bool spoiled = false;                                         // a savepoint could not be undone: its transaction may not commit
  std::vector<std::function<void()>> undo;
  void put_back(size_t from);
  void end();                                                   // whatever transaction is open, it is over afterwards
  bool reader, used = false;
  void open();
  void ready();
};
// with db.write_tx():   { Tx tx(db); ...; tx.commit(); }   (no commit -> rolled back; nests like Python's: only the outermost commits)
struct Tx { DB& d; bool outer, done = false; explicit Tx(DB& d); void commit(); ~Tx(); };
// with db.read_tx():    { ReadTx tx(db); ... }
struct ReadTx { DB& d; bool outer; explicit ReadTx(DB& d); ~ReadTx(); };
// with db.savepoint():  { Savepoint sp(db); ...; sp.commit(); }   (no commit -> only this part is undone)
struct Savepoint { DB& d; bool done = false; size_t mark; explicit Savepoint(DB& d); void commit(); ~Savepoint(); };
