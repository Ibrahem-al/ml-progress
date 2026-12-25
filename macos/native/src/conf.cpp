// The instance: where it lives, what it may do.
#include "core.h"
#include <mach-o/dyld.h>
#include <cerrno>
#include <climits>
#include <cstdio>
#include <cstdlib>
#include <pwd.h>
#include <sys/stat.h>
#include <unistd.h>

Conf conf;

static str env(const char* k) { const char* v = getenv(k); return v ? v : ""; }
static str home_dir() {
  str h = env("HOME");
  if (h.empty()) if (passwd* p = getpwuid(getuid())) h = p->pw_dir;
  while (h.size() > 1 && h.back() == '/') h.pop_back();
  return h;
}
static str abspath(str p) {                              // os.path.abspath(os.path.expanduser(p))
  if (p[0] == '~' && (p.size() == 1 || p[1] == '/')) p = home_dir() + p.substr(1);
  if (p[0] != '/') { char b[PATH_MAX]; if (getcwd(b, sizeof b)) p = str(b) + "/" + p; }
  std::vector<str> parts;
  for (auto& x : split(p, '/')) {
    if (x.empty() || x == ".") continue;
    if (x == "..") { if (!parts.empty()) parts.pop_back(); } else parts.push_back(x);
  }
  return "/" + join(parts, "/");
}
static str real(const str& p, int depth = 0) {           // os.path.realpath: also for what does not exist (yet)
  char b[PATH_MAX];
  if (realpath(p.c_str(), b)) return b;
  size_t k = p.rfind('/');
  if (p.size() < 2 || k == str::npos || depth > 40) return p;
  str dir = real(k ? p.substr(0, k) : "/", depth + 1), at = (dir == "/" ? "" : dir) + p.substr(k);
  ssize_t n = readlink(at.c_str(), b, sizeof b - 1);
  if (n <= 0) return at;
  str to(b, n);
  return real(abspath(to[0] == '/' ? to : dir + "/" + to), depth + 1);
}

void conf_load() {
  conf.home = home_dir();
  str live = conf.home + "/.ml-progress", port = strip(env("MLP_PORT")), home = env("MLP_HOME"), db = env("MLP_DB"), base = env("MLP_BASE");
  if (getenv("MLP_PORT")) {
    char* end; errno = 0; long n = strtol(port.c_str(), &end, 10);
    if (port.empty() || *end || errno || n < 1 || n > 65535) { fprintf(stderr, "MLP_PORT is not a port number: '%s'\n", port.c_str()); exit(1); }
    conf.port = (int)n;
  }
  char exe[PATH_MAX]; uint32_t len = sizeof exe;             // like Python: the folder the program is installed in (<base>/native/mlpd)
  str self = _NSGetExecutablePath(exe, &len) ? str() : real(exe);
  for (int k = 0; k < 2; k++) self = self.substr(0, self.rfind('/') == str::npos ? 0 : self.rfind('/'));
  conf.base = abspath(!base.empty() ? base : self.empty() ? live : self);
  conf.data = abspath(home.empty() ? live : home);
  conf.log_dir = conf.data + "/logs"; conf.run_dir = conf.data + "/run";
  conf.db_path = abspath(db.empty() ? conf.data + "/state.db" : db);
  // Anything but the default instance is a test instance: it must not read the Keychain publish token, call the real kaggle CLI
  // or watch the fans unless that is asked for explicitly.
  conf.isolated = conf.port != 7777 || !db.empty() || conf.data != abspath(live);
  auto may = [](const char* k) { return !conf.isolated || env(k) == "1"; };
  conf.allow_keychain = may("MLP_ALLOW_KEYCHAIN"); conf.allow_kaggle = may("MLP_ALLOW_KAGGLE");
  conf.allow_fanwatch = may("MLP_ALLOW_FANWATCH");
  conf.test = conf.isolated && env("MLP_TEST") == "1";
}

namespace u {
// A test instance may never open the live database.
V check_instance() {
  str live = real(conf.home + "/.ml-progress") + "/state.db";
  if (conf.isolated && real(conf.db_path) == live) {
    fprintf(stderr, "refusing to start: a non-default instance (MLP_PORT=%d) would open the live database %s; set MLP_HOME (and MLP_DB) to a temp dir\n",
            conf.port, live.c_str());
    exit(1);
  }
  return V();
}
}  // namespace u
