// V: a Python-like dynamic value (None/bool/int/float/str/list/dict). Lists and dicts are shared by
// reference exactly like in Python (copying a V aliases it; use .copy() for dict(x)/list(x)).
// Single-threaded by design: reference counts are not atomic. NEVER touch a V from another thread.
#pragma once
#include <cstdint>
#include <cstdarg>
#include <cmath>
#include <functional>
#include <initializer_list>
#include <string>
#include <utility>
#include <stdexcept>
#include <vector>

using str = std::string;
struct V;
struct StrBox { int rc; str s; };
struct ArrBox;
struct ObjBox;

struct Key {                     // refcounted dict key (rows of one query share their column names)
  StrBox* p;
  Key(const str& s) : p(new StrBox{1, s}) {}
  Key(StrBox* q) : p(q) { p->rc++; }
  Key(const Key& k) : p(k.p) { p->rc++; }
  Key(Key&& k) noexcept : p(k.p) { k.p = nullptr; }
  Key& operator=(Key k) noexcept { std::swap(p, k.p); return *this; }
  ~Key() { if (p && --p->rc == 0) delete p; }
  const str& s() const { return p->s; }
  operator const str&() const { return p->s; }
};

struct V {
  enum T : uint8_t { NUL, BOOL, INT, DBL, STR, ARR, OBJ };
  T t = NUL;
  union { bool b_; int64_t i_; double d_; StrBox* s_; ArrBox* a_; ObjBox* o_; };

  V() : i_(0) {}
  V(std::nullptr_t) : i_(0) {}
  V(bool x) : t(BOOL), i_(0) { b_ = x; }
  V(int x) : t(INT), i_(x) {}
  V(unsigned x) : t(INT), i_(x) {}
  V(long x) : t(INT), i_(x) {}
  V(long long x) : t(INT), i_(x) {}
  V(unsigned long x) : t(INT), i_((int64_t)x) {}
  V(unsigned long long x) : t(INT), i_((int64_t)x) {}
  V(double x) : t(DBL), d_(x) {}
  V(const char* x) : t(STR), s_(new StrBox{1, x}) {}
  V(const str& x) : t(STR), s_(new StrBox{1, x}) {}
  V(str&& x) : t(STR), s_(new StrBox{1, std::move(x)}) {}
  V(const Key& k) : t(STR), s_(k.p) { s_->rc++; }
  V(const V& o) : t(o.t), i_(o.i_) { ref(); }
  V(V&& o) noexcept : t(o.t), i_(o.i_) { o.t = NUL; o.i_ = 0; }
  V& operator=(const V& o) { V c(o); swap(c); return *this; }
  V& operator=(V&& o) noexcept { swap(o); return *this; }
  ~V() { if (t >= STR) unref(); }
  void swap(V& o) noexcept { std::swap(t, o.t); std::swap(i_, o.i_); }

  static V arr();                                              // []
  static V arr(std::initializer_list<V> l);                    // [a, b]
  static V obj();                                              // {}
  static V obj(std::initializer_list<std::pair<const char*, V>> l);   // {"k": v, ...} (order kept)

  bool is_null() const { return t == NUL; }
  bool is_bool() const { return t == BOOL; }
  bool is_int() const { return t == INT; }                     // (a bool is NOT is_int here; in Python it is)
  bool is_dbl() const { return t == DBL; }
  bool is_num() const { return t == INT || t == DBL; }         // int or float, not bool
  bool is_str() const { return t == STR; }
  bool is_arr() const { return t == ARR; }
  bool is_obj() const { return t == OBJ; }
  explicit operator bool() const;                              // Python truthiness

  // conversions (None -> 0 / ""; no parsing of strings: use fnum() for that)
  int64_t i(int64_t def = 0) const;                            // int(x) for numbers/bools (truncates like Python)
  int64_t near() const;                                       // the same, but the nearest one there is for a number that is too large (nan: 0): never throws
  double d(double def = 0) const;                              // float(x) for numbers/bools
  const str& s() const;                                        // the string ("" when not a string)
  const char* c() const { return s().c_str(); }

  size_t size() const;                                         // len() of str (bytes!) / list / dict, else 0
  bool empty() const { return size() == 0; }

