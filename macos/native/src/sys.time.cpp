// The four calendar functions this program uses, under libc's names: calls from here end here, the libraries keep libc's.
// libc's strftime() and localtime_r() set up time zone state for good, 48 KB of memory for the one time stamp in a log line.
// Whatever is not plain (the TZ variable, dates beyond the zone file's table, other formats) is still answered by libc.
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <dlfcn.h>
#include <fcntl.h>
#include <unistd.h>

namespace {
constexpr const char *DAYS = "SunMonTueWedThuFriSat", *MONTHS = "JanFebMarAprMayJunJulAugSepOctNovDec";
template <class F> F* libc(const char* name) { return (F*)dlsym(RTLD_NEXT, name); }

long long days_before(long long y, int m) {              // days from 1970-01-01 to the first of month m (0-11) of year y
  y -= m < 2;
  long long era = (y >= 0 ? y : y - 399) / 400, yoe = y - era * 400, doy = (153 * ((m + 10) % 12) + 2) / 5;
  return era * 146097 + yoe * 365 + yoe / 4 - yoe / 100 + doy - 719468;
}

// The time zone file (RFC 9636) of this Mac, read anew each time: the user may travel. -> false: ask libc
struct Zone { int offset; bool dst; char name[8]; };
bool zone_at(time_t t, Zone& z) {
  if (getenv("TZ")) return false;
  unsigned char b[2048];
  int fd = open("/etc/localtime", O_RDONLY | O_CLOEXEC);
  if (fd < 0) return false;
  struct Close { int fd; ~Close() { close(fd); } } closing{fd};
  auto number = [](const unsigned char* p, int n) { uint64_t v = 0; while (n--) v = v << 8 | *p++; return v; };
  auto load = [&](off_t at, size_t n) { return n <= sizeof b && pread(fd, b, n, at) == (ssize_t)n; };
  off_t at = 0;
  uint64_t utc, standard, leaps, times, types, chars;
  for (int part = 0; part < 2; part++) {                 // the old 32-bit data and the 64-bit data after it, each with a header
    if (!load(at, 44) || memcmp(b, "TZif", 4) || b[4] < '2') return false;
    utc = number(b + 20, 4); standard = number(b + 24, 4); leaps = number(b + 28, 4); times = number(b + 32, 4); types = number(b + 36, 4); chars = number(b + 40, 4);
    if (times > 100000 || types > 256 || chars > 256 || utc > 256 || standard > 256 || leaps) return false;
    at += 44;
    if (!part) at += times * 5 + types * 6 + chars + standard + utc;
  }
  uint64_t lo = 0, hi = times;                           // the last change at or before t
  while (lo < hi) {
    uint64_t mid = (lo + hi) / 2;
    if (!load(at + mid * 8, 8)) return false;
    if ((int64_t)number(b, 8) <= t) lo = mid + 1; else hi = mid;
  }
  off_t type_at = at + times * 9, end = type_at + types * 6 + chars + standard + utc;
  if (!lo && times) return false;
  if (lo == times) {                                     // after the last one: a zone that still changes has the rule at the end, "EST5EDT,M3..."
    ssize_t n = pread(fd, b, 128, end);
    if (n < 2 || memchr(b, ',', n)) return false;
  }
  int type = 0;
  if (lo) { if (!load(at + times * 8 + lo - 1, 1)) return false; type = b[0]; }
  if ((uint64_t)type >= types || !load(type_at + type * 6, 6)) return false;
  z.offset = (int32_t)number(b, 4); z.dst = b[4];
  unsigned name = b[5];
  if (name >= chars || !load(type_at + types * 6 + name, std::min<uint64_t>(chars - name, sizeof z.name - 1))) return false;
  b[std::min<uint64_t>(chars - name, sizeof z.name - 1)] = 0;
  strlcpy(z.name, (char*)b, sizeof z.name);
  return true;
}
}  // namespace

extern "C" {
tm* gmtime_r(const time_t* when, tm* r) {
  long long t = *when, day = t / 86400, s = t % 86400;
  if (s < 0) { s += 86400; day--; }
  long long y = 1970 + day / 366;
  while (days_before(y, 0) > day) y--;
  while (days_before(y + 1, 0) <= day) y++;
  long long first = days_before(y, 0);
  int m = 11;
  while (days_before(y, m) > day) m--;
  static char utc[] = "UTC";
  *r = {};
  r->tm_year = (int)(y - 1900); r->tm_mon = m; r->tm_mday = (int)(day - days_before(y, m)) + 1;
  r->tm_yday = (int)(day - first); r->tm_wday = (int)((day % 7 + 11) % 7);
  r->tm_hour = (int)(s / 3600); r->tm_min = (int)(s / 60 % 60); r->tm_sec = (int)(s % 60); r->tm_zone = utc;
  return r;
}
time_t timegm(tm* t) {                                   // (fields that are out of range count on, as in libc; they are not put in order)
  long long y = t->tm_year + 1900LL + t->tm_mon / 12; int m = t->tm_mon % 12;
  if (m < 0) { m += 12; y--; }
  return (((days_before(y, m) + t->tm_mday - 1) * 24 + t->tm_hour) * 60 + t->tm_min) * 60 + t->tm_sec;
}
tm* localtime_r(const time_t* when, tm* r) {
  static Zone z;
  Zone now;
  if (!zone_at(*when, now)) { static auto real = libc<decltype(localtime_r)>("localtime_r"); return real(when, r); }
  z = now;
  time_t t = *when + z.offset;
  gmtime_r(&t, r);
  r->tm_isdst = z.dst; r->tm_gmtoff = z.offset; r->tm_zone = z.name;
  return r;
}
size_t strftime(char* out, size_t size, const char* format, const tm* t) {
  size_t n = 0;
  for (const char* f = format; *f; f++) {
    char b[16] = {*f}; int k = 1;
    if (*f == '%') switch (*++f) {
      case 'Y': k = snprintf(b, sizeof b, "%d", t->tm_year + 1900); break;
      case 'm': k = snprintf(b, sizeof b, "%02d", t->tm_mon + 1); break;
      case 'd': k = snprintf(b, sizeof b, "%02d", t->tm_mday); break;
      case 'H': k = snprintf(b, sizeof b, "%02d", t->tm_hour); break;
      case 'M': k = snprintf(b, sizeof b, "%02d", t->tm_min); break;
      case 'S': k = snprintf(b, sizeof b, "%02d", t->tm_sec); break;
      case 'a': k = snprintf(b, sizeof b, "%.3s", t->tm_wday >= 0 && t->tm_wday < 7 ? DAYS + 3 * t->tm_wday : "?"); break;
      case 'b': k = snprintf(b, sizeof b, "%.3s", t->tm_mon >= 0 && t->tm_mon < 12 ? MONTHS + 3 * t->tm_mon : "?"); break;
      default: { static auto real = libc<decltype(strftime)>("strftime"); return real(out, size, format, t); }
    }
    if (n + k >= size) return 0;
    memcpy(out + n, b, k); n += k;
  }
  if (size) out[n] = 0;
  return n;
}
}
