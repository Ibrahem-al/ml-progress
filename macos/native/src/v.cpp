#include "v.h"
#include <algorithm>
#include <charconv>
#include <cstdio>
#include <cstring>
#include <memory>
#include <string_view>
#include <unordered_map>

static const V NONE;
static const str EMPTY;
static const std::vector<V> NOARR;
static const std::vector<std::pair<Key, V>> NOKV;

void V::ref() const {
  if (t == STR) s_->rc++; else if (t == ARR) a_->rc++; else if (t == OBJ) o_->rc++;
}
void V::unref() {
  if (t == STR) { if (--s_->rc == 0) delete s_; }
  else if (t == ARR) { if (--a_->rc == 0) delete a_; }
  else if (t == OBJ) { if (--o_->rc == 0) delete o_; }
}
V V::arr() { V v; v.t = ARR; v.a_ = new ArrBox{1, {}}; return v; }
V V::arr(std::initializer_list<V> l) { V v; v.t = ARR; v.a_ = new ArrBox{1, l}; return v; }
V V::obj() { V v; v.t = OBJ; v.o_ = new ObjBox{1, {}}; return v; }
V V::obj(std::initializer_list<std::pair<const char*, V>> l) {
  V v = obj(); v.o_->v.reserve(l.size());
  for (auto& p : l) v.set(p.first, p.second);
  return v;
}
V::operator bool() const {
  switch (t) {
    case NUL: return false; case BOOL: return b_; case INT: return i_ != 0; case DBL: return d_ != 0;
    case STR: return !s_->s.empty(); case ARR: return !a_->v.empty(); case OBJ: return !o_->v.empty();
  }
  return false;
}
int64_t V::i(int64_t def) const {
  if (t == INT) return i_; if (t == BOOL) return b_;
  if (t == DBL) { if (!std::isfinite(d_) || d_ >= 9223372036854775808.0 || d_ < -9223372036854775808.0) throw BadInput{"cannot convert float to integer"}; return (int64_t)d_; }
  return def;
}
int64_t V::near() const { return t != DBL ? i() : std::isnan(d_) ? 0 : d_ >= 9.2e18 ? 9200000000000000000 : d_ <= -9.2e18 ? -9200000000000000000 : (int64_t)d_; }
double V::d(double def) const { return t == DBL ? d_ : t == INT ? (double)i_ : t == BOOL ? (double)b_ : def; }
const str& V::s() const { return t == STR ? s_->s : EMPTY; }
size_t V::size() const { return t == STR ? s_->s.size() : t == ARR ? a_->v.size() : t == OBJ ? o_->v.size() : 0; }

