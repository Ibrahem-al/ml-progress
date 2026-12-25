#include "re.h"
#include <CoreFoundation/CoreFoundation.h>
#include <cstring>

// ------------------------------------------------------------------ characters
namespace uc {
uint32_t next(const char* p, const char* e, int& n) {
  auto u = (const unsigned char*)p; uint32_t c = u[0]; ptrdiff_t left = e - p;
  auto cont = [&](int k) { return (u[k] & 0xC0) == 0x80; };
  n = 1;
  if (c < 0x80) return c;
  if (c >= 0xC2 && c < 0xE0 && left >= 2 && cont(1)) { n = 2; return (c & 31) << 6 | (u[1] & 63); }
  if (c >= 0xE0 && c < 0xF0 && left >= 3 && cont(1) && cont(2)) { n = 3; return (c & 15) << 12 | (u[1] & 63) << 6 | (u[2] & 63); }
  if (c >= 0xF0 && c < 0xF5 && left >= 4 && cont(1) && cont(2) && cont(3)) { n = 4; return (c & 7) << 18 | (u[1] & 63) << 12 | (u[2] & 63) << 6 | (u[3] & 63); }
  return 0xDC00 | c;
}
void put(str& o, uint32_t c) {
  if (c < 0x80) o += (char)c;
  else if (c < 0x800) { o += (char)(0xC0 | c >> 6); o += (char)(0x80 | (c & 63)); }
  else if (c < 0x10000) { o += (char)(0xE0 | c >> 12); o += (char)(0x80 | ((c >> 6) & 63)); o += (char)(0x80 | (c & 63)); }
  else { o += (char)(0xF0 | c >> 18); o += (char)(0x80 | ((c >> 12) & 63)); o += (char)(0x80 | ((c >> 6) & 63)); o += (char)(0x80 | (c & 63)); }
}
static bool cf(CFCharacterSetPredefinedSet s, uint32_t c) { return CFCharacterSetIsLongCharacterMember(CFCharacterSetGetPredefined(s), c); }
bool word(uint32_t c) {
  if (c < 0x80) return (c | 32) - 'a' < 26 || c - '0' < 10 || c == '_';
  if (c < 0x100) return c == 0xAA || c == 0xB2 || c == 0xB3 || c == 0xB5 || c == 0xB9 || c == 0xBA || (c >= 0xBC && c <= 0xBE) || (c >= 0xC0 && c != 0xD7 && c != 0xF7);
  if (c >= 0x2010 && c <= 0x2064) return false;
  if (c >= 0x17000 && c <= 0x18D08) return true;                                   // Tangut: missing in CoreFoundation's set of letters
  return cf(kCFCharacterSetAlphaNumeric, c) && !cf(kCFCharacterSetNonBase, c);     // letters and numbers, without the marks
}
bool digit(uint32_t c) { return c < 0x80 ? c - '0' < 10 : c >= 0x660 && cf(kCFCharacterSetDecimalDigit, c); }
bool space(uint32_t c) {
  return c == ' ' || (c >= 9 && c <= 13) || (c >= 0x1c && c <= 0x1f) || c == 0x85 || c == 0xA0 || c == 0x1680 ||
         (c >= 0x2000 && c <= 0x200A) || c == 0x2028 || c == 0x2029 || c == 0x202F || c == 0x205F || c == 0x3000;
}
int decimal(uint32_t c) {
  if (c < 0x80) return c - '0' < 10 ? (int)(c - '0') : -1;
  if (!digit(c)) return -1;
  uint32_t a = c; while (digit(a - 1)) a--;      // every run of decimal digits starts with a zero
  return (int)((c - a) % 10);
}
static bool may_be_cased(uint32_t c) {
  static const uint32_t R[][2] = {{0x100, 0x587}, {0x10A0, 0x10FF}, {0x13A0, 0x13FF}, {0x1C80, 0x1CBF}, {0x1D79, 0x1FFF}, {0x2100, 0x2188},
      {0x24B6, 0x24E9}, {0x2C00, 0x2D2F}, {0xA640, 0xA7FF}, {0xAB30, 0xABBF}, {0xFB00, 0xFB17}, {0xFF21, 0xFF5A}, {0x10400, 0x10DFF},
      {0x118A0, 0x118DF}, {0x16E40, 0x16EFF}, {0x1E900, 0x1E943}};
  for (auto& r : R) if (c >= r[0] && c <= r[1]) return true;
  return false;
}
static str cfmap(uint32_t c, bool fold) {
  UniChar u[2]; CFIndex n = 1;
  if (c >= 0x10000) { u[0] = (UniChar)(0xD800 + ((c - 0x10000) >> 10)); u[1] = (UniChar)(0xDC00 + (c & 1023)); n = 2; } else u[0] = (UniChar)c;
  str o;
  CFMutableStringRef s = CFStringCreateMutable(nullptr, 0);
  CFStringAppendCharacters(s, u, n);
  if (fold) CFStringFold(s, kCFCompareCaseInsensitive, nullptr); else CFStringLowercase(s, nullptr);
  char b[64]; CFIndex used = 0;
  CFStringGetBytes(s, CFRangeMake(0, CFStringGetLength(s)), kCFStringEncodingUTF8, 0, false, (UInt8*)b, sizeof b, &used);
  o.assign(b, (size_t)used); CFRelease(s);
  return o;
}
uint32_t lower1(uint32_t c) {
  if (c < 0x80) return c - 'A' < 26 ? c + 32 : c;
  if (c < 0x100) return c >= 0xC0 && c <= 0xDE && c != 0xD7 ? c + 32 : c;
  if ((c >= 0x391 && c <= 0x3A9 && c != 0x3A2) || (c >= 0x410 && c <= 0x42F)) return c + 32;
  if (c >= 0x400 && c <= 0x40F) return c + 80;
  if ((c >= 0x3B1 && c <= 0x3C9) || (c >= 0x430 && c <= 0x45F) || !may_be_cased(c)) return c;
  str l = cfmap(c, false); int n;
  return l.empty() ? c : at(l, 0, n);
}
// Lower-case characters with the same upper case (sre_compile._equivalences): re.I takes them for the same letter.
static const uint16_t EQ[][3] = {{0x69, 0x131}, {0x73, 0x17f}, {0xb5, 0x3bc}, {0x345, 0x3b9, 0x1fbe}, {0x390, 0x1fd3}, {0x3b0, 0x1fe3}, {0x3b2, 0x3d0},
    {0x3b5, 0x3f5}, {0x3b8, 0x3d1}, {0x3ba, 0x3f0}, {0x3c0, 0x3d6}, {0x3c1, 0x3f1}, {0x3c2, 0x3c3}, {0x3c6, 0x3d5}, {0x1e61, 0x1e9b}, {0xfb05, 0xfb06}};
uint32_t fold1(uint32_t c) {
  c = lower1(c);
  if (c >= 0x80) for (auto& q : EQ) if (c == q[1] || (q[2] && c == q[2])) return q[0];
  return c;
}
bool ascii(const str& s) { for (unsigned char c : s) if (c >= 0x80) return false; return true; }
str lower(const str& s) {
  str o; o.reserve(s.size());
  for (size_t i = 0; i < s.size();) {
    unsigned char c = s[i];
    if (c < 0x80) { o += (char)lower1(c); i++; continue; }
    int n; uint32_t u = at(s, i, n);
    if (n == 1) o += (char)c; else if (u == 0x130) o += "i\xCC\x87"; else put(o, lower1(u));
    i += n;
  }
  return o;
}
str casefold(const str& s) {
  str o; o.reserve(s.size());
  for (size_t i = 0; i < s.size();) {
    unsigned char c = s[i];
    if (c < 0x80) { o += (char)lower1(c); i++; continue; }
    int n; uint32_t u = at(s, i, n);
    if (n == 1) o += (char)c; else if (u < 0xB5 || (u >= 0x590 && !may_be_cased(u))) o.append(s, i, n); else o += cfmap(u, true);
    i += n;
  }
  return o;
}
str strip(const str& s) {
  size_t a = 0, b = s.size(); int n;
  while (a < b && space(at(s, a, n))) a += n;
  while (b > a) {
    size_t q = b - 1; while (q > a && ((unsigned char)s[q] & 0xC0) == 0x80) q--;
    if (!space(at(s, q, n))) break;
    b = q;
  }
  return s.substr(a, b - a);
}
std::vector<str> split_ws(const str& s) {
  std::vector<str> o; int n;
  for (size_t i = 0; i < s.size();) {
    while (i < s.size() && space(at(s, i, n))) i += n;
    size_t a = i; while (i < s.size() && !space(at(s, i, n))) i += n;
    if (i > a) o.push_back(s.substr(a, i - a));
  }
  return o;
}
}  // namespace uc

