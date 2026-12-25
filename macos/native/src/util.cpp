// The module-level helpers of core.py: public-text scrubbing (see Core::scrub), cleaning of posted records, small conversions.
#include "core.h"
#include "re.h"
#include <arpa/inet.h>
#include <cerrno>
#include <csignal>
#include <fcntl.h>
#include <poll.h>
#include <pwd.h>
#include <spawn.h>
#include <sys/time.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

// ---- public-snapshot scrubbing: the patterns of core.py, unchanged
#define STOP_ R"~((?:\\ |[^\s'\"),;]))~"        // one character of a path; "\ " is an escaped space
#define ROOTS_ R"~((?:(?:/Users|/home|/private|/var/folders|/Volumes|/content/drive|/kaggle|/tmp|/opt))~" \
               R"~(|(?<![\w.\-])(?:/root|/content|/mnt|/workspace|/var|/etc|/Library|/usr|/Applications|/System|/data|/srv|/nix|/proc))~" \
               R"~(|~)/)~"
// the last component of an unquoted path can hold a space too ("…/final cut.mov"): one or two more words are part of the path
// when they end in a file extension (see path_sub)
#define TAIL_ R"~((?P<tail>(?: [^\s/'\"),;]+)? [^\s/'\"),;.]+\.[A-Za-z][A-Za-z0-9]{0,4}(?![\w/]))?)~"
// the first group of ROOTS_ matches anywhere in a string, the wider second group only where a path starts, so that
// "https://site.org/content/x" is not mistaken for a local path; a path with spaces goes on while the next chunk still has a slash
static constinit Re PATH_RE{R"~((?P<path>)~" ROOTS_ STOP_ R"~(*(?: )~" STOP_ R"~(*/)~" STOP_ R"~(*)*))~" TAIL_};
// Windows: C:\Users\name\… (also with forward slashes, or doubled backslashes as in JSON text); any drive, any folder; not "x://"
#define WSTOP_ R"~([^\s'\"),;])~"
#define WDRIVE_ R"~((?<![A-Za-z0-9/])[A-Za-z]:(?:\\{1,2}|/(?!/))(?=[^\s\\/'\"),;]))~"
static constinit Re WPATH_RE{R"~((?P<path>)~" WDRIVE_ WSTOP_ R"~(*(?: [^\s'\"),;\\/]*[\\/])~" WSTOP_ R"~(*)*))~" TAIL_, Re::I};
// an app bundle's name usually has spaces: up to its ".app" it is one component
static constinit Re APP_RE{R"~((?<![\w.\-])((?:/System)?/Applications/)[^/\n'\"),;]{1,80}?\.app(?=[/\s'\"),;]|$))~"};
// a quoted path is one unit up to the closing quote
static constinit Re QPATH_RE{R"~((["'])(?:)~" ROOTS_ "|" WDRIVE_ R"~()(?:(?!\1)[^\n])*\1)~"};
// (it can only start where an address starts: otherwise every position of a long word is tried to the end of the word)
static constinit Re EMAIL_RE{R"~((?<![\w.+-])[\w.+-]+@[\w-]+\.[\w.-]+)~"};
// a webhook address is a credential: whoever has it can post
static constinit Re WEBHOOK_RE{R"~((?i)https://(?:hooks\.slack\.com/(?:services|workflows|triggers))~"
                               R"~(|(?:[\w-]+\.)?discord(?:app)?\.com/api/webhooks)/[^\s'\"<>)]+)~"};
static constinit Re URL_RE{R"~((https?://[^\s'\"<>)]+))~"};
static constinit Re URL_ANY_RE{R"~((?i)\bhttps?://[^\s'\"<>)]+)~"};
static constinit Re URL_USERINFO_RE{R"~((?i)^(https?://)[^/?#@\s]+@)~"};
// an opaque token: 32 or more letters, digits, "-" and "_" in one piece (see opaque)
static constinit Re OPAQUE_RE{R"~((?<![A-Za-z0-9_\-])[A-Za-z0-9_\-]{32,}(?![A-Za-z0-9_\-]))~"};
static constinit Re WORDY_RE{R"~([a-z]{6})~"};
static constinit Re IP4_RE{R"~((?<!\d)(?<!\d\.)(?:\d{1,3}\.){3}\d{1,3}(?!\d|\.\d))~"};     // exactly four octets
static constinit Re IP6_RE{R"~((?<![0-9A-Za-z:.])(?:[0-9A-Fa-f]{1,4})?(?::[0-9A-Fa-f]{0,4}){2,7}(?![0-9A-Za-z:]))~"};
static constinit Re BEARER_RE{R"~((?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,})~"};
static constinit Re JWT_RE{R"~(\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}(?:\.[A-Za-z0-9_-]*)?)~"};
static constinit Re PREFIX_RE{R"~(\b(?:sk|pk|ghp|gho|ghs|ghu|ghr|github_pat|hf|xox[abprs]|AKIA|AIza)[-_A-Za-z0-9]{12,})~"};
static constinit Re KEYVAL_RE{R"~((?i)(token|secret|password|passwd|api[_-]?key)[\"']?\s*[=:]\s*(?!\[secret\])(?:\"[^\"]*\"|'[^']*'|\S+))~"};
// the same without a sign in between, when the value is quoted: password "x" (not token: 'the token "[CLS]"' is ordinary text here)
static constinit Re KEYQUOTE_RE{R"~((?i)\b(secret|password|passwd)\s+(?:\"[^\"\n]*\"|'[^'\n]*'))~"};
static constinit Re HEX_RE{R"~((?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z]))~"};

// SECRET_KEYS (conf.h) as an alternation
#define SECRET_ALT_ R"~(proxy\-authorization|authorization|refresh_token|client_secret|access_token|x\-auth\-token|private_key|credentials|passphrase|set\-cookie|auth_token|secret_key|access_key|x\-api\-key|password|id_token|api\-key|api_key|session|passwd|apikey|secret|bearer|cookie|token|auth|key)~"
// such a key with its value inside JSON text: "cookie": "…" (a string, also one cut off before its end) or "key": 123
static constinit Re SECRET_JSON_RE{R"~((?i)(\\?"\s*(?:)~" SECRET_ALT_ R"~()\s*\\?"\s*:\s*)(?!\\?"\[secret\])(?:\\?"(?:[^"\\]|\\.)*(?:"|$)|[^\s,}\]"]+))~"};
// ...inside Python's repr of a dict (single quotes)
static constinit Re SECRET_REPR_RE{R"~((?i)('\s*(?:)~" SECRET_ALT_ R"~()\s*'\s*:\s*)(?!'\[secret\])(?:'(?:[^'\\]|\\.)*(?:'|$)|"(?:[^"\\]|\\.)*(?:"|$)|[^\s,}\]'"]+))~"};
// ...and, in either spelling, when the value is itself an object or a list: all of it goes (_redact_nested)
static constinit Re SECRET_NEST_RE{R"~((?i)(\\?["']\s*(?:)~" SECRET_ALT_ R"~()\s*\\?["']\s*:\s*)(?=[\[{]))~"};
// request headers quoted in a line of text; a Cookie / Set-Cookie header goes to the end of its line (it holds several pairs)
static constinit Re AUTH_HEADER_RE{R"~((?i)\b((?:proxy-)?authorization)[\"']?\s*[:=]\s*[\"']?(?:(?:basic|bearer|digest|token|negotiate|apikey)\s+)?)~"
                                   R"~((?!\[secret\])[^\s\"',;}\]]+)~"};
static constinit Re COOKIE_HEADER_RE{R"~((?i)\b((?:set-)?cookie)\s*:\s*(?!\s*\[secret\])[^\r\n\"'}]+)~"};
// job_explanation: a command line is not an explanation
static constinit Re CMD_ANY_RE{R"~((?:&&|\|\||\$\(|\s--[\w-]+(?:[= ]|$)))~"};
static constinit Re CMD_START_RE{R"~(^(?:python[\d.]*|bash|sh|node|zsh|npm|npx|uv|cargo)\s+(?:-\w|\S+\.(?:py|sh|js)\b|run\s))~", Re::I};

static const char* const URL_SECRET_PARAMS[] = {"sig", "signature", "token", "access_token", "key", "apikey", "api_key", "auth", "policy",
    "key-pair-id", "se", "sp", "sv", "sr", "skoid", "sktid", "code", "password", "secret"};
static const str SECRET = "[secret]";

static bool secret_key(const str& k) {
  bool plain = true; for (unsigned char c : k) if (c >= 0x80 || c <= ' ' || (c >= 'A' && c <= 'Z')) { plain = false; break; }
  return plain ? in_set(SECRET_KEYS, k) : in_set(SECRET_KEYS, uc::lower(uc::strip(k)));
}

// urllib.parse.unquote(s): %XX as UTF-8, bytes that are not become U+FFFD
static str unquote(const str& s) {
  if (s.find('%') == str::npos) return s;
  auto hex = [](char c) { return c >= '0' && c <= '9' ? c - '0' : (c | 32) >= 'a' && (c | 32) <= 'f' ? (c | 32) - 'a' + 10 : -1; };
  str o, run;                                      // run: the decoded bytes of one stretch of ASCII
  auto flush = [&] {
    for (size_t i = 0; i < run.size();) { int n; uint32_t c = uc::at(run, i, n); if (n == 1 && c >= 0x80) o += "\xEF\xBF\xBD"; else o.append(run, i, n); i += n; }
    run.clear();
  };
  for (size_t i = 0; i < s.size(); i++) {
    if ((unsigned char)s[i] >= 0x80) { flush(); o += s[i]; }
    else if (s[i] == '%' && i + 2 < s.size() && hex(s[i + 1]) >= 0 && hex(s[i + 2]) >= 0) { run += (char)(hex(s[i + 1]) << 4 | hex(s[i + 2])); i += 2; }
    else run += s[i];
  }
  flush();
  return o;
}

// Conservative on purpose: only a piece that mixes upper case, lower case and digits, and that does not read like a name (six
// lower-case letters in a row). A random token of 32 characters has such a run about one time in ten, so some get through.
static bool opaque(const str& s) {
  bool up = false, low = false, dig = false;
  for (char c : s) { up |= c >= 'A' && c <= 'Z'; low |= c >= 'a' && c <= 'z'; dig |= c >= '0' && c <= '9'; }
  return up && low && dig && !WORDY_RE.search(s);
}
static bool param_secret(const str& name_, const str& value_) {
  str name = uc::lower(uc::strip(unquote(name_))), value = unquote(value_);
  if (in_set(URL_SECRET_PARAMS, name) || starts(name, "x-amz-") || starts(name, "x-goog-")) return true;
  return !value.empty() && OPAQUE_RE.fullmatch(value) && opaque(value);
}
// The query (or fragment) of a link with every credential-bearing parameter's value replaced; everything else exactly as it was.
// A fragment that is no list of parameters (an anchor) is left alone.
static str url_params(const str& part, bool fragment) {
  if (fragment && part.find('=') == str::npos) return part;
  str o; bool head = true;
  for (auto& piece : split(part, '&')) {
    if (!head) o += '&';
    head = false;
    size_t q = piece.find('=');
    if (q != str::npos) { str name = piece.substr(0, q), value = piece.substr(q + 1); o += !value.empty() && param_secret(name, value) ? name + "=[secret]" : piece; }
    else o += !piece.empty() && param_secret("", piece) ? SECRET : piece;
  }
  return o;
}
// One web address in public text: its host and path are kept; credentials in it are not (a user and password before the host,
// and the parameters that carry one)
static str url_sub(const Match& m) {
  str u = m.group(0);
  size_t z = u.find_last_not_of(".,;:!?") + 1;     // the end of a sentence is not part of the address
  str end = u.substr(z), frag; u.resize(z);
  u = URL_USERINFO_RE.sub(R"(\1[secret]@)", std::move(u));
  size_t h = u.find('#');
  if (h != str::npos) { frag = "#" + url_params(u.substr(h + 1), true); u.resize(h); }
  size_t q = u.find('?');
  if (q != str::npos) { str query = url_params(u.substr(q + 1), false); u.resize(q + 1); u += query; }
  return u + frag + end;
}
static str ip4_sub(const Match& m) {
  str s = m.group(0); uint32_t ip = 0;
  for (auto& o : split(s, '.')) {                  // ipaddress.IPv4Address: ASCII digits, no leading zeros
    if (!uc::ascii(o) || (o.size() > 1 && o[0] == '0') || atoi(o.c_str()) > 255) return s;
    ip = ip << 8 | (uint32_t)atoi(o.c_str());
  }
  auto in = [&](uint32_t net, int bits) { return ip >> (32 - bits) == net >> (32 - bits); };
  return in(0x0A000000, 8) || in(0xAC100000, 12) || in(0xC0A80000, 16) || in(0x7F000000, 8) || in(0xA9FE0000, 16) || in(0x64400000, 10) ? "[ip]" : s;
}
static str ip6_sub(const Match& m) {
  str s = m.group(0); unsigned char a[16];
  if (inet_pton(AF_INET6, s.c_str(), a) != 1) return s;
  bool one = a[15] == 1; for (int i = 0; i < 15; i++) one = one && !a[i];
  return (a[0] & 0xFE) == 0xFC || (a[0] == 0xFE && (a[1] & 0xC0) == 0x80) || one ? "[ip]" : s;
}
// [path] for a path; the words after it go too when they complete a file name with a space in it, which is only possible while
// the path's last component has no extension of its own
static str path_sub(const Match& m) {
  static constexpr int PATH = 1, TAIL = 2;         // (the only groups of both patterns)
  auto path = m.view(PATH); auto last = path.substr(path.find_last_of("\\/") + 1);
  return !m.view(TAIL).empty() && last.find('.') != last.npos ? "[path]" + m.group(TAIL) : "[path]";
}

// ------------------------------------------------------------------ credentials inside JSON text
namespace {
// json.dumps(redact(json.loads(s))) in one pass over the text: numbers keep their digits, as Python's integers do
struct JsonRedact {
  const char *p, *e;
  struct Val { str out; bool changed = false; };
  [[noreturn]] static void bad() { throw JsonError{"invalid"}; }
  void ws() { while (p < e && (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r')) p++; }
  static void u4(str& o, uint32_t c) { static const char H[] = "0123456789abcdef"; o += "\\u"; for (int k = 12; k >= 0; k -= 4) o += H[c >> k & 15]; }
  static void put(str& o, uint32_t c) {
    switch (c) {
      case '"': o += "\\\""; return; case '\\': o += "\\\\"; return; case '\n': o += "\\n"; return; case '\r': o += "\\r"; return;
      case '\t': o += "\\t"; return; case '\b': o += "\\b"; return; case '\f': o += "\\f"; return;
    }
    if (c >= ' ' && c <= '~') o += (char)c;
    else if (c < 0x10000) u4(o, c);
    else { u4(o, 0xD800 + ((c - 0x10000) >> 10)); u4(o, 0xDC00 + (c & 1023)); }
  }
  str string(str* plain) {                         // at the opening quote; plain: the decoded text
    str o = "\""; p++;
    for (;;) {
      if (p >= e || (unsigned char)*p < 0x20) bad();
      uint32_t c; int n;
      if (*p == '"') { p++; return o + '"'; }
      if (*p != '\\') { c = uc::next(p, e, n); p += n; }
      else {
        if (++p >= e) bad();
        switch (char x = *p++) {
          case '"': case '\\': case '/': c = (unsigned char)x; break;
          case 'b': c = '\b'; break; case 'f': c = '\f'; break; case 'n': c = '\n'; break; case 'r': c = '\r'; break; case 't': c = '\t'; break;
          case 'u': {
            if (e - p < 4) bad();
            c = 0; for (int k = 0; k < 4; k++, p++) { int d = *p >= '0' && *p <= '9' ? *p - '0' : (*p | 32) >= 'a' && (*p | 32) <= 'f' ? (*p | 32) - 'a' + 10 : -1; if (d < 0) bad(); c = c << 4 | (uint32_t)d; }
            break;
          }
          default: bad();
        }
      }
      put(o, c); if (plain) uc::put(*plain, c);
    }
  }
  bool lit(const char* w) { size_t n = strlen(w); if ((size_t)(e - p) < n || memcmp(p, w, n)) return false; p += n; return true; }
  Val val(int depth) {
    if (depth > 400) bad();                        // (Python gives up at its recursion limit)
    ws(); if (p >= e) bad();
    if (*p == '"') return {string(nullptr)};
    if (*p == '[') {
      Val r{"["}; p++; ws(); if (p < e && *p == ']') { p++; return {"[]"}; }
      for (;;) {
        Val v = val(depth + 1); r.out += v.out; r.changed |= v.changed; ws(); if (p >= e) bad();
        if (*p == ',') { p++; r.out += ", "; continue; }
        if (*p++ == ']') { r.out += ']'; return r; }
        bad();
      }
    }
    if (*p == '{') {
      std::vector<std::pair<str, Val>> kv; std::unordered_map<str, size_t> at;      // (a repeated key: the last value counts)
      p++; ws(); if (p < e && *p == '}') { p++; return {"{}"}; }
      for (;;) {
        ws(); if (p >= e || *p != '"') bad();
        str plain, k = string(&plain); ws(); if (p >= e || *p++ != ':') bad();
        Val v = val(depth + 1);
        if (secret_key(plain)) { v.changed = v.out != "\"[secret]\""; v.out = "\"[secret]\""; }
        auto it = at.find(k);
        if (it == at.end()) { at[k] = kv.size(); kv.push_back({k, std::move(v)}); } else kv[it->second].second = std::move(v);
        ws(); if (p >= e) bad();
        if (*p == ',') { p++; continue; }
        if (*p++ == '}') break;
        bad();
      }
      Val r{"{"}; for (auto& x : kv) { if (r.out.size() > 1) r.out += ", "; r.out += x.first; r.out += ": "; r.out += x.second.out; r.changed |= x.second.changed; }
      r.out += '}'; return r;
    }
    for (auto w : {"true", "false", "null", "NaN", "Infinity", "-Infinity"}) if (lit(w)) return {w};
    const char* q = p; bool fl = false; auto dig = [&] { const char* a = p; while (p < e && *p >= '0' && *p <= '9') p++; return p > a; };
    if (*p == '-') p++;
    if (p < e && *p == '0') p++; else if (!dig()) bad();
    if (p + 1 < e && *p == '.' && p[1] >= '0' && p[1] <= '9') { fl = true; p++; dig(); }
    if (p < e && (*p | 32) == 'e') { const char* back = p++; if (p < e && (*p == '+' || *p == '-')) p++; if (dig()) fl = true; else p = back; }
    str t(q, p); if (!fl) return {t == "-0" ? "0" : t};
    double d = strtod(t.c_str(), nullptr); return {std::isinf(d) ? (d > 0 ? "Infinity" : "-Infinity") : repr_double(d)};
  }
};
}  // namespace

static str redact_json(str v) {
  if (v.find('"') == str::npos) return v;
  size_t a = 0, b = v.size(); int n;
  while (a < b && uc::space(uc::at(v, a, n))) a += n;
  if (a < b && (v[a] == '{' || v[a] == '[')) {
    str s = uc::strip(v);
    if (s.back() == '}' || s.back() == ']') {
      try {
        JsonRedact j{s.data(), s.data() + s.size()}; auto r = j.val(1); j.ws();
        if (j.p == j.e && r.changed) v = std::move(r.out);
      } catch (JsonError&) {}
    }
  }
  return SECRET_JSON_RE.sub(R"(\1"[secret]")", std::move(v));
}
// Where the object or list that opens at s[i] ends (the index after its closing bracket), quoted strings skipped. Text that is
// cut off before that ends where the text does.
static size_t close_of(const str& s, size_t i) {
  int depth = 0; char quote = 0;
  for (; i < s.size(); i++) {
    char ch = s[i];
    if (quote) { if (ch == '\\') i++; else if (ch == quote) quote = 0; }
    else if (ch == '"' || ch == '\'') quote = ch;
    else if (ch == '[' || ch == '{') depth++;
    else if ((ch == ']' || ch == '}') && --depth <= 0) return i + 1;
  }
  return s.size();
}
static str redact_nested(str v) {
  str o; size_t pos = 0; bool any = false;
  SECRET_NEST_RE.each(v, [&](const Match& m) {
    if (m.start() < pos) return true;
    o.append(v, pos, m.end() - pos);
    o += m.view(1).find('\'') != std::string_view::npos ? "'[secret]'" : "\"[secret]\"";
    pos = close_of(v, m.end()); any = true;
    return true;
  });
  if (!any) return v;
  o.append(v, pos);
  return o;
}
static str redact_repr(str v) {
  if (v.find(':') == str::npos || v.find_first_of("'\"") == str::npos) return v;
  v = redact_nested(std::move(v));
  return v.find('\'') != str::npos ? SECRET_REPR_RE.sub(R"(\1'[secret]')", std::move(v)) : v;
}

static size_t longest_token(const str& v) {        // the longest run of [A-Za-z0-9_-]
  size_t best = 0, n = 0;
  for (unsigned char c : v) { if ((c | 32) - 'a' < 26u || c - '0' < 10u || c == '_' || c == '-') { if (++n > best) best = n; } else n = 0; }
  return best;
}
static str scrub_str(str v) {
  v = WEBHOOK_RE.sub("[secret]", std::move(v));
  v = URL_ANY_RE.sub(url_sub, std::move(v));       // (before the rules below, which would take the rest of a link for a value)
  v = redact_json(std::move(v));
  v = redact_repr(std::move(v));
  v = AUTH_HEADER_RE.sub(R"(\1: [secret])", std::move(v));
  v = COOKIE_HEADER_RE.sub(R"(\1: [secret])", std::move(v));
  v = QPATH_RE.sub(R"(\1[path]\1)", std::move(v));
  v = WPATH_RE.sub(path_sub, std::move(v));        // (before the next rule, which would take the path after the "C:" for a Mac one)
  v = APP_RE.sub(R"(\1_.app)", std::move(v));
  v = PATH_RE.sub(path_sub, std::move(v));
  v = EMAIL_RE.sub("[email]", std::move(v));
  v = IP4_RE.sub(ip4_sub, std::move(v));
  v = IP6_RE.sub(ip6_sub, std::move(v));
  v = BEARER_RE.sub(R"(\1 [secret])", std::move(v));
  v = JWT_RE.sub("[secret]", std::move(v));
  size_t run = longest_token(v);                   // (cheap to know, and most text has no word this long)
  if (run >= 14) v = PREFIX_RE.sub("[secret]", std::move(v));
  v = KEYVAL_RE.sub(R"(\1=[secret])", std::move(v));
  v = KEYQUOTE_RE.sub(R"(\1 [secret])", std::move(v));
  if (run < 32) return v;
  v = HEX_RE.sub("[secret]", std::move(v));        // 32+ hex characters, also when they are all digits
  if (longest_token(v) < 32) return v;
  // opaque tokens, outside web addresses (a notebook link carries a long id that is no secret)
  auto hide = [](const Match& m) { str s = m.group(0); return opaque(s) ? SECRET : s; };
  str o; size_t at = 0;
  URL_RE.each(v, [&](const Match& m) { o += OPAQUE_RE.sub(hide, v.substr(at, m.start() - at)); o += m.view(); at = m.end(); return true; });
  o += OPAQUE_RE.sub(hide, v.substr(at));
  return o;
}

// ------------------------------------------------------------------ small conversions
// float(s): spaces around it, digits of any script and "_" between digits are fine; hex is not
static bool parse_float(const str& in, double& out) {
  str s;
  for (size_t i = 0; i < in.size();) { int n; uint32_t c = uc::at(in, i, n); i += n; if (uc::space(c)) s += ' '; else { int d = uc::decimal(c); if (d >= 0) s += (char)('0' + d); else if (c < 0x80) s += (char)c; else return false; } }
  size_t a = s.find_first_not_of(' '); if (a == str::npos) return false;
  s = s.substr(a, s.find_last_not_of(' ') + 1 - a);
  auto dig = [](char c) { return c >= '0' && c <= '9'; };
  str t; for (size_t i = 0; i < s.size(); i++) { if (s[i] != '_') t += s[i]; else if (!i || !dig(s[i - 1]) || i + 1 >= s.size() || !dig(s[i + 1])) return false; }
  size_t i = t[0] == '+' || t[0] == '-', nd = 0;
  str w = lower(t.substr(i));
  if (w == "inf" || w == "infinity") { out = INFINITY; return true; }
  if (w == "nan") { out = NAN; return true; }
  while (i < t.size() && dig(t[i])) { i++; nd++; }
  if (i < t.size() && t[i] == '.') { i++; while (i < t.size() && dig(t[i])) { i++; nd++; } }
  if (!nd) return false;
  if (i < t.size() && (t[i] | 32) == 'e') { i++; if (i < t.size() && (t[i] == '+' || t[i] == '-')) i++; size_t b = i; while (i < t.size() && dig(t[i])) i++; if (i == b) return false; }
  if (i != t.size()) return false;
  out = strtod(t.c_str(), nullptr);
  return true;
}

// subprocess.run(argv, capture_output=True, timeout=s).stdout of a tool that answers at once. failed: it could not be asked, or did not answer in time
static str ask(std::initializer_list<const char*> argv, double timeout_s, bool& failed) {
  failed = true;
  int fd[2]; if (pipe(fd)) return "";
  std::vector<char*> av; for (auto a : argv) av.push_back(const_cast<char*>(a));
  av.push_back(nullptr);
  posix_spawn_file_actions_t fa; posix_spawnattr_t at; 
  if (posix_spawn_file_actions_init(&fa)) fa = nullptr;
  if (posix_spawnattr_init(&at)) at = nullptr;
  int rc = !fa || !at ? ENOMEM : posix_spawnattr_setflags(&at, POSIX_SPAWN_CLOEXEC_DEFAULT);
  if (!rc) rc = posix_spawn_file_actions_addopen(&fa, 0, "/dev/null", O_RDONLY, 0);
  if (!rc) rc = posix_spawn_file_actions_adddup2(&fa, fd[1], 1);
  if (!rc) rc = posix_spawn_file_actions_addopen(&fa, 2, "/dev/null", O_WRONLY, 0);
  char* env[] = {nullptr}; pid_t pid;
  if (!rc) rc = posix_spawn(&pid, av[0], &fa, &at, av.data(), env);
  if (fa) posix_spawn_file_actions_destroy(&fa);
  if (at) posix_spawnattr_destroy(&at);
  close(fd[1]);
  str out; bool done = false;
  for (double end = u::mono() + timeout_s; rc == 0 && !done;) {
    pollfd pf{fd[0], POLLIN, 0}; double left = end - u::mono();
    if (left <= 0) break;
    int k = poll(&pf, 1, (int)(left * 1000) + 1); if (k < 0 && errno != EINTR) break;
    if (k > 0) { char b[512]; ssize_t n = read(fd[0], b, sizeof b); if (n > 0) out.append(b, (size_t)n); else if (!n) done = true; else if (errno != EINTR) break; }
  }
  close(fd[0]);
  if (rc) return "";
  if (!done) kill(pid, SIGKILL);
  int st = 0; while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {}
  failed = !done || WIFSIGNALED(st);                 // (half an answer is none)
  return failed ? "" : out;
}
static V g_names;                                  // {lowercased name: replacement}

namespace u {
double clock_offset = 0, wall_offset = 0;
V now() { timeval t; gettimeofday(&t, nullptr); return V((double)t.tv_sec + t.tv_usec / 1e6 + clock_offset + wall_offset); }
double mono() { return (double)clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1e9 + clock_offset; }
void log(const char* level, const str& msg) {
  timeval t; gettimeofday(&t, nullptr); tm l; localtime_r(&t.tv_sec, &l); char b[40]; strftime(b, sizeof b, "%Y-%m-%d %H:%M:%S", &l);
  str o = fmt("%s,%03d %s mlp: ", b, (int)(t.tv_usec / 1000), level) + msg + "\n";
  for (size_t i = 0; i < o.size();) { ssize_t n = write(2, o.data() + i, o.size() - i); if (n > 0) i += (size_t)n; else if (errno != EINTR) break; }
}

V _url_param_secret(const V& name, const V& value) { return V(param_secret(name.s(), value.s())); }
V _url_params(const V& part, const V& fragment) { return V(url_params(part.s(), (bool)fragment)); }

// What identifies this Mac and its user in free text: user name -> [user]; host name, local host name and Computer Name -> [host].
// Looked up again with refresh (for every public snapshot: the Mac can be renamed while the coordinator runs).
V machine_names(const V& refresh) {
  if (refresh || !g_names) {
    V names = V::obj();
    passwd* pw = getpwuid(getuid());
    const char* h = getenv("HOME"); str home = h ? h : pw ? pw->pw_dir : "";
    while (!home.empty() && home.back() == '/') home.pop_back();
    str user; for (auto k : {"LOGNAME", "USER", "LNAME", "USERNAME"}) if (const char* v = getenv(k); v && *v) { user = v; break; }
    if (user.empty() && pw) user = pw->pw_name;
    // the account name also when it is short: it is only ever replaced as a whole word (scrub_literals). A single letter is
    // left alone: it would replace every "a" in a sentence.
    for (auto& n : {home.substr(home.rfind('/') + 1), user}) if (ulen(n) >= 2) names.set(uc::lower(n), "[user]");
    char b[256] = ""; bool none = gethostname(b, sizeof b - 1), no1, no2; str host = b;
    str one = uc::strip(ask({"/usr/sbin/scutil", "--get", "ComputerName"}, 3, no1)), two = uc::strip(ask({"/usr/sbin/scutil", "--get", "LocalHostName"}, 3, no2));
    for (auto& n : {host, host.substr(0, host.find('.')), one, two}) if (ulen(n) > 2 && !names.has(uc::lower(n))) names.set(uc::lower(n), "[host]");
    bool failed = none || no1 || no2;
    if (failed || one.empty() || two.empty()) {    // one is missing: the ones known from before stay. Without any nothing may be published.
      if (failed && refresh && !g_names) throw std::runtime_error("this Mac's name could not be looked up: nothing is published");
      for (auto& p : g_names.kv()) if (!names.has(p.first.s())) names.set(p.first.s(), p.second);
      if (failed && !refresh) return names;        // (looked up again next time)
    }
    g_names = names;
  }
  return g_names.copy();
}

// Does a lease row say what its job needs (cores, RAM, a GPU or VRAM)? The slot of 0 cores and 0 GB that a relaunch without a
// resource record is given (Core::_relaunch_admit) does not.
V lease_sized(const V& l) { return V(l["cpu_cores"].d() > 0 || l["ram_gb"].d() > 0 || l["gpu"] || l["vram_gb"].d() > 0); }
V new_id(const V& prefix) {
  unsigned char r[6]; arc4random_buf(r, sizeof r);
  return V(pstr(prefix) + fmt("_%02x%02x%02x%02x%02x%02x", r[0], r[1], r[2], r[3], r[4], r[5]));
}
V src(const V& v, const V& def) { return v.is_str() && in_set(SOURCES, v.s()) ? v : def; }
// A text field is always stored and published as a string: an object or list sent by mistake becomes its JSON text (credential-like
// keys go first: afterwards nothing can tell that "abc123" was the value of a "cookie"). Cut to `limit` characters.
V text(const V& v, const V& limit) {
  if (v.is_null()) return V("");
  V s = v.is_str() ? v : V(v.is_arr() || v.is_obj() ? dumps_db(redact(v)) : pstr(v));
  return s.size() <= (size_t)limit.i() ? s : V(usub(s.s(), 0, (size_t)limit.i()));
}
V scrub_text(const V& v) { if (!v.is_str()) throw BadInput{"expected string or bytes-like object"}; return V(scrub_str(v.s())); }

// A human's explanation, kept separate from the title and launch command.
int ram_reserve_gb(double ram_bytes) { return std::max(2, std::min(8, (int)std::nearbyint(ram_bytes / 1073741824.0 / 8))); }   // (half to even, like round())

V job_explanation(const V& value, const V& label) {
  if (value.is_null()) return V();
  if (!value.is_str()) throw ApiError{400, "explanation must be plain text"};
  str why = join(uc::split_ws(replace_all(usub(value.s(), 0, 4096), str(1, '\0'), " ")), " ");
  // API clients may bypass the CLI. Keep command lines and credential material out of the human-readable purpose even in local
  // history and search.
  if (CMD_ANY_RE.search(why) || CMD_START_RE.match(why)) return V();
  why = usub(scrub_str(why), 0, 600);
  if (why.empty() || uc::casefold(why) == uc::casefold(join(uc::split_ws(label.s()), " "))) return V();
  return V(why);
}

V redact(const V& v) {
  if (v.is_obj()) { V o = V::obj(); o.o_->v.reserve(v.size()); for (auto& p : v.kv()) o.o_->v.emplace_back(p.first, secret_key(p.first) ? V(SECRET) : redact(p.second)); return o; }
  if (v.is_arr()) { V o = V::arr(); o.a_->v.reserve(v.size()); for (auto& x : v) o.a_->v.push_back(redact(x)); return o; }
  return v;
}
V redact_json_text(const V& v) { return V(redact_json(v.s())); }
V _redact_nested(const V& v) { return V(redact_nested(v.s())); }
V redact_repr_text(const V& v) { return V(redact_repr(v.s())); }

// A displayed value (table cell, stat value, health 'now'): numbers, booleans and null stay, everything else becomes text.
V scalar(const V& v, const V& limit) { return v.is_null() || v.is_bool() || v.is_num() ? v : text(v, limit); }
V as_list(const V& v, const V& what) {
  if (v.is_null()) return V::arr();
  if (!v.is_arr()) throw ApiError{400, pstr(what) + " must be a list"};
  return v;
}
static V flag(const V& v) { return V((bool)v); }
static V one_of(const V& v, std::initializer_list<const char*> l, const char* def) { for (auto x : l) if (v.is_str() && v.s() == x) return v; return V(def); }
V clean_idea(const V& b) {
  return V::obj({{"idea", text(b["idea"])}, {"why", text(b["why"])}, {"success", text(b["success"])}, {"source", src(b["source"])}, {"private", flag(b["private"])}});
}
V clean_plan_item(const V& s) {
  return V::obj({{"step", text(s["step"], 1000)}, {"state", one_of(s["state"], {"done", "running", "next", "skipped"}, "next")}, {"note", text(s["note"], 2000)},
                 {"source", src(s["source"])}, {"private", flag(s["private"])}});
}
V clean_health_item(const V& r, const V& checked_at) {
  return V::obj({{"metric", text(r["metric"], 300)}, {"now", scalar(r["now"])}, {"expected", scalar(r["expected"])},
                 {"verdict", one_of(r["verdict"], {"normal", "watch", "unusual", "not_comparable"}, "watch")}, {"why", text(r["why"], 2000)},
                 {"checked_at", fnum(r["checked_at"], checked_at)}, {"source", src(r["source"])}, {"private", flag(r["private"])}});
}
// Baseline data: text fields as strings, value/year as scalars, comparable as a boolean.
V clean_baseline(const V& d) {
  V o = V::obj();
  for (auto& p : d.kv()) o.set(p.first, in_set(BASELINE_TEXT, p.first) ? text(p.second, 2000) : p.first.s() == "comparable" ? (p.second.is_null() ? V() : flag(p.second)) : scalar(p.second));
  return o;
}
// A panel spec with every label and text as a string and every cell a scalar, so that one bad record cannot break the page that
// renders it. Unknown fields are kept (scrubbed when published).
V clean_spec(const V& kind_, const V& spec) {
  if (!spec.is_obj()) return V::obj();
  V out = spec.copy(); const str& kind = kind_.s();
  for (auto k : {"x_label", "y_label", "label", "sub", "metric", "text", "title", "unit"}) if (out.has(k)) out.set(k, text(out[k], str(k) == "text" ? 20000 : 300));
  if (out.has("value")) out.set("value", scalar(out["value"]));
  if (out.has("columns")) { V c = V::arr(); for (auto& x : out["columns"]) c.push(text(x, 300)); out.set("columns", c); }
  if (out.has("rows") && kind == "table") {
    V rows = V::arr();
    for (auto& r : out["rows"]) { V o = V::arr(); for (auto& c : r) o.push(scalar(c)); rows.push(o); }
    out.set("rows", rows);
  }
  auto items = [&](const char* key, std::initializer_list<const char*> texts, bool value = true) {
    V rows = V::arr();
    for (auto& x : out[key]) {
      if (!x.is_obj()) continue;                   // the dashboard skips these too
      V r = x.copy();
      for (auto f : texts) if (r.has(f)) r.set(f, text(r[f], 2000));
      if (value && r.has("value")) r.set("value", scalar(r["value"]));
      rows.push(r);
    }
    out.set(key, rows);
  };
  if (kind == "bar" || out.has("bars")) items("bars", {"label"});
  if (kind == "comparison") items("rows", {"label", "note", "source_url"});
  if (kind == "line" || out.has("series")) {
    items("series", {"name", "run", "metric"}, false);
    for (auto& x : out["series"]) if (x.has("points") && !x["points"].is_arr()) { V r = x; r.set("points", V::arr()); }
  }
  return out;
}
// The part of a panel spec that is published: the documented fields of its kind (API.md), and of each series, bar or row the
// documented fields too. Anything else that was posted with it stays on the Mac, and so does a series, bar or row marked private.
// An unknown kind has no documented fields: nothing of its spec is published.
V public_spec(const V& kind_, const V& spec_) {
  struct Kind { const char* kind; std::vector<const char*> top; const char* key; std::vector<const char*> fields; };
  const str& kind = kind_.s(); Kind K{};
  if (kind == "line") K = {"line", {"x_label", "y_label"}, "series", {"name", "source", "run", "metric", "points"}};
  else if (kind == "bar") K = {"bar", {"y_label"}, "bars", {"label", "value", "source"}};
  else if (kind == "table") K = {"table", {"columns", "rows"}, nullptr, {}};
  else if (kind == "stat") K = {"stat", {"value", "label", "sub"}, nullptr, {}};
  else if (kind == "text") K = {"text", {"text"}, nullptr, {}};
  else if (kind == "comparison") K = {"comparison", {"metric", "higher_is_better"}, "rows", {"label", "value", "source", "source_url", "note"}};
  V spec = clean_spec(kind_, spec_), out = V::obj();
  for (auto k : K.top) if (spec.has(k)) out.set(k, spec[k]);
  if (out.has("higher_is_better") && !out["higher_is_better"].is_null()) out.set("higher_is_better", flag(out["higher_is_better"]));
  if (!K.key) return out;
  V rows = V::arr();
  for (auto& r : spec[K.key]) {
    if (!r.is_obj() || r["private"]) continue;
    V it = V::obj();
    for (auto f : K.fields) {
      if (!r.has(f)) continue;
      if (str(f) != "points") { it.set(f, str(f) == "value" ? scalar(r[f]) : text(r[f], 2000)); continue; }
      V pts = V::arr(); for (auto& p : r[f]) if (p.is_arr() && p.size() >= 2) pts.push(V::arr({scalar(p[0]), scalar(p[1])}));
      it.set(f, pts);
    }
    rows.push(it);
  }
  out.set(K.key, rows);
  return out;
}

V fnum(const V& v, const V& def) {
  if (v.is_null()) return def;
  if (v.is_bool()) return V(v.d());
  double f; if (v.is_num()) f = v.d(); else if (!v.is_str() || !parse_float(v.s(), f)) return def;
  return std::isfinite(f) ? V(f) : def;
}
}  // namespace u
