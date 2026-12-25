// mlpd: the ML Progress coordinator. Start, signals, launchd socket, idle exit.
#include "app.h"
#include "core.h"
#include "loop.h"
#include "sys.h"
#include <arpa/inet.h>
#include <cerrno>
#include <csignal>
#include <cstdlib>
#include <crt_externs.h>
#include <cstring>
#include <fcntl.h>
#include <launch.h>
#include <mach-o/dyld.h>
#include <spawn.h>
#include <sys/event.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

void conf_load();                    // conf.cpp

static constexpr double IDLE_EXIT_S = 60, CHECK_S = 10, STOP_S = 3, STOP_PUSH_S = 18;
static DB* db;
static DB* reader;
static Core* core;
static int stopping = 0;                                  // the signal that ends this process

// The allocator's small mode (one magazine, freed pages go back at once) saves half a megabyte at rest and all of a burst, but it can
// only be chosen in the environment of a new process. launchd's plist sets it; started by hand, the program starts itself once more.
static const char* const MALLOC_ENV[][2] = {{"MallocSpaceEfficient", "1"}, {"MallocMaxMagazines", "1"}, {"MallocNanoZone", "0"}};
static void small_heap(char** argv) {
  bool missing = false;
  for (auto& e : MALLOC_ENV) if (!getenv(e[0])) { missing = true; setenv(e[0], e[1], 1); }
  if (missing) { char path[1024]; uint32_t n = sizeof path; if (!_NSGetExecutablePath(path, &n)) execv(path, argv); }
  for (auto& e : MALLOC_ENV) unsetenv(e[0]);             // not for the jobs started from here
}
// IOKit is asked without its framework (sys.cpp). Where that does not work, the kernel ends the process: a child finds out.
static void check_io() {
  char path[1024]; uint32_t n = sizeof path; pid_t pid; int st = -1;
  char name[] = "mlpd", arg[] = "--check-io"; char *argv[] = {name, arg, nullptr};
  if (_NSGetExecutablePath(path, &n) || posix_spawn(&pid, path, nullptr, nullptr, argv, *_NSGetEnviron())) return sys::use_framework();
  while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {}
  if (st) sys::use_framework();
}
static void makedirs(const str& p) {
  for (size_t i = 1; i <= p.size(); i++) if (i == p.size() || p[i] == '/') mkdir(p.substr(0, i).c_str(), 0777);
}
static bool open_sockets(std::vector<int>& fds) {        // -> started by launchd, which owns the socket
  int* got = nullptr, one = 1; size_t n = 0;
  if (getppid() == 1 && launch_activate_socket("Listener", &got, &n) == 0 && n) {
    // launchd made the socket, as root, and what is accepted from it inherits that. Without this a connection its client has not closed yet
    // (an idle `mlp run`) keeps the port from the next server that binds it itself (the Python version, when somebody goes back to it).
    for (size_t i = 0; i < n; i++) for (int o : {SO_REUSEADDR, SO_REUSESHAREUID}) setsockopt(got[i], SOL_SOCKET, o, &one, sizeof one);
    fds.assign(got, got + n); free(got); return true;
  }
  int fd = socket(AF_INET, SOCK_STREAM, 0);
  sockaddr_in a{}; a.sin_len = sizeof a; a.sin_family = AF_INET; a.sin_port = htons((uint16_t)conf.port); a.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
  if (fd < 0 || bind(fd, (sockaddr*)&a, sizeof a) || listen(fd, 512)) {
    fprintf(stderr, "cannot listen on 127.0.0.1:%d: %s%s\n", conf.port, strerror(errno), errno == EADDRINUSE ? " (is another coordinator running?)" : "");
    exit(1);
  }
  fds.push_back(fd);
  return false;
}
static V fresh(const V& v) {                               // a copy that shares nothing and has no room to spare
  if (v.t == V::STR) return V(str(v.s()));
  if (v.t == V::ARR) { V o = V::arr(); o.a_->v.reserve(v.items().size()); for (auto& x : v.items()) o.a_->v.push_back(fresh(x)); return o; }
  if (v.t == V::OBJ) { V o = V::obj(); o.o_->v.reserve(v.kv().size()); for (auto& p : v.kv()) o.o_->v.emplace_back(Key(p.first.s()), fresh(p.second)); return o; }
  return v;
}
static void rest() {                                     // the second connection costs 50 KB: not kept when nobody reads
  if (!reader->rest()) { loop::after(2, rest, 2); return; }
  core->_long_series = fresh(core->_long_series);        // (made bit by bit between the rows of large answers, it would keep their pages)
}
// The ids for the relay (easily 500) were noted one by one between the rows they came from, and would keep all those pages.
static void pack(V& ids) {
  if (!ids) return;
  V o = V::obj();
  for (auto& p : ids.kv()) o.o_->v.emplace_back(Key(p.first.s()), p.second);
  ids = V();
  ids = o.copy();                                        // (without room to spare)
  o = V();
  for (V c = ids.copy(); c.o_->v.data() < ids.o_->v.data(); c = ids.copy()) ids = c;             // the list itself moves down as far as it can
}
static void stop_when_quiet() { if (loop::children()) loop::after(0.05, stop_when_quiet); else loop::stop(); }
// A notebook that is just being pushed to Kaggle is waited for: the push would go on by itself, but nobody would write down that it
// went out, and the next process would push it again. (launchd kills after the ExitTimeOut of the agent, 22 s)
static void stop_late(double waited) {
  if (waited < STOP_PUSH_S && loop::running("push")) loop::after(0.1, [waited] { stop_late(waited + 0.1); }, 0); else loop::stop();
}
static void stop_now(int sig) {                          // SIGTERM / SIGINT: a second one does not wait
  if (stopping) return loop::stop();
  stopping = sig;
  loop::after(STOP_S, [] { stop_late(STOP_S); }, 0);
  http::drain(stop_when_quiet);
  app_stopping();
}
static double idle_exit = IDLE_EXIT_S, check = CHECK_S;  // (a test instance may be in more of a hurry: MLP_IDLE_EXIT_S)
static void idle_check() {
  static double since = -1;
  static bool noted = false;                             // the database says "left because there was nothing to do"
  auto stay = [] { if (noted) db->x("DELETE FROM kv WHERE key='idle_exit'"); noted = false; };           // (or the next start would not be news)
  if (stopping) return;
  loop::after(check, idle_check, check / 2);
  stay();
  auto idle = [] { return http::connections() == 0 && loop::children() == 0 && app_idle(); };
  double t = clock_gettime_nsec_np(CLOCK_UPTIME_RAW) * 1e-9;
  if (!idle()) { since = -1; return; }
  if (since < 0) since = t;
  if (t - since < idle_exit) return;
  // From here on nobody is accepted: who connects now waits in launchd's socket, and launchd starts the next process for them.
  http::accepting(false);
  try {
    if (!http::waiting() && idle()) {
      noted = true;
      db->kv_set("idle_exit", V::obj({{"at", u::now()}, {"guard", core->guard["status"]}}));
      db->x("PRAGMA wal_checkpoint(PASSIVE)");
      if (!http::waiting()) { u::log("INFO", "nothing to do: exiting until the next request"); return loop::stop(); }
    }
  } catch (...) { since = -1; http::accepting(true); throw; }              // (a full disk: stay, and stay reachable; the note goes at the next check)
  since = -1;
  http::accepting(true);
  stay();
}