// ------------------------------------------------------------------ the compiled form: one word per step, op | arg << 8
namespace {
enum Op : uint8_t { DONE, CHAR, CHARI, ANY, ANYNL, SET,          // the last five match one character
  SPLIT, SPLITJ, JMP, SAVE, BOS, BOL, EOL, EOLM, EOS, WB, NWB, BREF, BREFI, LOOK, NLOOK, ENDLOOK, BACK, RUN, RUNL, CHECK };
// SPLIT x: try the next step first, then x. SPLITJ x: the other way round. RUN min, max, <one-character op>: greedy; RUNL: lazy.
// CHECK slot, x: go to x when this round of a loop matched nothing.
enum { W = 1, NW = 2, D = 4, ND = 8, SP = 16, NSP = 32 };
struct CSet { uint32_t a[4] = {}; uint16_t r0 = 0, rn = 0; uint8_t cats = 0; bool neg = false, ic = false; };   // a: the answer for ASCII
struct Back { uint32_t pc, pos, aux; };            // the two top bits of pc: what kind of step back this is
enum : uint32_t { K_ALT = 0, K_CAP = 1u << 30, K_RUN = 2u << 30, K_LAZY = 3u << 30, K_MASK = 3u << 30 };
enum { SLOTS = 2 * Match::MAXG + 8, INF = UINT32_MAX };
}
struct ReProg {
  std::vector<uint32_t> code; std::vector<CSet> sets; std::vector<std::pair<uint32_t, uint32_t>> ranges;
  std::vector<std::pair<str, int>> names;
  uint32_t first[8] = {};                          // the bytes a match can start with
  bool any = false, anchored = false;              // any: it can start with anything, or be empty
  int must = -1, must2 = -1;                       // every match contains this byte (or this one)
  int only = -1;                                   // the only byte it can start with
  int groups = 1, slots = 0;
  const Re* owner = nullptr; ReProg* nxt = nullptr;
};
static ReProg* g_all = nullptr;

