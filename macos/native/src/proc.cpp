// Process inspection. Everything through sysctl and libproc: no forks, no psutil.
#include "core.h"
#include <algorithm>
#include <cerrno>
#include <climits>
#include <cstring>
#include <dirent.h>
#include <fcntl.h>
#include <libproc.h>
#include <mach/mach_time.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <time.h>
#include <unistd.h>

namespace {
// The kernel's own creation time, which never changes. psutil 7.2 shifts it when the system clock is stepped
// while the program runs, which made every running job look dead until the next restart: not reproduced.
double adjusted(double ctime) { return ctime; }
double start_of(const kinfo_proc& k) { return (double)k.kp_proc.p_starttime.tv_sec + k.kp_proc.p_starttime.tv_usec / 1000000.0; }

// int(pid) and psutil's checks of it. 1: fine, 0: no such process can exist, -1: Python would raise TypeError/ValueError
int to_pid(const V& v, int& out) {
  int64_t n;
  if (v.is_int() || v.is_bool()) n = v.i();
  else if (v.is_dbl()) { if (!std::isfinite(v.d_)) return -1; if (std::fabs(v.d_) > 1e18) return v.d_ < 0 ? -1 : 0; n = v.i(); }
  else if (v.is_str()) {
    str s = strip(v.s()); char* e;
    if (s.empty()) return -1;
    errno = 0; n = strtoll(s.c_str(), &e, 10);
    if (*e || errno) return -1;
  } else return -1;
  if (n < 0) return -1;
  if (n > INT_MAX) return 0;
  out = (int)n;
  return 1;
}
// 1: found, 0: no such process, -1: cannot be read
int kinfo(int pid, kinfo_proc& k) {
  int m[4] = {CTL_KERN, KERN_PROC, KERN_PROC_PID, pid};
  size_t n = sizeof k;
  if (sysctl(m, 4, &k, &n, nullptr, 0) != 0) return errno == ESRCH ? 0 : -1;
  return n == 0 ? 0 : 1;
}

struct P { int pid, ppid; uid_t uid; dev_t tdev; char stat; double start; char comm[MAXCOMLEN + 1]; };
bool snapshot(std::vector<P>& out) {                  // the whole process table, by pid
  int m[3] = {CTL_KERN, KERN_PROC, KERN_PROC_ALL};
  for (int tries = 0; tries < 8; tries++) {
    size_t need = 0;
    if (sysctl(m, 3, nullptr, &need, nullptr, 0) != 0) return false;
    need += need / 8;
    void* b = mmap(nullptr, need, PROT_READ | PROT_WRITE, MAP_ANON | MAP_PRIVATE, -1, 0);      // (650 KB: given back at once)
    if (b == MAP_FAILED) return false;
    size_t n = need;
    int r = sysctl(m, 3, b, &n, nullptr, 0), e = errno;
    if (r == 0) {
      auto* k = (kinfo_proc*)b;
      size_t c = n / sizeof(kinfo_proc);
      out.reserve(c);
      for (size_t i = 0; i < c; i++) {
        P p{k[i].kp_proc.p_pid, k[i].kp_eproc.e_ppid, k[i].kp_eproc.e_ucred.cr_uid, k[i].kp_eproc.e_tdev,
            k[i].kp_proc.p_stat, start_of(k[i]), {}};
        strlcpy(p.comm, k[i].kp_proc.p_comm, sizeof p.comm);
        out.push_back(p);
      }
    }
    munmap(b, need);
    if (r == 0) { std::sort(out.begin(), out.end(), [](const P& a, const P& b) { return a.pid < b.pid; }); return true; }
    if (e != ENOMEM) return false;
  }
  return false;
}
// psutil's Process(root).children(recursive=True), in its order: indexes into `all`. A "child" older than its parent
// has nothing to do with it (the parent's pid was reused).
std::vector<int> children(const std::vector<P>& all, int root) {
  std::vector<int> ret, by_parent(all.size());
  double born = -1;
  for (size_t i = 0; i < all.size(); i++) { by_parent[i] = (int)i; if (all[i].pid == root) born = all[i].start; }
  if (born < 0) return ret;
  std::stable_sort(by_parent.begin(), by_parent.end(), [&](int a, int b) { return all[a].ppid < all[b].ppid; });
  std::vector<int> stack{root}, seen;
  while (!stack.empty()) {
    int pid = stack.back(); stack.pop_back();
    auto s = std::lower_bound(seen.begin(), seen.end(), pid);
    if (s != seen.end() && *s == pid) continue;
    seen.insert(s, pid);
    auto it = std::lower_bound(by_parent.begin(), by_parent.end(), pid, [&](int a, int p) { return all[a].ppid < p; });
    for (; it != by_parent.end() && all[*it].ppid == pid; ++it)
      if (born <= all[*it].start) { ret.push_back(*it); stack.push_back(all[*it].pid); }
  }
  return ret;
}

// The arguments of a process. 1: read, 0: no such process, -1: not allowed, or a zombie
int cmdline(int pid, std::vector<str>& out) {
  out.clear();
  if (pid == 0) return 1;
  int m[3] = {CTL_KERN, KERN_PROCARGS2, pid};
  for (int tries = 0; tries < 3; tries++) {
    size_t n = 0;
    if (sysctl(m, 3, nullptr, &n, nullptr, 0) != 0) { kinfo_proc k; return kinfo(pid, k) == 0 ? 0 : -1; }
    std::vector<char> b(n + 256);                   // (a buffer that is too small gets the tail only: a program that has just
    size_t got = b.size();                          // called exec may have more than it said)
    if (sysctl(m, 3, b.data(), &got, nullptr, 0) != 0) { kinfo_proc k; return kinfo(pid, k) == 0 ? 0 : -1; }
    if (got == b.size()) continue;
    if (got < sizeof(int)) return 1;
    int nargs; memcpy(&nargs, b.data(), sizeof nargs);
    const char *p = b.data() + sizeof nargs, *e = b.data() + got;
    p += strnlen(p, e - p) + 1;                     // the path of the executable, then padding
    while (p < e && *p == 0) p++;
    while (p < e && nargs > 0) {
      const char* z = (const char*)memchr(p, 0, e - p);
      if (!z) break;
      out.emplace_back(p, z - p);
      p = z + 1; nargs--;
    }
    return 1;
  }
  return -1;
}
str basename_of(const str& s) { size_t i = s.rfind('/'); return i == str::npos ? s : s.substr(i + 1); }
str lstrip_dash(const str& s) { size_t i = s.find_first_not_of('-'); return i == str::npos ? str() : s.substr(i); }
// psutil's name(): the kernel cuts it after 16 bytes, the first argument may have it in full
str full_name(const char* comm, const std::vector<str>& cmd) {
  str n = comm;
  if (ulen(n) >= 15 && !cmd.empty()) { str b = basename_of(cmd[0]); if (starts(b, n)) return b; }
  return n;
}
str join_lower(const std::vector<str>& cmd) { return lower(join(cmd, " ")); }

bool mcp_or_lsp(const str& cmd, const str& name, bool child_of_root) {
  for (auto h : TIER3_SERVER_HINTS) if (has_sub(cmd, h)) return true;
  if (child_of_root) {
    str n = lower(lstrip_dash(name));
    if ((n == "node" || n == "python" || n == "python3" || n == "uvx" || n == "npx") && (has_sub(cmd, "server") || has_sub(cmd, "stdio"))) return true;
  }
  return false;
}
bool tty_of(dev_t tdev) {                           // is this device one of /dev/tty*? (psutil's terminal map)
  if (tdev == NODEV) return false;
  char name[128]; struct stat st;
  if (devname_r(tdev, S_IFCHR, name, sizeof name) && !strncmp(name, "tty", 3)) {
    str p = str("/dev/") + name;
    if (stat(p.c_str(), &st) == 0 && st.st_rdev == tdev) return true;
  }
  int fd = open("/dev", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
  if (fd < 0) return false;
  DIR* d = fdopendir(fd);
  if (!d) { close(fd); return false; }
  bool hit = false;
  while (dirent* e = readdir(d))
    if (!strncmp(e->d_name, "tty", 3) && fstatat(fd, e->d_name, &st, 0) == 0 && st.st_rdev == tdev) { hit = true; break; }
  closedir(d);
  return hit;
}
void to_ints(const V& v, std::vector<int>& out) {   // a set or a list of pids
  auto add = [&](const V& x) { int p; if (to_pid(x, p) == 1) out.push_back(p); };
  for (auto& x : v.items()) add(x);
  for (auto& x : v.kv()) add(V(x.first));
}
bool has(const std::vector<int>& v, int x) { return std::binary_search(v.begin(), v.end(), x); }
}  // namespace

// ---------------------------------------------------------------- for throttle.cpp
namespace px {
char stat_of(int pid) {                             // p_stat; 0: no such process, -1: cannot be told
  kinfo_proc k;
  int r = kinfo(pid, k);
  return r == 1 ? k.kp_proc.p_stat : (char)r;
}
bool cpu_seconds(int pid, double& s) {              // user + system time (psutil's cpu_times); the kernel counts in mach units
  static const mach_timebase_info_data_t tb = [] { mach_timebase_info_data_t t; mach_timebase_info(&t); return t; }();
  proc_taskinfo ti;
  if (proc_pidinfo(pid, PROC_PIDTASKINFO, 0, &ti, sizeof ti) != sizeof ti) return false;
  s = (double)(ti.pti_total_user * tb.numer / tb.denom) / 1e9 + (double)(ti.pti_total_system * tb.numer / tb.denom) / 1e9;
  return true;
}
}  // namespace px

namespace u {
V proc_started(const V& pid) {
  int p; kinfo_proc k;
  if (to_pid(pid, p) != 1 || kinfo(p, k) != 1) return V();
  return V(adjusted(start_of(k)));
}

// Is the process recorded as (pid, creation time) still there? "alive", "dead" (no such pid, a zombie, or the pid now
// belongs to a process created at another time) or "unknown": it could not be inspected, which is NOT "dead".
// A record without a creation time is judged by the pid alone.
V proc_state(const V& pid, const V& started) {
  int p; kinfo_proc k;
  int r = to_pid(pid, p);
  if (r == 1) r = kinfo(p, k);
  if (r < 0) return "unknown";
  if (r == 0 || k.kp_proc.p_stat == SZOMB) return "dead";
  if (started.is_null()) return "alive";
  if (!started.is_num() && !started.is_bool()) return "unknown";
  return std::fabs(adjusted(start_of(k)) - started.d()) <= PID_START_TOLERANCE_S ? "alive" : "dead";
}

// The processes of this process group that still run (zombies don't count), by pid. False: they cannot be read.
static bool in_group(const V& pgid, std::vector<std::pair<int, double>>& out) {
  if (!pgid.is_num()) return true;
  int m[4] = {CTL_KERN, KERN_PROC, KERN_PROC_PGRP, (int)pgid.i()};
  kinfo_proc few[12];
  std::vector<char> more;
  void* b = few; size_t n = sizeof few;
  while (sysctl(m, 4, b, &n, nullptr, 0) != 0) {
    if (errno != ENOMEM || more.size() > (64u << 20)) return false;
    more.assign(more.empty() ? 128 * sizeof(kinfo_proc) : more.size() * 4, 0);
    b = more.data(); n = more.size();
  }
  for (size_t i = 0; i < n / sizeof(kinfo_proc); i++) {
    auto& k = ((kinfo_proc*)b)[i];
    if (k.kp_proc.p_stat != SZOMB && k.kp_eproc.e_pgid == m[3]) out.push_back({k.kp_proc.p_pid, start_of(k)});
  }
  std::sort(out.begin(), out.end());
  return true;
}
V group_members(const V& pgid) {
  std::vector<std::pair<int, double>> found;
  if (!in_group(pgid, found)) return V();
  V out = V::arr();
  for (auto& p : found) out.push(V(p.first));
  return out;
}
V group_who(const V& pgid) {
  std::vector<std::pair<int, double>> found;
  if (!in_group(pgid, found)) return V();
  V out = V::arr();
  for (auto& p : found) out.push(V::arr({p.first, p.second}));
  return out;
}

int open_file(const str& path) {
  if (path.find('\0') != str::npos) { errno = ENOENT; return -1; }
  int fd;
  while ((fd = open(path.c_str(), O_RDONLY | O_NONBLOCK | O_CLOEXEC)) < 0 && errno == EINTR) {}
  if (fd < 0) return -1;
  struct stat st;
  int e = fstat(fd, &st) ? errno : S_ISREG(st.st_mode) ? 0 : S_ISDIR(st.st_mode) ? EISDIR : EFTYPE;
  if (e) { close(fd); errno = e; return -1; }
  return fd;
}
bool read_file(const str& path, size_t max, str& out) {
  int fd = open_file(path), e = errno;
  if (fd < 0) return false;
  char b[16384]; ssize_t n = 0;
  while (out.size() <= max && ((n = read(fd, b, sizeof b)) > 0 || (n < 0 && errno == EINTR))) if (n > 0) out.append(b, n);
  e = n < 0 ? errno : out.size() > max ? EFBIG : 0;
  close(fd);
  errno = e;
  return !e;
}
bool write_file(const str& path, const str& tmp, const str& data, bool* renaming) {
  if (renaming) *renaming = false;
  int fd = -1, e = 0;
  for (int i = 0; i < 2 && fd < 0; i++) {         // (one left over from a crash, or whatever else has our name, is not written to: it goes)
    if (i && unlink(tmp.c_str())) break;
    while ((fd = open(tmp.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0666)) < 0 && errno == EINTR) {}
    if (fd < 0 && errno != EEXIST) return false;
  }
  if (fd < 0) return false;
  for (size_t at = 0; at < data.size() && !e;) {
    ssize_t n = write(fd, data.data() + at, data.size() - at);
    if (n > 0) at += n; else if (n == 0) e = EIO; else if (errno != EINTR) e = errno;
  }
  if (close(fd) && !e) e = errno;
  if (!e && rename(tmp.c_str(), path.c_str())) { e = errno; if (renaming) *renaming = true; }
  if (e) unlink(tmp.c_str());
  errno = e;
  return !e;
}
bool utf8(const str& s) {
  for (size_t i = 0; i < s.size();) {
    unsigned char c = s[i];
    if (c < 0x80) { i++; continue; }
    size_t n = c >= 0xC2 && c < 0xE0 ? 1 : c >= 0xE0 && c < 0xF0 ? 2 : c >= 0xF0 && c < 0xF5 ? 3 : 0;
    if (!n || i + n >= s.size()) return false;
    for (size_t k = 1; k <= n; k++) if (((unsigned char)s[i + k] & 0xC0) != 0x80) return false;
    unsigned char d = s[i + 1];
    if ((c == 0xE0 && d < 0xA0) || (c == 0xED && d > 0x9F) || (c == 0xF0 && d < 0x90) || (c == 0xF4 && d > 0x8F)) return false;
    i += n + 1;
  }
  return true;
}

// The process has a controlling terminal: started by hand in a shell that watches its jobs. Stopping it would hand
// the terminal back to that shell ("suspended"), so such a process is never stopped.
V has_terminal(const V& pid) {
  int p; kinfo_proc k;
  return to_pid(pid, p) == 1 && kinfo(p, k) == 1 && tty_of(k.kp_eproc.e_tdev);
}

// At background priority already (taskpolicy -b, or put there by whoever else manages it)? None: cannot be told.
// (The task's base priority, 4 when backgrounded. getpriority(PRIO_DARWIN_PROCESS) answers for the caller, not for the pid.)
V proc_backgrounded(const V& pid) {
  int p; proc_taskinfo ti;
  if (to_pid(pid, p) != 1 || proc_pidinfo(p, PROC_PIDTASKINFO, 0, &ti, sizeof ti) != sizeof ti) return V();
  return ti.pti_priority <= 4;
}

// The private memory footprint in bytes (what Activity Monitor shows), or None.
V proc_footprint(const V& pid) {
  int p; rusage_info_v4 ri;
  if (to_pid(pid, p) != 1 || proc_pid_rusage(p, RUSAGE_INFO_V4, (rusage_info_t*)&ri) != 0) return V();
  return V((long long)ri.ri_phys_footprint);
}

// {pid: its start time as `ps -o lstart=` prints it (UTC, C locale, single spaces)} for the pids that exist. The fan
// limit's watchdog (a shell) compares this text to tell a process from another one that got its pid later.
V ps_lstart(const V& pids) {
  std::vector<int> ps; to_ints(pids, ps);
  std::sort(ps.begin(), ps.end());
  ps.erase(std::unique(ps.begin(), ps.end()), ps.end());
  static const char* const D[] = {"Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"};
  static const char* const M[] = {"Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"};
  V got = V::obj();
  for (int p : ps) {
    kinfo_proc k; tm t;
    if (p <= 1 || kinfo(p, k) != 1) continue;
    time_t s = k.kp_proc.p_starttime.tv_sec;
    gmtime_r(&s, &t);
    got.set(std::to_string(p), fmt("%s %s %d %02d:%02d:%02d %d", D[t.tm_wday], M[t.tm_mon], t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec, t.tm_year + 1900));
  }
  return got;
}

// Recursive descendant (pid, started) pairs of a job process, never pid itself or the coordinator.
V job_descendants(const V& pid) {
  int p, me = getpid(), parent = getppid();
  std::vector<P> all;
  V out = V::arr();
  if (to_pid(pid, p) != 1 || !snapshot(all)) return out;
  for (int i : children(all, p)) {
    if (all[i].pid <= 1 || all[i].pid == me || all[i].pid == parent) continue;
    V st = proc_started(all[i].pid);
    if (!st.is_null()) out.push(V::arr({all[i].pid, st}));
  }
  return out;
}

// The process has a controlling terminal whose session leader is an interactive shell. When unsure: yes (never stopped).
V _is_interactive_tty_child(const V& pid) {
  int p; kinfo_proc k;
  if (to_pid(pid, p) != 1 || kinfo(p, k) != 1) return true;
  if (!tty_of(k.kp_eproc.e_tdev)) return false;
  int sid = getsid(p);
  if (sid < 0 || kinfo(sid, k) != 1) return true;
  std::vector<str> cmd;
  if (strlen(k.kp_proc.p_comm) >= 15 && cmdline(sid, cmd) == 0) return true;
  return in_set(INTERACTIVE_SHELLS, lower(lstrip_dash(full_name(k.kp_proc.p_comm, cmd))));
}

// Heuristic for stdio MCP/LSP servers spawned directly by an agent harness.
V _is_mcp_or_lsp(const V& pid, const V& root_pids) {
  int p; kinfo_proc k; std::vector<str> cmd; std::vector<int> roots;
  if (to_pid(pid, p) != 1 || cmdline(p, cmd) != 1 || kinfo(p, k) != 1) return true;
  to_ints(root_pids, roots);
  std::sort(roots.begin(), roots.end());
  return mcp_or_lsp(join_lower(cmd), full_name(k.kp_proc.p_comm, cmd), has(roots, k.kp_eproc.e_ppid));
}

// Child processes spawned by coding agent CLIs, without the harnesses themselves, MCP/LSP servers, lock-sensitive tools,
// shells and the coordinator. -> {pid: [pid, started]}
V discover_agent_children(const V& exclude_pids, const V& exclude_pgids) {
  std::vector<int> ex_pids{getpid(), getppid(), 0, 1}, ex_pgids{getpgrp()}, roots;
  to_ints(exclude_pids, ex_pids); std::sort(ex_pids.begin(), ex_pids.end());
  to_ints(exclude_pgids, ex_pgids); std::sort(ex_pgids.begin(), ex_pgids.end());
  std::vector<P> all;
  V found = V::obj();
  if (!snapshot(all)) return found;
  std::vector<str> cmd;
  uid_t uid = geteuid();
  for (auto& p : all) {
    // (the arguments of other users' processes are not ours to read: only their name counts, as in Python)
    if (p.stat == SZOMB || (uid != 0 && p.uid != uid)) cmd.clear();
    else if (cmdline(p.pid, cmd) == 0) continue;
    if (in_set(AGENT_HARNESS_NAMES, lower(lstrip_dash(full_name(p.comm, cmd)))) || (!cmd.empty() && in_set(AGENT_HARNESS_NAMES, lower(lstrip_dash(basename_of(cmd[0]))))))
      roots.push_back(p.pid);
  }
  std::sort(roots.begin(), roots.end());
  std::vector<int> done;
  for (int r : roots) for (int i : children(all, r)) {
    auto& c = all[i];
    if (has(ex_pids, c.pid) || has(roots, c.pid) || std::find(done.begin(), done.end(), c.pid) != done.end()) continue;
    int pg = getpgid(c.pid);                        // (fails for a zombie)
    if (pg < 0 || has(ex_pgids, pg)) continue;
    if (cmdline(c.pid, cmd) != 1) continue;
    str full = full_name(c.comm, cmd), name = lower(lstrip_dash(full)), base = cmd.empty() ? name : lower(lstrip_dash(basename_of(cmd[0])));
    if (in_set(AGENT_HARNESS_NAMES, name) || in_set(AGENT_HARNESS_NAMES, base)) continue;
    if (in_set(TIER3_EXCLUDE_BINS, name) || in_set(TIER3_EXCLUDE_BINS, base)) continue;
    if (mcp_or_lsp(join_lower(cmd), full, has(roots, c.ppid))) continue;
    V st = proc_started(c.pid);
    if (st.is_null()) continue;
    done.push_back(c.pid);
    found.set(std::to_string(c.pid), V::arr({c.pid, st}));
  }
  return found;
}
}  // namespace u
