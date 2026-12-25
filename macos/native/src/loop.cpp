// kqueue event loop, timers, child processes. See loop.h.
#include "core.h"
#include "loop.h"
#include "sys.h"
#include <cerrno>
#include <crt_externs.h>
#include <csignal>
#include <cstring>
#include <ctime>
#include <fcntl.h>
#include <spawn.h>
#include <sys/event.h>
#include <sys/wait.h>
#include <unistd.h>

namespace loop {
namespace {
struct Timer { double due, late; uint64_t id; Fn f; };
struct Grave { Source* s; void (*del)(Source*); };
int kq = -1;
bool stopping = false;
bool rearm = false;                  // the timers changed since the kernel timer was set
double unset = 0;                    // > 0: the kernel timer could not be set, so the next wait ends after this many seconds
uint64_t next_id = 1;
std::vector<Timer> timers;           // unsorted: there are a dozen of them
std::vector<Fn> posted;
std::vector<Grave> graves;

double mono_s() { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW) * 1e-9; }
int queue() {
  if (kq < 0) { kq = kqueue(); fcntl(kq, F_SETFD, FD_CLOEXEC); }
  return kq;
}
// "except Exception: LOG.exception(..)" of the background tasks: one failing callback never takes the process down
template <class F> void guarded(F&& f) {
  try { f(); } catch (...) { u::log("ERROR", "callback: " + error_text()); }
}
// Wake up once for as many timers as their leeways allow: at the last due time not after the first deadline.
// -> a timer is due already
bool arm() {
  rearm = false; unset = 0;
  if (timers.empty()) return false;  // (a timer still set in the kernel wakes the loop once for nothing)
  double limit = 1e300, at = 0;
  for (auto& t : timers) limit = std::min(limit, t.late);
  for (auto& t : timers) if (t.due <= limit) at = std::max(at, t.due);
  double wait = at - mono_s();
  if (wait < 1e-6) return rearm = true;
  kevent64_s e;
  EV_SET64(&e, 1, EVFILT_TIMER, EV_ADD | EV_ONESHOT, NOTE_NSECONDS | NOTE_LEEWAY, (int64_t)(wait * 1e9), 0, 0, (uint64_t)(std::max(0.0, limit - at) * 1e9));
  if (kevent64(queue(), &e, 1, nullptr, 0, KEVENT_FLAG_IMMEDIATE, nullptr)) rearm = true, unset = wait;       // (tried again on the next turn)
  return false;
}
void run_timers() {
  double t = mono_s();
  for (;;) {
    size_t k = timers.size();
    for (size_t i = 0; i < timers.size(); i++)
      if (timers[i].due <= t && (k == timers.size() || timers[i].due < timers[k].due || (timers[i].due == timers[k].due && timers[i].id < timers[k].id))) k = i;
    if (k == timers.size()) return;
    Fn f = std::move(timers[k].f);
    if (k + 1 != timers.size()) timers[k] = std::move(timers.back());
    timers.pop_back();
    rearm = true;
    guarded(f);
  }
}
}  // namespace

str error_text() {
  try { throw; }
  catch (const ApiError& e) { return e.msg; }
  catch (const BadInput& e) { return e.msg; }
  catch (const JsonError& e) { return e.msg; }
  catch (const std::exception& e) { return e.what(); }
  catch (...) { return "unknown error"; }
}
uint64_t after(double seconds, Fn f, double leeway) {
  if (!(seconds > 0)) seconds = 0;
  if (leeway < 0) leeway = seconds < 1.5 ? 0 : seconds < 30 ? seconds * 0.05 : std::min(seconds * 0.1, 10.0);
  double due = mono_s() + seconds;
  timers.push_back({due, due + leeway, next_id, std::move(f)});
  rearm = true;
  return next_id++;
}
void cancel(uint64_t id) {
  for (size_t i = 0; i < timers.size(); i++) if (timers[i].id == id) {
    Fn dead = std::move(timers[i].f);          // (what it captured may cancel timers itself when it goes)
    if (i + 1 != timers.size()) timers[i] = std::move(timers.back());
    timers.pop_back();
    rearm = true;
    return;
  }
}
void post(Fn f) { posted.push_back(std::move(f)); }
bool ctl(Source* s, uint64_t ident, int16_t filter, uint16_t flags, uint32_t fflags, int64_t data) {
  kevent64_s e;
  EV_SET64(&e, ident, filter, flags, fflags, data, (uint64_t)(uintptr_t)s, 0, 0);
  return kevent64(queue(), &e, 1, nullptr, 0, KEVENT_FLAG_IMMEDIATE, nullptr) == 0;
}
void bury(Source* s, void (*del)(Source*)) {
  if (s->dead) return;
  s->dead = true;
  graves.push_back({s, del});
}
void stop() { stopping = true; }