namespace {
bool inset(const ReProg& P, const CSet& s, uint32_t c) {
  if (c >= 0x80 && s.ic) c = uc::lower1(c);
  if (c < 0x80) return s.a[c >> 5] >> (c & 31) & 1;
  bool in = false;
  for (int i = 0; i < s.rn && !in; i++) in = c >= P.ranges[s.r0 + i].first && c <= P.ranges[s.r0 + i].second;
  if (!in && s.cats & (W | NW)) in = s.cats & (uc::word(c) ? W : NW);
  if (!in && s.cats & (D | ND)) in = s.cats & (uc::digit(c) ? D : ND);
  if (!in && s.cats & (SP | NSP)) in = s.cats & (uc::space(c) ? SP : NSP);
  return in != s.neg;
}

struct Compiler {
  enum T { EMPTY, ONE, CAT, ALT, GROUP, REP, LOOKA, ZERO, REF };
  struct Node { T t; uint32_t a = 0, b = 0; bool lazy = false, neg = false, behind = false; std::vector<int> k; };
  ReProg& P; const char *p, *e; std::vector<Node> n; int marks = 0;
  [[noreturn]] void bad(const char* why) { throw std::logic_error(str("regex: ") + why); }
  int add(Node x) { n.push_back(std::move(x)); return (int)n.size() - 1; }
  int one(uint32_t op, uint32_t arg) { return add({ONE, op | arg << 8}); }
  bool eat(char c) { if (p < e && *p == c) { p++; return true; } return false; }
  uint32_t cp() { if (p >= e) bad("unexpected end"); int k; uint32_t c = uc::next(p, e, k); p += k; return c; }
  uint32_t hex(int k) { uint32_t v = 0; while (k--) { int c = p < e ? *p++ : 0; int d = c >= '0' && c <= '9' ? c - '0' : (c | 32) >= 'a' && (c | 32) <= 'f' ? (c | 32) - 'a' + 10 : -1; if (d < 0) bad("bad escape"); v = v << 4 | (uint32_t)d; } return v; }
  int lit(uint32_t c, unsigned fl) {
    if (!(fl & Re::I) || (c < 0x80 && (c | 32) - 'a' >= 26)) return one(CHAR, c);
    return one(CHARI, uc::fold1(c));
  }
  static int cat_of(char c) { switch (c) { case 'w': return W; case 'W': return NW; case 'd': return D; case 'D': return ND; case 's': return SP; case 'S': return NSP; } return 0; }
  uint32_t esc_char(char c) {
    switch (c) {
      case 'n': return '\n'; case 't': return '\t'; case 'r': return '\r'; case 'f': return '\f'; case 'v': return '\v'; case 'a': return 7; case '0': return 0;
      case 'x': return hex(2); case 'u': return hex(4);
    }
    if ((unsigned char)c < 0x80 && ((c | 32) - 'a' < 26u || (unsigned)(c - '0') < 10)) bad("unknown escape");
    return (unsigned char)c;
  }
  struct Build { bool m[128] = {}; std::vector<std::pair<uint32_t, uint32_t>> r; int cats = 0; };
  void add_range(Build& s, uint32_t lo, uint32_t hi, bool ic) {
    auto put = [&](uint32_t c) { if (c < 0x80) s.m[c] = true; else s.r.push_back({c, c}); };
    if (!ic) { for (uint32_t c = lo; c <= hi && c < 0x80; c++) s.m[c] = true; if (hi >= 0x80) s.r.push_back({std::max(lo, 0x80u), hi}); return; }
    if (hi - lo > 4096) { s.r.push_back({std::max(lo, 0x80u), hi}); hi = 0x7F; }
    for (uint32_t c = lo; c <= hi; c++) {
      uint32_t l = uc::lower1(c); put(l);
      for (auto& q : uc::EQ) if (l == q[0] || l == q[1] || (q[2] && l == q[2])) for (uint32_t x : q) if (x && x != l) put(x);
    }
  }
  int set(Build& s, bool neg, bool ic) {
    CSet c; c.neg = neg; c.ic = ic; c.cats = (uint8_t)s.cats;
    for (uint32_t i = 0; i < 128; i++) {
      bool in = s.m[ic ? uc::lower1(i) : i] || s.cats & ((uc::word(i) ? W : NW) | (uc::digit(i) ? D : ND) | (uc::space(i) ? SP : NSP));
      if (in != neg) c.a[i >> 5] |= 1u << (i & 31);
    }
    c.r0 = (uint16_t)P.ranges.size(); c.rn = (uint16_t)s.r.size();
    if (!c.rn) for (size_t i = 0; i < P.sets.size(); i++) { auto& o = P.sets[i]; if (!o.rn && o.cats == c.cats && o.neg == neg && o.ic == ic && !memcmp(o.a, c.a, sizeof c.a)) return one(SET, (uint32_t)i); }
    P.ranges.insert(P.ranges.end(), s.r.begin(), s.r.end());
    P.sets.push_back(c);
    return one(SET, (uint32_t)P.sets.size() - 1);
  }
  int klass(unsigned fl) {
    Build s; bool neg = eat('^'), head = true, ic = fl & Re::I;
    for (;; head = false) {
      if (p >= e) bad("unterminated class");
      if (*p == ']' && !head) { p++; break; }
      auto item = [&](int& cat) -> uint32_t {
        cat = 0; if (*p != '\\') return cp();
        p++; if (p >= e) bad("bad escape");
        if ((unsigned char)*p >= 0x80) return cp();
        char c = *p++; if ((cat = cat_of(c))) return 0;
        return c == 'b' ? 8 : esc_char(c);
      };
      int cat, cat2; uint32_t lo = item(cat), hi = lo;
      if (cat) { s.cats |= cat; continue; }
      if (e - p >= 2 && *p == '-' && p[1] != ']') { p++; hi = item(cat2); if (cat2 || hi < lo) bad("bad range"); }
      add_range(s, lo, hi, ic);
    }
    return set(s, neg, ic);
  }
  int group(unsigned& fl) {                        // after "("
    if (!eat('?')) return capture("", fl);
    if (p >= e) bad("bad group");
    char c = *p++;
    if (c == ':') { int x = alt(fl); close(); return x; }
    if (c == '=' || c == '!') { int x = alt(fl); close(); Node z{LOOKA}; z.neg = c == '!'; z.k = {x}; return add(z); }
    if (c == '<') { char d = p < e ? *p++ : 0; if (d != '=' && d != '!') bad("bad group"); int x = alt(fl); close(); Node z{LOOKA}; z.neg = d == '!'; z.behind = true; z.k = {x}; return add(z); }
    if (c == '#') { while (p < e && *p != ')') p++; close(); return add({EMPTY}); }
    if (c == 'P') {
      char d = p < e ? *p++ : 0; str name;
      if (d == '<') { while (p < e && *p != '>') name += *p++; p++; return capture(name, fl); }
      if (d == '=') { while (p < e && *p != ')') name += *p++; close(); for (auto& x : P.names) if (x.first == name) return add({REF, (uint32_t)x.second, fl & Re::I}); }
      bad("bad group");
    }
    unsigned f = fl;
    for (p--; p < e && *p != ')' && *p != ':'; p++) f |= *p == 'i' ? Re::I : *p == 'm' ? Re::M : *p == 's' ? Re::S : (bad("unknown flag"), 0);
    if (eat(')')) { fl = f; return add({EMPTY}); }  // (?i): for the rest of the pattern
    p++; int x = alt(f); close(); return x;
  }
  void close() { if (!eat(')')) bad("missing )"); }
  int capture(const str& name, unsigned fl) {
    int g = P.groups++; if (P.groups > Match::MAXG) bad("too many groups");
    if (!name.empty()) P.names.push_back({name, g});
    int x = alt(fl); close(); Node z{GROUP, (uint32_t)g}; z.k = {x}; return add(z);
  }
  int atom(unsigned& fl) {
    if ((unsigned char)*p >= 0x80) return lit(cp(), fl);
    char c = *p++;
    switch (c) {
      case '(': return group(fl);
      case '[': return klass(fl);
      case '.': return one(fl & Re::S ? ANYNL : ANY, 0);
      case '^': return add({ZERO, fl & Re::M ? BOL : BOS});
      case '$': return add({ZERO, fl & Re::M ? EOLM : EOL});
      case '*': case '+': case '?': bad("nothing to repeat");
      case '\\': break;
      default: return lit((unsigned char)c, fl);
    }
    if (p >= e) bad("bad escape");
    if ((unsigned char)*p >= 0x80) return lit(cp(), fl);
    c = *p++;
    if (int k = cat_of(c)) { Build s; s.cats = k; return set(s, false, false); }
    switch (c) { case 'b': return add({ZERO, WB}); case 'B': return add({ZERO, NWB}); case 'A': return add({ZERO, BOS}); case 'Z': return add({ZERO, EOS}); }
    if (c >= '1' && c <= '9') { uint32_t g = (uint32_t)(c - '0'); if (p < e && *p >= '0' && *p <= '9') g = g * 10 + (uint32_t)(*p++ - '0'); if ((int)g >= P.groups) bad("bad group reference"); return add({REF, g, fl & Re::I}); }
    return lit(esc_char(c), fl);
  }
  bool braces(uint32_t& mn, uint32_t& mx) {        // {m} {m,} {,n} {m,n}; anything else is ordinary text
    const char* q = p + 1; auto num = [&](uint32_t& v) { bool any = false; for (v = 0; q < e && *q >= '0' && *q <= '9'; q++) { v = v * 10 + (uint32_t)(*q - '0'); any = true; if (v > 1000000) bad("repeat too large"); } return any; };
    bool a = num(mn), c = false;
    if (q < e && *q == ',') { q++; c = true; if (!num(mx)) mx = INF; } else mx = mn;
    if (q >= e || *q != '}' || (!a && !c)) return false;
    p = q + 1; return true;
  }
  int cat(unsigned& fl) {
    Node z{CAT};
    while (p < e && *p != '|' && *p != ')') {
      int x = atom(fl);
      while (p < e) {
        uint32_t mn, mx;
        if (*p == '*') { mn = 0; mx = INF; p++; } else if (*p == '+') { mn = 1; mx = INF; p++; } else if (*p == '?') { mn = 0; mx = 1; p++; }
        else if (*p != '{' || !braces(mn, mx)) break;
        if (mx < mn) bad("bad repeat");
        Node r{REP, mn, mx}; r.lazy = eat('?'); r.k = {x}; x = add(r);
      }
      z.k.push_back(x);
    }
    return z.k.size() == 1 ? z.k[0] : add(z);
  }
  int alt(unsigned fl) {
    Node z{ALT}; do z.k.push_back(cat(fl)); while (eat('|'));
    return z.k.size() == 1 ? z.k[0] : add(z);
  }

