// A small backtracking regex engine for the Python patterns of core.py and bin/mlp, used verbatim:
//   static constinit Re X{R"((?i)\b(bearer)\s+[a-z]{8,})", Re::I};     v = X.sub(R"(\1 [secret])", v);
// Same results as Python's `re` on str: groups, (?P<n>..), (?:..), |, greedy and lazy quantifiers, classes, \w \d \s \b,
// ^ $ \A \Z, lookahead, (fixed-width) lookbehind, \1, (?i) (?i:..), flags I M S. Not supported: (?x), conditionals.
// The text is UTF-8, `.` and classes match code points; start()/end() are BYTE offsets. The pattern string must outlive the Re.
// A pattern is compiled on first use (a few hundred bytes); re_release() frees all of them until they are needed again.
#pragma once
#include "v.h"
#include <string_view>

struct ReProg;
struct Match {
  enum { MAXG = 12 };                              // groups per pattern, with group 0
  const char* b = nullptr;
  const ReProg* p = nullptr;
  uint32_t c[2 * MAXG];
  bool has(int g) const { return c[2 * g + 1] != UINT32_MAX && c[2 * g] != UINT32_MAX; }
  size_t start(int g = 0) const { return c[2 * g]; }
  size_t end(int g = 0) const { return c[2 * g + 1]; }
  std::string_view view(int g = 0) const { return has(g) ? std::string_view(b + c[2 * g], c[2 * g + 1] - c[2 * g]) : std::string_view(); }
  str group(int g = 0) const { return str(view(g)); }     // "" when the group did not take part (see has())
  int index(const char* name) const;               // number of a named group
};

struct Re {
  enum { I = 1, M = 2, S = 4 };
  using Fn = std::function<str(const Match&)>;
  constexpr Re(const char* pattern, unsigned flags = 0) : pat(pattern), flags(flags) {}
  bool search(const str& s, Match* m = nullptr, size_t pos = 0) const;
  bool match(const str& s, Match* m = nullptr) const;
  bool fullmatch(const str& s, Match* m = nullptr) const;
  void each(const str& s, const std::function<bool(const Match&)>& f) const;    // finditer; return false to stop
  std::vector<str> findall(const str& s) const;    // group 1 when there is one, else the whole match
  std::vector<str> split(const str& s, int maxsplit = 0) const;
  str sub(const char* repl, str s) const;          // \1 and \g<name> in repl; s comes back untouched when nothing matches
  str sub(const Fn& f, str s) const;
  size_t mem() const;                              // bytes of the compiled form (compiles)

  const char* pat; unsigned flags;
  mutable ReProg* prog = nullptr;
 private:
  const ReProg& get() const;
  friend void re_release();
};
void re_release();                                 // forget every compiled pattern

// Unicode as Python's str sees it (character data comes from CoreFoundation: no tables here)
namespace uc {
uint32_t next(const char* p, const char* e, int& n);       // the code point at p and its length; a stray byte is one odd character
inline uint32_t at(const str& s, size_t i, int& n) { return next(s.data() + i, s.data() + s.size(), n); }
void put(str& o, uint32_t cp);
bool word(uint32_t c);                             // \w
bool digit(uint32_t c);                            // \d
bool space(uint32_t c);                            // \s, str.isspace()
int decimal(uint32_t c);                           // the value of a decimal digit of any script, or -1
uint32_t lower1(uint32_t c);                       // one character's lower case
uint32_t fold1(uint32_t c);                        // ...and one representative of what re.I takes for the same letter
bool ascii(const str& s);
str lower(const str& s);                           // str.lower()
str casefold(const str& s);                        // str.casefold()
str strip(const str& s);                           // str.strip(), with the spaces of all scripts
std::vector<str> split_ws(const str& s);           // str.split()
}  // namespace uc