  // dict: reading a missing key gives None (never throws, never inserts)
  const V& operator[](const char* k) const { return get(k); }
  const V& operator[](const str& k) const { return get(k); }
  const V& get(const char* k) const;
  const V& get(const str& k) const;
  V get(const char* k, const V& def) const;                    // d.get(k, def): def only when the key is MISSING
  bool has(const char* k) const;                               // "k in d"
  bool has(const str& k) const;
  V& set(const str& k, const V& v);                            // d[k] = v (turns None into {}), returns the slot
  V& set(const Key& k, const V& v);
  V pop(const str& k, const V& def = V());                     // d.pop(k, def)
  bool del(const str& k) { bool h = has(k); pop(k); return h; }
  void update(const V& o);                                     // d.update(o)
  const std::vector<std::pair<Key, V>>& kv() const;            // items(), in insertion order
  // list
  const V& at(size_t n) const;                                 // x[n] (None when out of range)
  const V& operator[](int n) const { return at((size_t)n); }
  void push(const V& v);                                       // append (turns None into [])
  void extend(const V& l);
  const std::vector<V>& items() const;                         // list elements ([] for anything else)
  std::vector<V>& mut();                                       // the list's vector, to sort/erase in place
  const std::vector<V>::const_iterator begin() const { return items().begin(); }   // for (auto& x : list)
  const std::vector<V>::const_iterator end() const { return items().end(); }
  bool contains(const V& x) const;                             // x in list
  V copy() const;                                              // shallow copy of list/dict (dict(x), list(x))
  V deepcopy() const;

  V or_(const V& o) const { return *this ? *this : o; }        // a or b
  bool same(const V& o) const { return t == o.t && i_ == o.i_; }      // `is`

 private:
  void ref() const;
  void unref();
};
struct ArrBox { int rc; std::vector<V> v; };
struct ObjBox { int rc; std::vector<std::pair<Key, V>> v; };

bool operator==(const V& a, const V& b);                       // Python ==: 1 == 1.0 == True, deep for list/dict
inline bool operator!=(const V& a, const V& b) { return !(a == b); }
bool lt(const V& a, const V& b);                               // Python < for numbers, strings, lists (tuples)

struct JsonError { str msg; bool deep = false; };
struct ApiError { int status; str msg; };                      // -> {"error": msg} with that HTTP status
struct BadInput { str msg; };                                  // Python TypeError/ValueError/OverflowError -> 400 "bad input: ..."

V parse_json(const char* p, size_t n, int max_depth = 1000);   // throws JsonError; NaN/Infinity -> None
inline V parse_json(const str& s, int max_depth = 1000) { return parse_json(s.data(), s.size(), max_depth); }
void dump_to(str& out, const V& v);                            // compact, UTF-8 as is, NaN/inf -> null (HTTP answers)
str dumps(const V& v);                                         // same, as a string
str dumps_db(const V& v);                                      // byte-identical to Python's json.dumps(v): ", " ": " and \uXXXX (what is stored in the database)
str dumps_ascii(const V& v);                                   // json.dumps(v, separators=(",", ":")): compact with \uXXXX (what is hashed)

str repr_double(double d);                                     // Python repr(float): 1.0, 0.1, 1e+16, 1e-05, inf, nan
str pstr(const V& v);                                          // Python str(v): None, True, 1.0, [..] / {..} with repr() items
str prepr(const V& v);                                         // Python repr(v)
str fmt(const char* f, ...) __attribute__((format(printf, 1, 2)));   // printf into a string ("%d" of a float: cast to long long yourself)
double round_nd(double x, int nd);                             // Python round(x, nd) (correctly rounded, half to even on exact ties)

// strings (UTF-8 aware where Python counts characters)
size_t ulen(const str& s);                                     // len(str) in code points
str usub(const str& s, size_t from, size_t n = (size_t)-1);    // s[from:from+n] in code points
str strip(const str& s);
str lower(const str& s);                                       // ASCII + Latin-1/Greek/Cyrillic simple lowercasing
bool starts(const str& s, const str& p);
bool ends(const str& s, const str& p);
bool has_sub(const str& s, const str& sub);
std::vector<str> split(const str& s, char c);
std::vector<str> split_ws(const str& s);
str join(const std::vector<str>& v, const str& sep);
str replace_all(str s, const str& a, const str& b);