  std::pair<uint32_t, uint32_t> width(int i) {     // in characters
    Node& x = n[i]; uint64_t a = 0, b = 0;
    switch (x.t) {
      case ONE: return {1, 1};
      case CAT: for (int k : x.k) { auto w = width(k); a += w.first; b += w.second; } break;
      case ALT: a = INF; for (int k : x.k) { auto w = width(k); a = std::min<uint64_t>(a, w.first); b = std::max<uint64_t>(b, w.second); } break;
      case GROUP: return width(x.k[0]);
      case REP: { auto w = width(x.k[0]); a = (uint64_t)w.first * x.a; b = w.second ? (uint64_t)w.second * x.b : 0; break; }
      case REF: b = INF; break;
      default: break;
    }
    return {(uint32_t)std::min<uint64_t>(a, INF), (uint32_t)std::min<uint64_t>(b, INF)};
  }
  uint32_t emit(uint32_t op, uint32_t arg = 0) { P.code.push_back(op | arg << 8); return (uint32_t)P.code.size() - 1; }
  void land(uint32_t at) { P.code[at] |= (uint32_t)P.code.size() << 8; }
  void gen(int i) {
    Node x = n[i];
    switch (x.t) {
      case EMPTY: break;
      case ONE: P.code.push_back(x.a); break;
      case CAT: for (int k : x.k) gen(k); break;
      case ZERO: emit(x.a); break;
      case REF: emit(x.b ? BREFI : BREF, x.a); break;
      case GROUP: emit(SAVE, 2 * x.a); gen(x.k[0]); emit(SAVE, 2 * x.a + 1); break;
      case ALT: {
        std::vector<uint32_t> out;
        for (size_t j = 0; j < x.k.size(); j++) {
          if (j + 1 == x.k.size()) { gen(x.k[j]); break; }
          uint32_t s = emit(SPLIT); gen(x.k[j]); out.push_back(emit(JMP)); land(s);
        }
        for (uint32_t j : out) land(j);
        break;
      }
      case LOOKA: {
        uint32_t s = emit(x.neg ? NLOOK : LOOK);
        if (!x.behind) gen(x.k[0]);
        else {                                     // each alternative steps back by its own width
          int c = x.k[0]; std::vector<int> alts = n[c].t == ALT ? n[c].k : std::vector<int>{c}; std::vector<uint32_t> out;
          for (size_t j = 0; j < alts.size(); j++) {
            auto w = width(alts[j]); if (w.first != w.second) bad("look-behind requires fixed-width pattern");
            uint32_t sp = 0; bool last = j + 1 == alts.size(); if (!last) sp = emit(SPLIT);
            emit(BACK, w.first); gen(alts[j]);
            if (!last) { out.push_back(emit(JMP)); land(sp); }
          }
          for (uint32_t j : out) land(j);
        }
        emit(ENDLOOK); land(s);
        break;
      }
      case REP: {
        int c = x.k[0];
        if (n[c].t == ONE) { emit(x.lazy ? RUNL : RUN, x.a); P.code.push_back(x.b); P.code.push_back(n[c].a); break; }
        if (x.a > 1000 || (x.b != INF && x.b > 1000)) bad("repeat too large");
        uint32_t split = x.lazy ? SPLITJ : SPLIT;
        for (uint32_t j = 0; j < x.a; j++) gen(c);
        if (x.b == INF) {
          bool empty = width(c).first == 0; uint32_t top = emit(split), slot = 0;
          if (empty) { slot = (uint32_t)(2 * Match::MAXG + marks++); if (slot >= SLOTS) bad("too many loops"); emit(SAVE, slot); }
          gen(c);
          uint32_t chk = 0; if (empty) { chk = emit(CHECK, slot); P.code.push_back(0); }
          emit(JMP, top); land(top); if (empty) P.code[chk + 1] = (uint32_t)P.code.size();
        } else {
          std::vector<uint32_t> out;
          for (uint32_t j = x.a; j < x.b; j++) { out.push_back(emit(split)); gen(c); }
          for (uint32_t j : out) land(j);
        }
        break;
      }
    }
  }
  // The bytes a match can start with; true: it can be empty (or start with anything)
  bool first(int i, uint32_t* f) {
    Node& x = n[i]; auto put = [&](uint32_t c) { f[c >> 5] |= 1u << (c & 31); };
    auto high = [&] { for (uint32_t c = 0xC0; c < 256; c++) put(c); };
    switch (x.t) {
      case ONE: {
        uint32_t op = x.a & 255, a = x.a >> 8;
        if (op == CHAR) { if (a < 0x80) put(a); else high(); }
        else if (op == CHARI) { if (a < 0x80) { put(a); put(a - 32); } if (a >= 0x80 || a == 'i' || a == 's' || a == 'k') high(); }
        else if (op == SET) { auto& s = P.sets[a]; for (uint32_t c = 0; c < 128; c++) if (s.a[c >> 5] >> (c & 31) & 1) put(c); if (s.neg || s.cats || s.rn || s.ic) high(); }
        else { for (uint32_t c = 0; c < 128; c++) put(c); high(); }
        return false;
      }
      case CAT: for (int k : x.k) if (!first(k, f)) return false; return true;
      case ALT: { bool z = false; for (int k : x.k) z |= first(k, f); return z; }
      case GROUP: return first(x.k[0], f);
      case REP: return first(x.k[0], f) || x.a == 0;
      case REF: for (int c = 0; c < 8; c++) f[c] = ~0u; return true;
      default: return true;
    }
  }
  // One or two bytes of which every match contains at least one: a text without them needs no matching at all
  struct Must { int a = -1, b = -1; int rank() const { return a < 0 ? 0 : uc::word((uint32_t)a) || (b >= 0 && uc::word((uint32_t)b)) ? 1 : b < 0 ? 3 : 2; } };
  Must must(int i) {
    Node& x = n[i]; Must r;
    auto join = [](Must& m, int c) { if (c < 0 || c == m.a || c == m.b) return true; if (m.a < 0) m.a = c; else if (m.b < 0) m.b = c; else return false; return true; };
    if (x.t == ONE && (x.a & 255) == CHAR && x.a >> 8 < 0x80) r.a = (int)(x.a >> 8);
    else if (x.t == ONE && (x.a & 255) == SET) {
      auto& s = P.sets[x.a >> 8]; if (s.neg || s.cats || s.rn || s.ic) return r;
      for (int c = 0; c < 128; c++) if (s.a[c >> 5] >> (c & 31) & 1 && !join(r, c)) return Must();
    }
    else if (x.t == CAT) { for (int k : x.k) { Must m = must(k); if (m.rank() > r.rank()) r = m; } }
    else if (x.t == ALT) { for (int k : x.k) { Must m = must(k); if (m.a < 0 || !join(r, m.a) || !join(r, m.b)) return Must(); } }
    else if (x.t == GROUP || (x.t == REP && x.a > 0)) return must(x.k[0]);
    return r;
  }
  void run(unsigned fl) {
    int root = alt(fl); if (p < e) bad("unbalanced )");
    gen(root); emit(DONE);
    P.any = first(root, P.first); Must m = must(root); P.must = m.a; P.must2 = m.b;
    int bits = 0; for (int c = 0; c < 256; c++) if (P.first[c >> 5] >> (c & 31) & 1) { bits++; P.only = c; }
    if (bits != 1 || P.only >= 0x80) P.only = -1;
    P.anchored = P.code[0] == BOS;
    P.slots = 2 * Match::MAXG + marks;
    P.code.shrink_to_fit(); P.sets.shrink_to_fit(); P.ranges.shrink_to_fit(); P.names.shrink_to_fit();
  }
};

// ------------------------------------------------------------------ the matcher: its own stack, so long inputs cannot overflow the real one
std::vector<Back> g_stack;
struct VM {
  const ReProg& P; const char *b, *e; std::vector<Back>& st = g_stack; uint32_t cap[SLOTS];
  bool full = false; const char* not_empty_at = nullptr; const char* end = nullptr;
  uint32_t seen_pc = INF; const char *seen_b = nullptr, *seen_e = nullptr;      // the last unbounded run