int run() {
  kevent64_s ev[16];
  timers.reserve(32);                                    // (grown in the middle of a large answer, it would keep a page there)
  while (!stopping) {
    if (!graves.empty()) { auto g = std::move(graves); graves.clear(); for (auto& x : g) x.del(x.s); }
    if (!posted.empty()) { auto p = std::move(posted); posted.clear(); for (auto& f : p) guarded(f); }
    bool now = rearm && arm();
    now = now || !posted.empty() || !graves.empty() || stopping;
    double again = now ? 0 : heap::trim();     // (freed memory goes back before a wait, twice a second at most)
    if (unset > 0) again = std::min(again > 0 ? again : 1.0, unset);
    timespec wait{(time_t)again, (long)((again - (time_t)again) * 1e9)};
    int n = kevent64(queue(), nullptr, 0, ev, 16, now ? KEVENT_FLAG_IMMEDIATE : 0, again > 0 ? &wait : nullptr);
    if (n < 0 && errno != EINTR) { u::log("ERROR", str("kevent: ") + strerror(errno)); return 1; }
    for (int i = 0; i < n; i++) {
      auto* s = (Source*)(uintptr_t)ev[i].udata;
      if (!s) rearm = true;                    // the timer: also when it is a nanosecond early and nothing is due yet
      else if (!s->dead) guarded([&] { s->fn(s, ev[i]); });
    }
    run_timers();
  }
  return 0;
}

// ------------------------------------------------------------------------------------------ child processes
namespace {
struct Wait : Source { int pid; std::function<void(int)> f; double again = 0.005; };
void reap(Wait* w) {
  int st = -1, r = waitpid(w->pid, &st, WNOHANG);
  if (r == 0 || (r < 0 && errno == EINTR)) { after(w->again, [w] { reap(w); }); return; }     // told of the exit a moment before it can be waited for
  auto f = std::move(w->f);
  bury(w, [](Source* s) { delete (Wait*)s; });
  f(r < 0 ? -1 : st);
}
struct Child : Source {
  int pid = 0, in = -1, out = -1, err = -1;
  bool exited = false, cut = false;                       // cut: a part of what it said could not be read
  std::vector<str> argv;
  size_t off = 0, max;
  uint64_t timer = 0;
  str input;
  Out res;
  std::function<void(Out)> done;
};
std::vector<Child*> kids;                                 // not finished yet
void shut(int& fd) { if (fd >= 0) { close(fd); fd = -1; } }
void child_check(Child* c) {
  // like communicate(): the end is when both pipes are closed and the process is gone; after a timeout only the latter
  if (!c->exited || (!c->res.timeout && (c->out >= 0 || c->err >= 0)) || c->dead) return;
  shut(c->in); shut(c->out); shut(c->err);
  cancel(c->timer);
  kids.erase(std::find(kids.begin(), kids.end(), c));
  auto done = std::move(c->done);
  Out res = std::move(c->res);
  if (c->cut) res.rc = -1;                                // (half an answer, or none, must not pass for a whole one)
  bury(c, [](Source* s) { delete (Child*)s; });
  if (done) done(std::move(res));
}
void child_event(Source* s, const kevent64_s& e) {
  auto* c = (Child*)s;
  if (e.filter == EVFILT_WRITE && c->in >= 0) {
    ssize_t n = write(c->in, c->input.data() + c->off, c->input.size() - c->off);
    if (n > 0) c->off += n;
    if (c->off >= c->input.size() || (n < 0 && errno != EAGAIN && errno != EINTR)) { shut(c->in); str().swap(c->input); }
  } else if (e.filter == EVFILT_READ) {
    int& fd = (int)e.ident == c->out ? c->out : c->err;
    if (fd != (int)e.ident) return;
    str& to = &fd == &c->out ? c->res.out : c->res.err;
    char buf[8192];
    ssize_t n = read(fd, buf, sizeof buf);
    if (n > 0) {
      size_t room = c->max - std::min(c->max, to.size());                                     // over the cap: read and thrown away
      to.append(buf, std::min((size_t)n, room));
      c->res.more |= (size_t)n > room;
    }
    else if (n == 0 || (errno != EAGAIN && errno != EINTR)) { if (n < 0) c->cut = true; shut(fd); }
  }
  child_check(c);
}
bool pipe_to(int p[2], int parent_end) {
  if (pipe(p) < 0) { p[0] = p[1] = -1; return false; }
  fcntl(p[0], F_SETFD, FD_CLOEXEC); fcntl(p[1], F_SETFD, FD_CLOEXEC);
  return !fcntl(p[parent_end], F_SETFL, O_NONBLOCK);      // (one that blocks would stop everybody)
}
}  // namespace