static V* find(ObjBox* o, const char* k, size_t n) {
  for (auto& p : o->v) { const str& s = p.first.s(); if (s.size() == n && memcmp(s.data(), k, n) == 0) return &p.second; }
  return nullptr;
}
const V& V::get(const char* k) const { if (t != OBJ) return NONE; V* p = find(o_, k, strlen(k)); return p ? *p : NONE; }
const V& V::get(const str& k) const { if (t != OBJ) return NONE; V* p = find(o_, k.data(), k.size()); return p ? *p : NONE; }
V V::get(const char* k, const V& def) const { if (t != OBJ) return def; V* p = find(o_, k, strlen(k)); return p ? *p : def; }
bool V::has(const char* k) const { return t == OBJ && find(o_, k, strlen(k)); }
bool V::has(const str& k) const { return t == OBJ && find(o_, k.data(), k.size()); }
V& V::set(const str& k, const V& v) {
  if (t == NUL) *this = obj();
  if (t != OBJ) throw BadInput{"not an object"};
  V keep(v);
  if (V* p = find(o_, k.data(), k.size())) { *p = keep; return *p; }
  o_->v.emplace_back(Key(k), keep);
  return o_->v.back().second;
}
V& V::set(const Key& k, const V& v) {
  if (t == NUL) *this = obj();
  if (t != OBJ) throw BadInput{"not an object"};
  V keep(v);
  if (V* p = find(o_, k.s().data(), k.s().size())) { *p = keep; return *p; }
  o_->v.emplace_back(k, keep);
  return o_->v.back().second;
}
V V::pop(const str& k, const V& def) {
  if (t != OBJ) return def;
  for (size_t n = 0; n < o_->v.size(); n++) if (o_->v[n].first.s() == k) {
    V r = o_->v[n].second; o_->v.erase(o_->v.begin() + n); return r;
  }
  return def;
}
void V::update(const V& o) { V keep(o); for (auto& p : keep.kv()) set(p.first, p.second); }
const std::vector<std::pair<Key, V>>& V::kv() const { return t == OBJ ? o_->v : NOKV; }
const V& V::at(size_t n) const { return t == ARR && n < a_->v.size() ? a_->v[n] : NONE; }
void V::push(const V& v) { if (t == NUL) *this = arr(); if (t != ARR) throw BadInput{"not a list"}; V k(v); a_->v.push_back(std::move(k)); }
void V::extend(const V& l) { V k(l); for (auto& x : k.items()) push(x); }
const std::vector<V>& V::items() const { return t == ARR ? a_->v : NOARR; }
std::vector<V>& V::mut() { if (t == NUL) *this = arr(); if (t != ARR) throw BadInput{"not a list"}; return a_->v; }
bool V::contains(const V& x) const { for (auto& y : items()) if (y == x) return true; return false; }
V V::copy() const {
  if (t == ARR) { V v; v.t = ARR; v.a_ = new ArrBox{1, a_->v}; return v; }
  if (t == OBJ) { V v; v.t = OBJ; v.o_ = new ObjBox{1, o_->v}; return v; }
  return *this;
}
V V::deepcopy() const {
  V c = copy();
  if (t == ARR) for (auto& x : c.a_->v) x = x.deepcopy();
  if (t == OBJ) for (auto& x : c.o_->v) x.second = x.second.deepcopy();
  return c;
}
static bool numlike(const V& v) { return v.t == V::BOOL || v.t == V::INT || v.t == V::DBL; }
bool operator==(const V& a, const V& b) {
  if (numlike(a) && numlike(b)) return (a.t == V::DBL || b.t == V::DBL) ? a.d() == b.d() : a.i() == b.i();
  if (a.t != b.t) return false;
  switch (a.t) {
    case V::NUL: return true;
    case V::STR: return a.s_ == b.s_ || a.s_->s == b.s_->s;
    case V::ARR: return a.a_ == b.a_ || a.a_->v == b.a_->v;
    case V::OBJ:
      if (a.o_ == b.o_) return true;
      if (a.size() != b.size()) return false;
      for (auto& p : a.o_->v) if (!b.has(p.first.s()) || b.get(p.first.s()) != p.second) return false;
      return true;
    default: return false;
  }
}
bool lt(const V& a, const V& b) {
  if (numlike(a) && numlike(b)) return (a.t == V::DBL || b.t == V::DBL) ? a.d() < b.d() : a.i() < b.i();
  if (a.is_str() && b.is_str()) return a.s() < b.s();
  if (a.is_arr() && b.is_arr()) {
    size_t n = std::min(a.size(), b.size());
    for (size_t i = 0; i < n; i++) if (a.at(i) != b.at(i)) return lt(a.at(i), b.at(i));
    return a.size() < b.size();
  }
  throw BadInput{"'<' not supported between these values"};
}