  uint32_t off(const char* p) const { return (uint32_t)(p - b); }
  const char* prev(const char* p) const { p--; for (int k = 0; k < 3 && p > b && ((unsigned char)*p & 0xC0) == 0x80; k++) p--; return p; }
  bool word_at(const char* p) const { if (p >= e) return false; int n; return uc::word(uc::next(p, e, n)); }
  bool one(uint32_t w, const char*& p) const { return one(w, p, e); }
  bool one(uint32_t w, const char*& p, const char* e) const {
    if (p >= e) return false;
    unsigned char c = *p; uint32_t a = w >> 8; int n = 1;
    switch (w & 255) {
      case CHAR: if (c < 0x80) { if (c != a) return false; } else if (uc::next(p, e, n) != a) return false; break;
      case CHARI: if (c < 0x80) { if (uc::lower1(c) != a) return false; } else if (uc::fold1(uc::next(p, e, n)) != a) return false; break;
      case ANY: if (c == '\n') return false; if (c >= 0x80) uc::next(p, e, n); break;
      case ANYNL: if (c >= 0x80) uc::next(p, e, n); break;
      default: { auto& s = P.sets[a]; if (c < 0x80) { if (!(s.a[c >> 5] >> (c & 31) & 1)) return false; } else if (!inset(P, s, uc::next(p, e, n))) return false; }
    }
    p += n; return true;
  }
  bool hopeless(uint32_t pc, const char* p) const {      // the step at pc cannot match here (only what is cheap to see)
    uint32_t w = P.code[pc], a = w >> 8; unsigned char c = p < e ? *p : 0;
    switch (w & 255) {
      case CHAR: return p >= e || (c < 0x80 && c != a);
      case CHARI: return p >= e || (c < 0x80 && uc::lower1(c) != a);
      case SET: return p >= e || (c < 0x80 && !(P.sets[a].a[c >> 5] >> (c & 31) & 1));
    }
    return false;
  }
  bool same(const char*& p, int g, bool ic) const {
    if (cap[2 * g] == INF || cap[2 * g + 1] == INF) return false;
    const char *q = b + cap[2 * g], *qe = b + cap[2 * g + 1], *r = p;
    if (!ic) { if (e - p < qe - q || memcmp(p, q, (size_t)(qe - q))) return false; p += qe - q; return true; }
    while (q < qe) { if (r >= e) return false; int n, m; if (uc::lower1(uc::next(q, qe, n)) != uc::lower1(uc::next(r, e, m))) return false; q += n; r += m; }
    p = r; return true;
  }
  bool run(uint32_t pc, const char* p) {
    const size_t base = st.size(); const uint32_t* C = P.code.data();
    for (;;) {
      uint32_t w = C[pc], a = w >> 8;
      switch (w & 255) {
        case CHAR: case CHARI: case ANY: case ANYNL: case SET: if (!one(w, p)) goto fail; pc++; continue;
        case SPLIT: if (hopeless(pc + 1, p)) { pc = a; continue; } if (!hopeless(a, p)) st.push_back({K_ALT | a, off(p), 0}); pc++; continue;
        case SPLITJ: if (hopeless(a, p)) { pc++; continue; } if (!hopeless(pc + 1, p)) st.push_back({K_ALT | (pc + 1), off(p), 0}); pc = a; continue;
        case JMP: pc = a; continue;
        case SAVE: st.push_back({K_CAP | a, cap[a], 0}); cap[a] = off(p); pc++; continue;
        case CHECK: pc = cap[a] == off(p) ? C[pc + 1] : pc + 2; continue;
        case BOS: if (p != b) goto fail; pc++; continue;
        case BOL: if (p != b && p[-1] != '\n') goto fail; pc++; continue;
        case EOL: if (p != e && !(p + 1 == e && *p == '\n')) goto fail; pc++; continue;
        case EOLM: if (p != e && *p != '\n') goto fail; pc++; continue;
        case EOS: if (p != e) goto fail; pc++; continue;
        case WB: case NWB: { bool x = (p > b && word_at(prev(p))) != word_at(p); if (b == e || x != ((w & 255) == WB)) goto fail; pc++; continue; }
        case BREF: case BREFI: if (!same(p, (int)a, (w & 255) == BREFI)) goto fail; pc++; continue;
        case BACK: { const char* q = p; for (; a && q > b; a--) q = prev(q); if (a) goto fail; p = q; pc++; continue; }
        case LOOK: { const size_t at = st.size(); if (!run(pc + 1, p)) goto fail; size_t k = at; for (size_t j = at; j < st.size(); j++) if ((st[j].pc & K_MASK) == K_CAP) st[k++] = st[j]; st.resize(k); pc = a; continue; }
        case NLOOK: { const size_t at = st.size(); if (run(pc + 1, p)) { undo(at); goto fail; } pc = a; continue; }
        case ENDLOOK: return true;
        case RUN: {
          uint32_t mx = C[pc + 1], one_op = C[pc + 2], k = 0; const char *q = p, *least;
          while (k < a && one(one_op, q)) k++;
          if (k < a) goto fail;
          least = q;
          if (mx != INF) while (k < mx && one(one_op, q)) k++;
          else if (pc == seen_pc && q >= seen_b && q <= seen_e) q = seen_e;      // (a start further on in a word that was just read to its end)
          else { while (one(one_op, q)) {} seen_pc = pc; seen_b = p; seen_e = q; }
          pc += 3; uint32_t nx = C[pc];
          bool back = q > least;
          if (back && (nx & 255) == CHAR && nx >> 8 < 0x80) {      // what has to follow cannot be inside the run: no use in giving back
            char c = (char)(nx >> 8); const char* z = &c; back = one(one_op, z, z + 1);
          }
          if (back) st.push_back({K_RUN | pc, off(q), off(least)});
          p = q; continue;
        }
        case RUNL: {
          uint32_t k = 0; while (k < a) { if (!one(C[pc + 2], p)) goto fail; k++; }
          if (k < C[pc + 1]) st.push_back({K_LAZY | pc, off(p), k});
          pc += 3; continue;
        }
        case DONE:
          if ((full && p != e) || p == not_empty_at) goto fail;
          end = p; return true;
      }
    fail:
      for (;;) {
        if (st.size() == base) return false;
        Back& t = st.back(); uint32_t k = t.pc & K_MASK; pc = t.pc & ~K_MASK;
        if (k == K_CAP) { cap[pc] = t.pos; st.pop_back(); continue; }
        p = b + t.pos;
        if (k == K_ALT) { st.pop_back(); break; }
        if (k == K_RUN) {                          // give one character back; straight to where the next step can match
          const char* least = b + t.aux; uint32_t nx = C[pc]; p = prev(p);
          if ((nx & 255) == CHAR && nx >> 8 < 0x80) { while (p > least && (unsigned char)*p != nx >> 8) p = prev(p); if ((unsigned char)*p != nx >> 8) { st.pop_back(); continue; } }
          if (p <= least) st.pop_back(); else t.pos = off(p);
          break;
        }
        if (!one(C[pc + 2], p)) { st.pop_back(); continue; }      // K_LAZY: take one more
        if (++t.aux < C[pc + 1]) t.pos = off(p); else st.pop_back();
        pc += 3; break;
      }
    }
  }
  void undo(size_t at) { while (st.size() > at) { if ((st.back().pc & K_MASK) == K_CAP) cap[st.back().pc & ~K_MASK] = st.back().pos; st.pop_back(); } }
};

enum Mode { SEARCH, MATCH, FULL };
bool find(const ReProg& P, const str& s, size_t from, Mode mode, bool not_empty, Match* m) {
  const char *b = s.data(), *e = b + s.size(), *p = b + from, *m1 = nullptr, *m2 = nullptr;
  if (from > s.size() || (P.anchored && from > 0)) return false;
  auto seek = [&](const char*& q, int c) { if (q < p) { q = (const char*)memchr(p, c, (size_t)(e - p)); if (!q) q = e; } return q < e; };
  auto lacking = [&] { return P.must >= 0 && !seek(m1, P.must) && (P.must2 < 0 || !seek(m2, P.must2)); };
  if (lacking()) return false;
  VM vm{P, b, e}; vm.full = mode == FULL;
  const size_t base = g_stack.size(); bool ok = false;
  for (;;) {
    if (!P.any) {
      if (mode != SEARCH) { if (p >= e || !(P.first[(unsigned char)*p >> 5] >> (*p & 31) & 1)) break; }
      else if (P.only >= 0) { p = (const char*)memchr(p, P.only, (size_t)(e - p)); if (!p) break; }
      else { while (p < e && !(P.first[(unsigned char)*p >> 5] >> (*p & 31) & 1)) p++; if (p >= e) break; }
    }
    if (lacking()) break;
    for (int k = 0; k < P.slots; k++) vm.cap[k] = INF;
    vm.not_empty_at = not_empty && p == b + from ? p : nullptr;
    if (vm.run(0, p)) {
      ok = true;
      if (m) { vm.cap[0] = vm.off(p); vm.cap[1] = vm.off(vm.end); m->b = b; m->p = &P; memcpy(m->c, vm.cap, sizeof m->c); }
      break;
    }
    if (mode != SEARCH || P.anchored || p >= e) break;
    int n; uc::next(p, e, n); p += n;
  }
  g_stack.resize(base);
  if (!base && g_stack.capacity() > 512) std::vector<Back>().swap(g_stack);
  return ok;
}
// finditer: an empty match is allowed right after a non-empty one, never twice at one place
struct Iter {
  const ReProg& P; const str& s; size_t pos = 0; bool empty = false;
  bool next(Match& m) { if (!find(P, s, pos, SEARCH, empty, &m)) return false; pos = m.end(); empty = m.start() == m.end(); return true; }
};
}  // namespace