void on_exit(int pid, std::function<void(int)> f) {
  auto* w = new Wait;
  w->fn = [](Source* s, const kevent64_s&) { reap((Wait*)s); };
  w->pid = pid; w->f = std::move(f);
  if (ctl(w, pid, EVFILT_PROC, EV_ADD | EV_ONESHOT, NOTE_EXIT)) return;
  if (errno != ESRCH) w->again = 0.25;                   // (nobody will tell: asked again and again)
  post([w] { reap(w); });                                // gone already
}

void spawn(const Proc& p, std::function<void(Out)> done) {
  auto* c = new Child;
  c->fn = child_event; c->max = p.max_out; c->done = std::move(done);
  int in[2] = {-1, -1}, out[2] = {-1, -1}, err[2] = {-1, -1}, rc = 0;
  if ((!p.in.empty() && !pipe_to(in, 1)) || !pipe_to(out, 0) || !pipe_to(err, 0)) rc = errno;
  if (p.argv.empty()) rc = ENOENT;
  if (!rc) {
    std::vector<char*> argv, envp;
    for (auto& a : p.argv) argv.push_back((char*)a.c_str());
    for (auto& e : p.env) envp.push_back((char*)e.c_str());
    argv.push_back(nullptr); envp.push_back(nullptr);
    posix_spawnattr_t at; posix_spawn_file_actions_t fa; sigset_t def, none;
    if (posix_spawnattr_init(&at)) at = nullptr;
    if (posix_spawn_file_actions_init(&fa)) fa = nullptr;
    auto ok = [&](int e) { if (!rc) rc = e; };           // (a program started without its pipes would seem to have said nothing)
    if (!at || !fa) rc = ENOMEM;
    if (!rc) {
    sigfillset(&def); sigdelset(&def, SIGKILL); sigdelset(&def, SIGSTOP); sigemptyset(&none);
    ok(posix_spawnattr_setsigdefault(&at, &def)); ok(posix_spawnattr_setsigmask(&at, &none));
    ok(posix_spawnattr_setflags(&at, POSIX_SPAWN_CLOEXEC_DEFAULT | POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETSIGMASK));
    ok(in[0] >= 0 ? posix_spawn_file_actions_adddup2(&fa, in[0], 0) : posix_spawn_file_actions_addopen(&fa, 0, "/dev/null", O_RDONLY, 0));
    ok(posix_spawn_file_actions_adddup2(&fa, out[1], 1)); ok(posix_spawn_file_actions_adddup2(&fa, err[1], 2));
    if (!p.cwd.empty()) ok(posix_spawn_file_actions_addchdir(&fa, p.cwd.c_str()));
    }
    if (!rc) rc = posix_spawnp(&c->pid, argv[0], &fa, &at, argv.data(), p.env.empty() ? *_NSGetEnviron() : envp.data());
    if (at) posix_spawnattr_destroy(&at);
    if (fa) posix_spawn_file_actions_destroy(&fa);
  }
  shut(in[0]); shut(out[1]); shut(err[1]);
  c->argv = p.argv;
  kids.push_back(c);
  if (rc) {
    shut(in[1]); shut(out[0]); shut(err[0]);
    c->exited = true; c->res.not_found = rc == ENOENT; c->res.err = strerror(rc);
    post([c] { child_check(c); });
    return;
  }
  c->in = in[1]; c->out = out[0]; c->err = err[0]; c->input = p.in;
  if (!ctl(c, c->out, EVFILT_READ, EV_ADD) || !ctl(c, c->err, EVFILT_READ, EV_ADD) || (c->in >= 0 && !ctl(c, c->in, EVFILT_WRITE, EV_ADD))) {
    c->res.err = str("its pipes cannot be watched: ") + strerror(errno);         // over before it has done anything, and said so
    c->cut = true;                                         // (it may have ended by itself already)
    kill(c->pid, SIGKILL);
    shut(c->in); shut(c->out); shut(c->err);
  }
  on_exit(c->pid, [c](int st) {
    c->exited = true;
    c->res.rc = st == -1 ? -1 : WIFSIGNALED(st) ? -WTERMSIG(st) : WEXITSTATUS(st);
    child_check(c);
  });
  c->timer = after(p.timeout_s, [c] {
    c->res.timeout = true;
    if (!c->exited) kill(c->pid, SIGKILL);     // (not reaped yet: the pid is still this child's)
    child_check(c);
  }, 0);
}
size_t children() { return kids.size(); }
bool running(const char* word) {
  for (auto* c : kids) for (auto& a : c->argv) if (a == word) return true;
  return false;
}
}  // namespace loop