// ------------------------------------------------------------------ JSON
namespace {
struct P {
  const char *p, *e; int max;
  [[noreturn]] void bad(const char* m) { throw JsonError{m}; }
  void ws() { while (p < e && (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r')) p++; }
  static void utf8(str& o, unsigned c) {
    if (c < 0x80) o += (char)c;
    else if (c < 0x800) { o += (char)(0xC0 | c >> 6); o += (char)(0x80 | (c & 63)); }
    else if (c < 0x10000) { o += (char)(0xE0 | c >> 12); o += (char)(0x80 | ((c >> 6) & 63)); o += (char)(0x80 | (c & 63)); }
    else { o += (char)(0xF0 | c >> 18); o += (char)(0x80 | ((c >> 12) & 63)); o += (char)(0x80 | ((c >> 6) & 63)); o += (char)(0x80 | (c & 63)); }
  }
  unsigned hex4() {
    if (e - p < 4) bad("Invalid \\uXXXX escape");
    unsigned c = 0;
    for (int i = 0; i < 4; i++, p++) {
      c <<= 4;
      if (*p >= '0' && *p <= '9') c |= *p - '0'; else if (*p >= 'a' && *p <= 'f') c |= *p - 'a' + 10;
      else if (*p >= 'A' && *p <= 'F') c |= *p - 'A' + 10; else bad("Invalid \\uXXXX escape");
    }
    return c;
  }
  str string() {
    str o; p++;
    for (;;) {
      const char* q = p;
      while (p < e && *p != '"' && *p != '\\' && (unsigned char)*p >= 0x20) p++;
      o.append(q, p - q);
      if (p >= e) bad("Unterminated string");
      if (*p == '"') { p++; return o; }
      if (*p != '\\') bad("Invalid control character");
      if (++p >= e) bad("Unterminated string");
      char c = *p++;
      switch (c) {
        case '"': case '\\': case '/': o += c; break;
        case 'b': o += '\b'; break; case 'f': o += '\f'; break; case 'n': o += '\n'; break;
        case 'r': o += '\r'; break; case 't': o += '\t'; break;
        case 'u': {
          unsigned u = hex4();
          if (u >= 0xD800 && u < 0xDC00 && e - p >= 6 && p[0] == '\\' && p[1] == 'u') {
            const char* back = p; p += 2; unsigned v = hex4();
            if (v >= 0xDC00 && v < 0xE000) u = 0x10000 + ((u - 0xD800) << 10) + (v - 0xDC00); else p = back;
          }
          if (u >= 0xD800 && u < 0xE000) u = 0xFFFD;
          utf8(o, u); break;
        }
        default: bad("Invalid \\escape");
      }
    }
  }
  bool lit(const char* w) { size_t n = strlen(w); if ((size_t)(e - p) >= n && !memcmp(p, w, n)) { p += n; return true; } return false; }
  V val(int depth) {
    if (depth > max) throw JsonError{"nested too deeply", true};
    ws();
    if (p >= e) bad("Expecting value");
    char c = *p;
    if (c == '"') return V(string());
    if (c == '{') {
      V o = V::obj(); p++; ws();
      if (p < e && *p == '}') { p++; return o; }
      std::unique_ptr<std::unordered_map<std::string_view, size_t>> at;      // where the keys of a big dict are (looking through 100,000 for each of them takes seconds)
      for (;;) {
        ws(); if (p >= e || *p != '"') bad("Expecting property name enclosed in double quotes");
        str k = string(); ws();
        if (p >= e || *p != ':') bad("Expecting ':' delimiter");
        p++; V v = val(depth + 1); ws();
        auto& all = o.o_->v;
        if (all.size() == 64 && !at) { at = std::make_unique<std::unordered_map<std::string_view, size_t>>(); for (size_t i = 0; i < all.size(); i++) at->emplace(all[i].first.s(), i); }
        if (!at) o.set(k, v);
        else if (auto it = at->find(k); it != at->end()) all[it->second].second = std::move(v);
        else { all.emplace_back(Key(k), std::move(v)); at->emplace(all.back().first.s(), all.size() - 1); }
        if (p < e && *p == ',') { p++; continue; }
        if (p < e && *p == '}') { p++; return o; }
        bad("Expecting ',' delimiter");
      }
    }
    if (c == '[') {
      V a = V::arr(); p++; ws();
      if (p < e && *p == ']') { p++; return a; }
      for (;;) {
        a.push(val(depth + 1)); ws();
        if (p < e && *p == ',') { p++; continue; }
        if (p < e && *p == ']') { p++; return a; }
        bad("Expecting ',' delimiter");
      }
    }
    if (lit("true")) return V(true); if (lit("false")) return V(false); if (lit("null")) return V();
    if (lit("NaN") || lit("Infinity") || lit("-Infinity")) return V();
    const char* q = p; bool fl = false;
    if (p < e && *p == '-') p++;
    if (p >= e || *p < '0' || *p > '9') bad("Expecting value");
    if (*p == '0') p++; else while (p < e && *p >= '0' && *p <= '9') p++;
    if (p + 1 < e && *p == '.' && p[1] >= '0' && p[1] <= '9') { fl = true; p++; while (p < e && *p >= '0' && *p <= '9') p++; }
    if (p < e && (*p == 'e' || *p == 'E')) {
      const char* z = p + 1; if (z < e && (*z == '+' || *z == '-')) z++;
      if (z < e && *z >= '0' && *z <= '9') { fl = true; p = z; while (p < e && *p >= '0' && *p <= '9') p++; }
    }
    if (!fl) { int64_t n; auto r = std::from_chars(q, p, n); if (r.ec == std::errc()) return V((long long)n); }
    return V(strtod(str(q, p - q).c_str(), nullptr));
  }
};
void esc(str& o, const str& s, bool ascii) {
  o += '"';
  const char* H = "0123456789abcdef";
  auto u4 = [&](unsigned c) { o += "\\u"; o += H[c >> 12 & 15]; o += H[c >> 8 & 15]; o += H[c >> 4 & 15]; o += H[c & 15]; };
  for (size_t i = 0; i < s.size(); i++) {
    unsigned char c = s[i];
    if (c == '"') o += "\\\""; else if (c == '\\') o += "\\\\";
    else if (c == '\n') o += "\\n"; else if (c == '\r') o += "\\r"; else if (c == '\t') o += "\\t";
    else if (c == '\b') o += "\\b"; else if (c == '\f') o += "\\f";
    else if (c < 0x20 || (ascii && c == 0x7f)) u4(c);
    else if (c < 0x80) { o += (char)c; }
    else {
      int n = c >= 0xF0 && c < 0xF5 ? 3 : c >= 0xE0 ? 2 : c >= 0xC2 && c < 0xE0 ? 1 : 0;
      if (c >= 0xF5) n = 0;
      bool ok = n > 0 && i + n < s.size();
      unsigned u = n == 3 ? c & 7 : n == 2 ? c & 15 : c & 31;
      for (int k = 1; ok && k <= n; k++) { unsigned char d = s[i + k]; if ((d & 0xC0) != 0x80) ok = false; u = u << 6 | (d & 63); }
      if ((n == 2 && (u < 0x800 || (u >= 0xD800 && u < 0xE000))) || (n == 3 && (u < 0x10000 || u > 0x10FFFF))) ok = false;      // (written longer than it is, half a pair, or beyond the last one)
      if (!ok) { if (ascii) u4(0xFFFD); else o += "\xEF\xBF\xBD"; continue; }
      if (!ascii) o.append(s, i, n + 1);
      else if (u >= 0x10000) { u -= 0x10000; u4(0xD800 + (u >> 10)); u4(0xDC00 + (u & 1023)); }
      else u4(u);
      i += n;
    }
  }
  o += '"';
}
// nan: 0 = null, 1 = NaN/Infinity like json.dumps
void dump(str& o, const V& v, const char* comma, const char* colon, bool ascii, bool nan) {
  char b[32];
  switch (v.t) {
    case V::NUL: o += "null"; break;
    case V::BOOL: o += v.b_ ? "true" : "false"; break;
    case V::INT: { auto r = std::to_chars(b, b + 32, v.i_); o.append(b, r.ptr - b); break; }
    case V::DBL: if (!std::isfinite(v.d_)) o += !nan ? "null" : std::isnan(v.d_) ? "NaN" : v.d_ > 0 ? "Infinity" : "-Infinity"; else o += repr_double(v.d_); break;
    case V::STR: esc(o, v.s_->s, ascii); break;
    case V::ARR: { o += '['; bool f = true; for (auto& x : v.a_->v) { if (!f) o += comma; f = false; dump(o, x, comma, colon, ascii, nan); } o += ']'; break; }
    case V::OBJ: { o += '{'; bool f = true; for (auto& x : v.o_->v) { if (!f) o += comma; f = false; esc(o, x.first.s(), ascii); o += colon; dump(o, x.second, comma, colon, ascii, nan); } o += '}'; break; }
  }
}
}  // namespace
V parse_json(const char* p, size_t n, int max_depth) {
  P x{p, p + n, max_depth}; V v = x.val(1); x.ws();
  if (x.p != x.e) throw JsonError{"Extra data"};
  return v;
}
void dump_to(str& out, const V& v) { dump(out, v, ",", ":", false, false); }
str dumps(const V& v) { str o; dump_to(o, v); return o; }
str dumps_db(const V& v) { str o; dump(o, v, ", ", ": ", true, true); return o; }
str dumps_ascii(const V& v) { str o; dump(o, v, ",", ":", true, false); return o; }

str repr_double(double d) {
  if (std::isnan(d)) return "nan"; if (std::isinf(d)) return d > 0 ? "inf" : "-inf";
  if (d == 0) return std::signbit(d) ? "-0.0" : "0.0";
  char b[40]; auto r = std::to_chars(b, b + 40, d, std::chars_format::scientific);
  str s(b, r.ptr - b), sign; if (s[0] == '-') { sign = "-"; s.erase(0, 1); }
  size_t x = s.find('e'); int ex = atoi(s.c_str() + x + 1); str dig = s.substr(0, x);
  if (dig.size() > 1) dig.erase(1, 1);
  if (ex < -4 || ex >= 16) { str m = dig.substr(0, 1); if (dig.size() > 1) m += "." + dig.substr(1); snprintf(b, 40, "e%c%02d", ex < 0 ? '-' : '+', abs(ex)); return sign + m + b; }
  if (ex < 0) return sign + "0." + str(-ex - 1, '0') + dig;
  if ((int)dig.size() <= ex + 1) return sign + dig + str(ex + 1 - dig.size(), '0') + ".0";
  return sign + dig.substr(0, ex + 1) + "." + dig.substr(ex + 1);
}
str prepr(const V& v) {
  switch (v.t) {
    case V::NUL: return "None"; case V::BOOL: return v.b_ ? "True" : "False";
    case V::INT: return std::to_string(v.i_); case V::DBL: return repr_double(v.d_);
    case V::STR: {
      const str& s = v.s(); char q = s.find('\'') != str::npos && s.find('"') == str::npos ? '"' : '\'';
      str o(1, q);
      for (unsigned char c : s) {
        if (c == '\\' || c == q) { o += '\\'; o += (char)c; } else if (c == '\n') o += "\\n"; else if (c == '\r') o += "\\r"; else if (c == '\t') o += "\\t";
        else if (c < 0x20 || c == 0x7f) { char b[8]; snprintf(b, 8, "\\x%02x", c); o += b; } else o += (char)c;
      }
      return o + q;
    }
    case V::ARR: { str o = "["; for (size_t i = 0; i < v.size(); i++) o += (i ? ", " : "") + prepr(v.at(i)); return o + "]"; }
    case V::OBJ: { str o = "{"; bool f = true; for (auto& p : v.kv()) { if (!f) o += ", "; f = false; o += prepr(V(p.first)) + ": " + prepr(p.second); } return o + "}"; }
  }
  return "";
}
str pstr(const V& v) { return v.is_str() ? v.s() : prepr(v); }
str fmt(const char* f, ...) {
  char b[512]; va_list a, a2; va_start(a, f); va_copy(a2, a); int n = vsnprintf(b, sizeof b, f, a); va_end(a);
  str o; if (n < (int)sizeof b) o.assign(b, n > 0 ? n : 0); else { o.resize(n + 1); vsnprintf(&o[0], n + 1, f, a2); o.resize(n); } va_end(a2); return o;
}
double round_nd(double x, int nd) { if (!std::isfinite(x)) return x; char b[400]; snprintf(b, sizeof b, "%.*f", nd < 0 ? 0 : nd, x); return strtod(b, nullptr); }

size_t ulen(const str& s) { size_t n = 0; for (unsigned char c : s) n += (c & 0xC0) != 0x80; return n; }
str usub(const str& s, size_t from, size_t n) {
  size_t i = 0, k = 0, a = str::npos;
  for (; i < s.size(); i++) if (((unsigned char)s[i] & 0xC0) != 0x80) { if (k == from) a = i; if (n != (size_t)-1 && k == from + n) break; k++; }
  return a == str::npos ? str() : s.substr(a, i - a);
}
// Python's str.isspace() characters: how many bytes of one start at s[i] (0: not a space)
static size_t ws(const str& s, size_t i) {
  unsigned char c = s[i];
  if (c == ' ' || (c >= 9 && c <= 13) || (c >= 0x1c && c <= 0x1f)) return 1;
  if (c < 0xC2 || i + 1 >= s.size()) return 0;
  unsigned char d = s[i + 1], e = i + 2 < s.size() ? (unsigned char)s[i + 2] : 0;
  if (c == 0xC2) return d == 0x85 || d == 0xA0 ? 2 : 0;
  if (c == 0xE1) return d == 0x9A && e == 0x80 ? 3 : 0;
  if (c == 0xE2) return (d == 0x80 && ((e >= 0x80 && e <= 0x8A) || e == 0xA8 || e == 0xA9 || e == 0xAF)) || (d == 0x81 && e == 0x9F) ? 3 : 0;
  return c == 0xE3 && d == 0x80 && e == 0x80 ? 3 : 0;
}
str strip(const str& s) {
  size_t a = 0, b = 0;
  while (a < s.size()) { size_t n = ws(s, a); if (!n) break; a += n; }
  for (size_t i = a; i < s.size();) { size_t n = ws(s, i); if (n) i += n; else b = ++i; }
  return b > a ? s.substr(a, b - a) : str();
}
str lower(const str& s) {
  str o; o.reserve(s.size());
  for (size_t i = 0; i < s.size(); i++) {
    unsigned char c = s[i];
    if (c >= 'A' && c <= 'Z') o += (char)(c + 32);
    else if ((c & 0xE0) == 0xC0 && i + 1 < s.size()) {
      unsigned u = (c & 31) << 6 | (s[i + 1] & 63);
      if ((u >= 0xC0 && u <= 0xDE && u != 0xD7) || (u >= 0x391 && u <= 0x3A9) || (u >= 0x410 && u <= 0x42F)) u += 32;
      else if (u >= 0x400 && u <= 0x40F) u += 80;
      else if (u >= 0x100 && u <= 0x17F && !(u & 1) && u != 0x130 && u != 0x138 && !(u >= 0x139 && u <= 0x148) && u < 0x178) u += 1;
      o += (char)(0xC0 | u >> 6); o += (char)(0x80 | (u & 63)); i++;
    } else o += (char)c;
  }
  return o;
}
bool starts(const str& s, const str& p) { return s.compare(0, p.size(), p) == 0; }
bool ends(const str& s, const str& p) { return s.size() >= p.size() && s.compare(s.size() - p.size(), p.size(), p) == 0; }
bool has_sub(const str& s, const str& sub) { return s.find(sub) != str::npos; }
std::vector<str> split(const str& s, char c) { std::vector<str> o; size_t a = 0; for (;;) { size_t b = s.find(c, a); if (b == str::npos) { o.push_back(s.substr(a)); return o; } o.push_back(s.substr(a, b - a)); a = b + 1; } }
std::vector<str> split_ws(const str& s) {
  std::vector<str> o; size_t i = 0, n;
  while (i < s.size()) {
    if ((n = ws(s, i))) { i += n; continue; }
    size_t a = i; while (i < s.size() && !ws(s, i)) i++;
    o.push_back(s.substr(a, i - a));
  }
  return o;
}
str join(const std::vector<str>& v, const str& sep) { str o; for (size_t i = 0; i < v.size(); i++) { if (i) o += sep; o += v[i]; } return o; }
str replace_all(str s, const str& a, const str& b) { if (a.empty()) return s; size_t i = 0; while ((i = s.find(a, i)) != str::npos) { s.replace(i, a.size(), b); i += b.size(); } return s; }