const ReProg& Re::get() const {
  if (!prog) {
    auto P = std::make_unique<ReProg>(); Compiler c{*P, pat, pat + strlen(pat), {}};
    c.run(flags);
    P->owner = this; P->nxt = g_all; g_all = prog = P.release();
  }
  return *prog;
}
void re_release() { while (ReProg* P = g_all) { g_all = P->nxt; P->owner->prog = nullptr; delete P; } }
size_t Re::mem() const { auto& P = get(); return sizeof P + P.code.capacity() * 4 + P.sets.capacity() * sizeof(CSet) + P.ranges.capacity() * 8 + P.names.capacity() * sizeof(P.names[0]); }
int Match::index(const char* name) const { for (auto& x : p->names) if (x.first == name) return x.second; throw std::logic_error(str("regex: no group ") + name); }

bool Re::search(const str& s, Match* m, size_t pos) const { return find(get(), s, pos, SEARCH, false, m); }
bool Re::match(const str& s, Match* m) const { return find(get(), s, 0, MATCH, false, m); }
bool Re::fullmatch(const str& s, Match* m) const { return find(get(), s, 0, FULL, false, m); }
void Re::each(const str& s, const std::function<bool(const Match&)>& f) const { Iter it{get(), s}; Match m; while (it.next(m)) if (!f(m)) return; }
std::vector<str> Re::findall(const str& s) const { std::vector<str> o; int g = get().groups > 1; each(s, [&](const Match& m) { o.push_back(m.group(g)); return true; }); return o; }
std::vector<str> Re::split(const str& s, int maxsplit) const {
  std::vector<str> o; size_t at = 0; Iter it{get(), s}; Match m;
  for (int k = 0; (maxsplit <= 0 || k < maxsplit) && it.next(m); k++) {
    o.push_back(s.substr(at, m.start() - at)); at = m.end();
    for (int g = 1; g < it.P.groups; g++) o.push_back(m.group(g));
  }
  o.push_back(s.substr(at));
  return o;
}
str Re::sub(const Fn& f, str s) const {
  Iter it{get(), s}; Match m; if (!it.next(m)) return s;
  str o; size_t at = 0;
  do { o.append(s, at, m.start() - at); o += f(m); at = m.end(); } while (it.next(m));
  o.append(s, at);
  return o;
}
str Re::sub(const char* repl, str s) const {
  if (!strchr(repl, '\\')) return sub([&](const Match&) { return str(repl); }, std::move(s));
  return sub([&](const Match& m) {
    str o;
    for (const char* r = repl; *r; r++) {
      if (*r != '\\' || !r[1]) { o += *r; continue; }
      char c = *++r;
      if (c >= '1' && c <= '9') o += m.view(c - '0');
      else if (c == 'g' && r[1] == '<') { const char* z = strchr(r, '>'); if (!z) throw std::logic_error("regex: bad template"); str nm(r + 2, z); o += m.view(nm[0] >= '0' && nm[0] <= '9' ? atoi(nm.c_str()) : m.index(nm.c_str())); r = z; }
      else if (c == 'n') o += '\n'; else if (c == 't') o += '\t'; else if (c == '\\') o += '\\';
      else throw std::logic_error("regex: bad template");
    }
    return o;
  }, std::move(s));
}