int main(int argc, char** argv) {
  if (argc == 2 && !strcmp(argv[1], "--check-io")) _exit(sys::io_check());
  small_heap(argv);
  heap::install();
  for (int fd; (fd = open("/dev/null", O_RDWR)) >= 0;) if (fd > 2) { close(fd); break; }       // 0, 1 and 2 are never anything else
  // Handlers instead of SIG_IGN: a child gets the default action back by itself. EVFILT_SIGNAL sees the signal either way.
  struct sigaction sa{}; sa.sa_handler = [](int) {}; sa.sa_flags = SA_RESTART;
  for (int s : {SIGTERM, SIGINT, SIGPIPE}) sigaction(s, &sa, nullptr);
  static loop::Source signals{[](loop::Source*, const kevent64_s& e) { stop_now((int)e.ident); }};

  conf_load();
  u::check_instance();
  makedirs(conf.log_dir); makedirs(conf.run_dir);
  int rc = 1;
  try {
    // Without one of these it would run and be deaf. It ends instead, and launchd starts the next one.
    for (int s : {SIGTERM, SIGINT}) if (!loop::ctl(&signals, s, EVFILT_SIGNAL, EV_ADD)) throw std::runtime_error(str("signals: ") + strerror(errno));
    std::vector<int> fds;
    bool on_demand = open_sockets(fds);
    for (int fd : fds) if (!http::serve(fd)) throw std::runtime_error(str("the port cannot be watched: ") + strerror(errno));     // (nobody is let in before run())
    check_io();
    sys::prime();
    db = new DB(conf.db_path); reader = new DB(conf.db_path, true);
    DB::reader_opened = [] { loop::after(2, rest, 2); };
    core = new Core(*db, *reader);
    core->ensure_indexes();
    app_start(*core);
    pack(core->relay_dirty);
    const char *e = getenv("MLP_IDLE_EXIT"), *s = getenv("MLP_IDLE_EXIT_S");
    if (s && conf.isolated) { idle_exit = atof(s); check = std::min(CHECK_S, idle_exit / 4); }
    if (on_demand || (e && !strcmp(e, "1"))) loop::after(check, idle_check, check / 2);
    rc = loop::run();
  } catch (...) { u::log("ERROR", "cannot start: " + loop::error_text()); }
  delete reader; delete db;                              // (the last one out folds the WAL back into the database and leaves it empty)
  if (stopping) { signal(stopping, SIG_DFL); raise(stopping); }              // not status 0, that is the idle exit's: launchd starts it again
  _exit(rc);
}
