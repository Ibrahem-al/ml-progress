// mlp-run: the waiting half of `mlp run`.
//
// `mlp run` (Python) checks its arguments, opens the session, the job and the lease request, and then replaces itself
// with this program (same pid, so its caller, the terminal and the coordinator's waiter_pid notice nothing). From there
// on this is a port of cmd_run in bin/mlp, line by line: claim the lease, start the command in its own session, tell the
// coordinator about it, heartbeats, signals, exit report, cleanup, exit code. A change to one belongs in the other.
//
// It exists for its size: about 0.9 MB instead of 17 MB + 1.8 MB of caffeinate, for every running and every queued job. Hence no
// malloc, no stdio, no threads, no frameworks: one kqueue loop and static buffers (pages nobody touches cost nothing).
//
// Everything it has to know comes through a pipe (see read_order), never through argv or the job's environment. SIGTERM,
// SIGINT and SIGHUP arrive blocked and are blocked again around the spawn: one that is sent just then is only late, never lost.
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <mach/mach.h>
#include <mach/mig_errors.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <servers/bootstrap.h>
#include <signal.h>
#include <spawn.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/event.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define PROTOCOL "1"        // of the pipe. bin/mlp asks `mlp-run --check 1` before it relies on this program.
#define MS 1000000ull
#define S (1000 * MS)
#define LEASE_POLL (2 * S)
#define LEASE_RECONNECT (30 * S)
#define HB_INTERVAL (20 * S)
#define GROUP_SETTLE (200 * MS)

typedef uint64_t ns;
extern char **environ;

static ns now(void) { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW); }     // time.monotonic(): stands still while the Mac sleeps

// ---- text -----------------------------------------------------------------------------------------------------------
struct text { char *p; size_t n, cap; };

static void addn(struct text *t, const char *s, size_t n) {
  if (n > t->cap - 1 - t->n) n = t->cap - 1 - t->n;
  memcpy(t->p + t->n, s, n);
  t->p[t->n += n] = 0;
}
static void add(struct text *t, const char *s) { addn(t, s, strlen(s)); }
static const char *num(long v) {        // (good until it has been called four times more)
  static char b[4][24];
  static int k;
  char *p = b[k = (k + 1) % 4] + 23;
  unsigned long u = v < 0 ? -(unsigned long)v : (unsigned long)v;
  do *--p = '0' + u % 10; while (u /= 10);
  if (v < 0) *--p = '-';
  return p;
}
static void put(int fd, const char *s, size_t n) {
  while (n) {
    ssize_t k = write(fd, s, n);
    if (k < 0 && errno == EINTR) continue;
    if (k < 0 && errno == EAGAIN) { usleep(1000); continue; }       // the caller made the terminal non-blocking
    if (k <= 0) return;
    s += k, n -= k;
  }
}
__attribute__((sentinel)) static void say(const char *first, ...) {     // one line on stderr, in one write
  static char line[4096];
  struct text t = {line, 0, sizeof line - 1};
  va_list a;
  va_start(a, first);
  for (const char *s = first; s; s = va_arg(a, const char *)) add(&t, s);
  va_end(a);
  line[t.n++] = '\n';
  put(2, line, t.n);
}

// ---- what `mlp run` hands over -----------------------------------------------------------------------------------------
static struct {
  const char *netloc, *port, *hosts, *prefix, *sid, *jid, *lid, *own_session, *claim, *status, *ignored, *blocked /* signals, as '@' + number */, *hb_body, *claim_body,
      *hb_ms, *python, *mlp;
} o;
static char **cmd;
static bool own_session;
static bool has_fd[3];            // stdin, stdout, stderr: were they open when we started

// ---- state of the job ------------------------------------------------------------------------------------------------
static const int SIGS[3] = {SIGHUP, SIGINT, SIGTERM};
static int kq;
static pid_t child;             // 0: not started yet. Also the id of its process group.
static bool dying;              // the kernel has announced its exit. That comes a moment before waitpid knows (1 in 2500 times one sees it).
static bool unwatched;          // the kernel could not be asked to announce it: looked at four times a second
static bool reaped;
static int rc;                  // as Python's returncode: -signal, or the exit status
static int wait_signal, forwarded_signal;
static bool finalized, still_live;
static const char *pending = "failed", *stage = "lease";
static char fatal[70000];       // what bin/mlp's main() would print about an exception, after the cleanup

static bool exited(void) {      // proc.poll() is not None
  if (reaped || !child) return reaped;
  int st;
  pid_t p;
  while ((p = waitpid(child, &st, WNOHANG)) < 0 && errno == EINTR);
  if (p == 0) return false;
  rc = p < 0 ? 0 : WIFSIGNALED(st) ? -WTERMSIG(st) : WEXITSTATUS(st);     // (p < 0: our parent ignores SIGCHLD, the status is lost)
  return reaped = true;
}

static void on_signal(int sig) {
  if (!child) {
    if (!wait_signal) wait_signal = sig;
    return;
  }
  forwarded_signal = sig;
  if (!exited() && killpg(child, sig) == 0) killpg(child, SIGCONT);
}

// The handler only notes the signal and rings the bell, a pipe the kqueue listens to: nothing can slip in between looking and waiting.
static int bell[2];
static volatile sig_atomic_t came[16];
static volatile unsigned n_came, n_taken;

static void on_arrival(int sig) {
  int e = errno;
  if (n_came - n_taken < 16) came[n_came % 16] = sig, n_came++;
  write(bell[1], "", 1);
  errno = e;
}

static void take_signals(void) { while (n_taken != n_came) { int sig = came[n_taken % 16]; n_taken++; on_signal(sig); } }

static void caller_mask(sigset_t *m) {
  sigemptyset(m);
  for (const char *p = o.blocked; *p; p++) sigaddset(m, *p - '@');
}
static void hold_signals(bool hold) {
  sigset_t m;
  caller_mask(&m);
  for (int i = 0; hold && i < 3; i++) sigaddset(&m, SIGS[i]);
  sigprocmask(SIG_SETMASK, &m, 0);
}

static bool group_alive(void) {         // _proc_or_group_alive
  if (!child) return false;
  if (!exited()) return true;
  if (child == getpid() || child == getpgrp()) return false;
  return killpg(child, 0) == 0 || errno == EPERM;
}

// ---- keeping the Mac awake ---------------------------------------------------------------------------------------------
// What `caffeinate -i` holds (PreventUserIdleSystemSleep), asked of powerd directly: the message is what IOKit's
// IOPMAssertionCreateWithProperties sends, without the 0.6 MB that IOKit and CoreFoundation add to a process. powerd drops
// it when this process is gone, however it ends. The format is private to macOS, so nothing but the exact answer counts:
// anything else means a caffeinate child.
static mach_port_t powerd;
static pid_t caffeinate;

static bool hold_assertion(void) {
  static const char props[] =
      "<?xml version=\"1.0\" encoding=\"UTF-8\"?><plist version=\"1.0\"><dict><key>AssertType</key><string>PreventUserIdleSystemSleep</string>"
      "<key>AssertName</key><string>mlp run: a job is running</string><key>AssertLevel</key><integer>255</integer></dict></plist>";
  union {
    struct { mach_msg_header_t h; mach_msg_body_t b; mach_msg_ool_descriptor_t d; NDR_record_t ndr; mach_msg_type_number_t n; } q;
    struct { mach_msg_header_t h; NDR_record_t ndr; kern_return_t mig; int id, no_app_sleep, intensity; kern_return_t ret; mach_msg_max_trailer_t t; } a;
  } m;
  memset(&m, 0, sizeof m);
  if (powerd) mach_port_deallocate(mach_task_self(), powerd), powerd = 0;
  if (bootstrap_look_up(bootstrap_port, "com.apple.PowerManagement.control", &powerd) != KERN_SUCCESS) return powerd = 0, false;
  m.q.h.msgh_bits = MACH_MSGH_BITS_COMPLEX | MACH_MSGH_BITS(MACH_MSG_TYPE_COPY_SEND, MACH_MSG_TYPE_MAKE_SEND_ONCE);
  m.q.h.msgh_remote_port = powerd;
  m.q.h.msgh_local_port = mig_get_reply_port();
  m.q.h.msgh_id = 73007;                // io_pm_assertion_create
  m.q.b.msgh_descriptor_count = 1;
  m.q.d.address = (void *)props;
  m.q.d.size = m.q.n = sizeof props - 1;
  m.q.d.copy = MACH_MSG_VIRTUAL_COPY;
  m.q.d.type = MACH_MSG_OOL_DESCRIPTOR;
  m.q.ndr = NDR_record;
  kern_return_t e = mach_msg(&m.q.h, MACH_SEND_MSG | MACH_SEND_TIMEOUT | MACH_RCV_MSG | MACH_RCV_TIMEOUT, sizeof m.q, sizeof m.a, m.q.h.msgh_local_port, 1000, 0);
  if (e) mig_dealloc_reply_port(m.q.h.msgh_local_port);        // a late answer must not be taken for the next one
  return !e && !(m.a.h.msgh_bits & MACH_MSGH_BITS_COMPLEX) && m.a.h.msgh_id == 73107 && m.a.h.msgh_size == 52 && !m.a.mig && !m.a.ret && m.a.id;
}

static void stay_awake(void) {
  if (hold_assertion()) return;
  if (powerd) mach_port_deallocate(mach_task_self(), powerd), powerd = 0;
  char *argv[] = {"/usr/bin/caffeinate", "-i", "-w", (char *)num(getpid()), 0};
  posix_spawn_file_actions_t fa = 0;
  posix_spawnattr_t at = 0;
  int bad = posix_spawn_file_actions_init(&fa) || posix_spawnattr_init(&at);
  for (int fd = 0; fd < 3; fd++) bad = bad || posix_spawn_file_actions_addopen(&fa, fd, "/dev/null", O_RDWR, 0);
  sigset_t none;
  sigemptyset(&none);
  bad = bad || posix_spawnattr_setsigmask(&at, &none) || posix_spawnattr_setflags(&at, POSIX_SPAWN_SETSID | POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_CLOEXEC_DEFAULT);
  if (bad || posix_spawn(&caffeinate, argv[0], &fa, &at, argv, environ)) caffeinate = 0;
  if (at) posix_spawnattr_destroy(&at);
  if (fa) posix_spawn_file_actions_destroy(&fa);
}

static void still_awake(void) {         // powerd was restarted: it has forgotten us
  mach_port_type_t t = 0;
  if (powerd && (mach_port_type(mach_task_self(), powerd, &t) || (t & MACH_PORT_TYPE_DEAD_NAME))) stay_awake();
}

// ---- HTTP ------------------------------------------------------------------------------------------------------------
// One request per connection, like urllib. The timeout is urllib's too: for each step, not for the whole request.
enum { OK, HTTP, NET, OTHER };          // 2xx; another status; Python's OSError / URLError; any other exception

struct conn {
  int fd;
  bool busy, sending, answer_begun, over;       // over: it is longer than what can be kept of it, so nobody can say what it says
  const char *host;                     // the next address to try
  ns limit, timeout;
  struct text out;
  size_t sent;
  char *in;
  size_t cap, len;                      // `in` holds the first `cap` bytes of the answer
  size_t head, body, want;              // sizes: of the head, of the body so far, of the body in all (SIZE_MAX: until the connection closes)
  bool chunked;
  enum { SIZE, PAD, EXTENSION, SIZE_END, DATA, DATA_CR, DATA_LF, BROKEN, LAST, TRAILER, LAST_LF, END } at;    // where in the chunks; from LAST on the empty one has been there
  size_t chunk, digits, got_len, got;   // what is still missing of this one; the digits of its size so far; `len` and `body` with the last one that was all there
  int code, result, err;                // err: errno, 0 with result NET: timed out, -1: closed without an answer
};
#define MOST ((size_t)64 << 20)         // of an answer
static char main_out[8192], main_in[65536], hb_out[8192], hb_in[4096];
static struct conn mainc = {.fd = -1, .out = {main_out, 0, sizeof main_out}, .in = main_in, .cap = sizeof main_in - 1};
static struct conn hbc = {.fd = -1, .out = {hb_out, 0, sizeof hb_out}, .in = hb_in, .cap = sizeof hb_in - 1};

static void ended(struct conn *c, int result, int err) {
  if (c->fd >= 0) close(c->fd);         // (also takes its events out of the kqueue)
  c->fd = -1, c->busy = false, c->result = result, c->err = err;
}

static int tell(int id, int filter, int flags, unsigned what, void *whom) {      // the kqueue is to announce this: 0, or -1
  struct kevent e;
  int r;
  EV_SET(&e, id, filter, flags, what, 0, whom);
  while ((r = kevent(kq, &e, 1, 0, 0, 0)) < 0 && errno == EINTR);
  return r;
}
static void watch(struct conn *c, int filter) {
  c->limit = now() + (tell(c->fd, filter, EV_ADD | EV_ONESHOT, 0, c) ? 0 : c->timeout);        // (nobody would tell: over at once instead of after its time)
}
static bool never_wait(int fd) {        // reading, writing and connecting return at once. One that would not is of no use: no signal could end it
  int r;
  while ((r = fcntl(fd, F_SETFL, O_NONBLOCK)) < 0 && errno == EINTR);
  return !r;
}

static void try_next(struct conn *c, int err) {         // socket.create_connection: every address in turn, the last error counts
  while (*c->host) {
    char ip[64];
    size_t n = strcspn(c->host, ",");
    bool fits = n < sizeof ip;
    if (fits) memcpy(ip, c->host, n), ip[n] = 0;
    c->host += n + (c->host[n] == ',');
    struct sockaddr_in a4 = {.sin_len = sizeof a4, .sin_family = AF_INET, .sin_port = htons(atoi(o.port))};
    struct sockaddr_in6 a6 = {.sin6_len = sizeof a6, .sin6_family = AF_INET6, .sin6_port = htons(atoi(o.port))};
    bool v4 = fits && inet_pton(AF_INET, ip, &a4.sin_addr) == 1;
    if (!v4 && !(fits && inet_pton(AF_INET6, ip, &a6.sin6_addr) == 1)) { err = EINVAL; continue; }
    if (c->fd >= 0) close(c->fd);
    if ((c->fd = socket(v4 ? AF_INET : AF_INET6, SOCK_STREAM, 0)) < 0) { err = errno; continue; }
    if (!never_wait(c->fd)) { err = errno; continue; }                    // (nothing we start gets it: POSIX_SPAWN_CLOEXEC_DEFAULT)
    if (connect(c->fd, v4 ? (struct sockaddr *)&a4 : (struct sockaddr *)&a6, v4 ? sizeof a4 : sizeof a6) == 0 || errno == EINPROGRESS || errno == EINTR) {
      watch(c, EVFILT_WRITE);
      return;
    }
    err = errno;
  }
  ended(c, NET, err);
}

static void begin(struct conn *c, const char *method, const char *a, const char *b, const char *tail, const char *body, ns timeout) {
  struct text *t = &c->out;
  if (c->cap >= sizeof main_in) free(c->in), c->in = main_in, c->cap = sizeof main_in - 1;             // (it had grown)
  t->n = 0;
  const char *part[] = {method, " ", o.prefix, a, b, tail, " HTTP/1.1\r\nAccept-Encoding: identity\r\n"};
  for (size_t i = 0; i < sizeof part / sizeof *part; i++) add(t, part[i]);
  if (body) add(t, "Content-Length: "), add(t, num(strlen(body))), add(t, "\r\n");
  add(t, "Host: "), add(t, o.netloc), add(t, "\r\nUser-Agent: mlp\r\n");
  if (body) add(t, "Content-Type: application/json\r\n");
  add(t, "Connection: close\r\n\r\n");
  if (body) add(t, body);
  c->busy = true, c->sending = false, c->answer_begun = c->over = c->chunked = false;
  c->sent = c->len = c->head = c->body = c->code = c->chunk = c->digits = c->got = 0;
  c->at = SIZE;
  c->host = o.hosts, c->timeout = timeout;
  try_next(c, EINVAL);
}

static void dechunk(struct conn *c, const char *p, size_t n) {          // the next bytes of a body in chunks: what they hold goes behind what is there
  while (n && c->at != BROKEN && c->at != END) {
    if (c->at == DATA) {
      size_t k = n < c->chunk ? n : c->chunk, room = c->cap - c->len, keep = k < room ? k : room;
      memmove(c->in + c->len, p, keep);
      c->len += keep, c->body += k, c->over |= keep < k;
      p += k, n -= k;
      if (!(c->chunk -= k)) c->at = DATA_CR, c->got_len = c->len, c->got = c->body;
      continue;
    }
    char b = *p++;
    n--;
    int digit = b >= '0' && b <= '9' ? b - '0' : (b | 32) >= 'a' && (b | 32) <= 'f' ? (b | 32) - 'a' + 10 : -1;
    switch (c->at) {
    case SIZE:
      if (digit >= 0 && c->chunk <= SIZE_MAX >> 5) { c->chunk = c->chunk * 16 + digit, c->digits++; break; }
      if (digit >= 0 || !c->digits) { c->at = BROKEN; break; }
      // fall through
    case PAD: c->at = b == '\r' ? SIZE_END : b == ';' ? EXTENSION : b == ' ' || b == '\t' ? PAD : BROKEN; break;
    case EXTENSION: if (b == '\r') c->at = SIZE_END; else if (b == '\n') c->at = BROKEN; break;
    case SIZE_END: c->at = b != '\n' ? BROKEN : c->chunk ? DATA : LAST; break;
    case DATA_CR: c->at = b == '\r' ? DATA_LF : BROKEN; break;
    case DATA_LF: c->at = b == '\n' ? SIZE : BROKEN, c->chunk = c->digits = 0; break;
    case LAST: c->at = b == '\r' ? LAST_LF : b == '\n' ? END : TRAILER; break;
    case TRAILER: if (b == '\n') c->at = LAST; break;
    case LAST_LF: c->at = b == '\n' ? END : TRAILER; break;
    default: break;
    }
  }
}

static bool header(const char *l, const char *end, const char *name, char *out, size_t cap) {      // the line `name` (with its colon): its value in small letters
  size_t n = strlen(name);
  if (strncasecmp(l, name, n)) return false;
  for (l += n; l < end && (*l == ' ' || *l == '\t'); l++);
  while (end > l && (end[-1] == ' ' || end[-1] == '\t')) end--;
  for (n = 0; l < end && n < cap - 1; l++) out[n++] = *l >= 'A' && *l <= 'Z' ? *l | 32 : *l;
  out[n] = 0;
  return true;
}

static void read_head(struct conn *c) {                 // once the blank line is there. As http.client reads it: of two equal ones the first counts
  c->in[c->len] = 0;
  char *end = strstr(c->in, "\r\n\r\n"), v[32], *e;
  if (!end) return;
  c->head = end + 4 - c->in;
  c->want = SIZE_MAX;
  if (!strncmp(c->in, "HTTP/1.", 7) && c->in[8] == ' ' && strspn(c->in + 9, "0123456789") == 3 && strchr(" \r", c->in[12])) c->code = atoi(c->in + 9);
  bool length = false, encoding = false;
  for (char *l = strstr(c->in, "\r\n") + 2, *n; l < end + 2; l = n + 2) {
    n = strstr(l, "\r\n");
    if (!length && header(l, n, "content-length:", v, sizeof v)) {
      length = true;
      size_t k = strtoul(v, &e, 10);
      if (*v >= '0' && *v <= '9' && !*e) c->want = k;
    }
    if (!encoding && header(l, n, "transfer-encoding:", v, sizeof v)) encoding = true, c->chunked = !strcmp(v, "chunked");
  }
  if (c->chunked) c->want = SIZE_MAX;
  if (c->code == 204 || c->code == 304) c->want = 0, c->chunked = false;
  size_t n = c->len - c->head;
  if (!c->chunked) { c->body = n; return; }
  c->len = c->got_len = c->head;
  dechunk(c, c->in + c->head, n);
}

static void answered(struct conn *c) {
  if (c->body > c->want && !c->over) c->len = c->head + (c->body = c->want);          // (what comes after it does not belong to it)
  bool whole = c->chunked ? c->at >= LAST : c->want == SIZE_MAX || c->body >= c->want;
  if (c->chunked && !whole) c->len = c->got_len, c->body = c->got;                    // (half a chunk does not count, as in http.client)
  c->in[c->len] = 0;
  ended(c, c->code < 200 || c->code >= 300 ? c->code ? HTTP : OTHER : whole ? OK : OTHER, 0);
}

static void grow(struct conn *c) {                      // a longer answer than any we know of: room for all of it, so that it can be judged like the others
  size_t cap = (c->cap + 1) * 4;
  char *p = c == &mainc && cap <= MOST ? malloc(cap) : 0;
  if (!p) return;
  memcpy(p, c->in, c->len);
  if (c->in != main_in) free(c->in);
  c->in = p, c->cap = cap - 1;
}

static void ready(struct conn *c) {                     // the kqueue says: go on
  if (!c->busy || c->fd < 0) return;
  if (!c->sending) {                                    // connected, or not
    int err = 0;
    socklen_t n = sizeof err;
    if (getsockopt(c->fd, SOL_SOCKET, SO_ERROR, &err, &n) < 0) err = errno;
    if (err) { try_next(c, err); return; }
    c->sending = true;
  }
  while (c->sent < c->out.n) {
    ssize_t n = write(c->fd, c->out.p + c->sent, c->out.n - c->sent);
    if (n < 0 && errno == EINTR) continue;
    if (n < 0 && errno == EAGAIN) { watch(c, EVFILT_WRITE); return; }
    if (n < 0) { ended(c, NET, errno); return; }
    c->sent += n;
  }
  c->answer_begun = true;
  for (;;) {
    char spill[1024];
    if (c->len == c->cap) grow(c);
    bool full = c->len == c->cap;
    char *to = full ? spill : c->in + c->len;
    ssize_t n = read(c->fd, to, full ? sizeof spill : c->cap - c->len);
    if (n < 0 && errno == EINTR) continue;
    if (n < 0 && errno == EAGAIN) { watch(c, EVFILT_READ); return; }
    if (n < 0) { ended(c, NET, errno); return; }
    if (n == 0) {
      if (!c->len) ended(c, NET, -1);
      else if (!c->head) ended(c, OTHER, 0);
      else answered(c);
      return;
    }
    if (c->head && c->chunked) dechunk(c, to, n);
    else {
      if (full) c->over = true; else c->len += n;
      if (c->head) c->body += n; else read_head(c);
      if (!c->head && (full || c->len > 1 << 16)) { ended(c, OTHER, 0); return; }             // (a head without an end is no answer)
    }
    if (c->head && (c->chunked ? c->at == END || c->at == BROKEN : c->body >= c->want)) { answered(c); return; }
  }
}

// ---- the loop --------------------------------------------------------------------------------------------------------
static ns hb_at;                // when the next heartbeat is due; 0: none any more

static void hb_tick(ns t) {
  if (hb_at && !hbc.busy && t >= hb_at) {
    still_awake();
    begin(&hbc, "POST", "/sessions/", o.sid, "/heartbeat", o.hb_body, 5 * S);
    hb_at = t + HB_INTERVAL;    // (counted again from its end, below)
  }
}

static void pump(ns until) {    // wait for something to happen, at most until then (0: as long as it takes)
  struct kevent ev[8];
  ns t = now(), next = until;
  hb_tick(t);
  if (hb_at && !hbc.busy && (!next || hb_at < next)) next = hb_at;
  if (hbc.busy && (!next || hbc.limit < next)) next = hbc.limit;
  if (mainc.busy && (!next || mainc.limit < next)) next = mainc.limit;
  ns look = dying ? 5 * MS : unwatched ? 250 * MS : 0;
  if (look && !reaped && (!next || t + look < next)) next = t + look;
  ns left = next > t ? next - t : 0;
  struct timespec ts = {left / S, left % S};
  bool hb_was_busy = hbc.busy;
  int n = kevent(kq, 0, 0, ev, 8, next ? &ts : 0);
  for (int i = 0; i < n; i++) {
    if (ev[i].filter == EVFILT_PROC) dying = true;
    else if (ev[i].udata) ready(ev[i].udata);
    else if (ev[i].filter == EVFILT_READ) while (read(bell[0], (char[64]){0}, 64) > 0);
  }
  take_signals();
  t = now();
  struct conn *cs[2] = {&mainc, &hbc};
  for (int i = 0; i < 2; i++) {
    if (cs[i]->busy && t >= cs[i]->limit) {
      if (cs[i]->sending) ended(cs[i], NET, 0); else try_next(cs[i], 0);
    }
  }
  if (hb_at && hb_was_busy && !hbc.busy) hb_at = t + HB_INTERVAL;
}

static void nap(ns d) { for (ns end = now() + d; now() < end;) pump(end); }

// ---- JSON: is it valid, and one key of the outer object -------------------------------------------------------------------
static const char *ws(const char *p) { while (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r') p++; return p; }

static const char *jstr(const char *p) {                // behind the closing quote, or NULL
  if (*p != '"') return 0;
  for (p++; *p != '"'; p++) {
    if ((unsigned char)*p < 0x20) return 0;
    if (*p != '\\') continue;
    if (*++p == 'u') { for (int i = 0; i < 4; i++) if (!strchr("0123456789abcdefABCDEF", *++p) || !*p) return 0; }
    else if (!*p || !strchr("\"\\/bfnrt", *p)) return 0;
  }
  return p + 1;
}
static const char *digits(const char *p) { const char *q = p; while (*p >= '0' && *p <= '9') p++; return p == q ? 0 : p; }

static const char *jval(const char *p, int depth) {     // `p` is at the value; behind it, or NULL
  static const char *const words[] = {"true", "false", "null", "NaN", "Infinity", "-Infinity"};
  if (*p == '"') return jstr(p);
  for (int i = 0; i < 6; i++) if (!strncmp(p, words[i], strlen(words[i]))) return p + strlen(words[i]);
  if (*p == '{' || *p == '[') {
    char close = *p == '{' ? '}' : ']';
    if (depth > 200) return 0;
    if (*(p = ws(p + 1)) == close) return p + 1;
    for (;;) {
      if (close == '}') {
        if (!(p = jstr(p)) || *(p = ws(p)) != ':') return 0;
        p = ws(p + 1);
      }
      if (!(p = jval(p, depth + 1))) return 0;
      p = ws(p);
      if (*p == close) return p + 1;
      if (*p != ',') return 0;
      p = ws(p + 1);
    }
  }
  if (*p == '-') p++;
  if (!(p = *p == '0' ? p + 1 : digits(p))) return 0;
  if (*p == '.' && !(p = digits(p + 1))) return 0;
  if (*p == 'e' || *p == 'E') { p++; if (*p == '+' || *p == '-') p++; p = digits(p); }
  return p;
}

static void plain(const char *p, const char *end, char *out, size_t cap) {      // what a string says, given without its quotes (\u....: only ASCII, else a ?)
  static const char from[] = "bfnrt", to[] = "\b\f\n\r\t";
  size_t n = 0;
  for (; p < end && n < cap - 1; p++) {
    char c = *p;
    if (c == '\\' && *++p == 'u') {
      unsigned long u = strtoul((char[5]){p[1], p[2], p[3], p[4]}, 0, 16);
      c = u && u < 128 ? (char)u : '?', p += 4;
    } else if (c == '\\') {
      const char *i = strchr(from, *p);
      c = i ? to[i - from] : *p;
    }
    out[n++] = c;
  }
  out[n] = 0;
}

enum { NOTHING, BARE, TEXT };
static int jget(const char *p, const char *key, char *out, size_t cap) {       // the text of outer[key]: BARE (true, 3, {..}), or TEXT: a string, without its quotes
  int found = NOTHING;
  if (*(p = ws(p)) != '{') return NOTHING;
  p = ws(p + 1);
  while (*p == '"') {
    const char *k = p + 1, *ke = jstr(p) - 1, *v = ws(ws(ke + 1) + 1), *ve = jval(v, 1);
    char name[32];
    plain(k, ke, name, sizeof name);
    if (!strcmp(name, key)) {                           // (of two the last counts, as in Python)
      bool q = *v == '"';
      size_t n = ve - v;
      if (q) plain(v + 1, ve - 1, out, cap); else n = n < cap ? n : cap - 1, memcpy(out, v, n), out[n] = 0;
      found = q ? TEXT : BARE;
    }
    p = ws(ve);
    if (*p == ',') p = ws(p + 1);
  }
  return found;
}

// ---- requests ----------------------------------------------------------------------------------------------------------
static bool bad_json;           // the answer was 2xx, but json.loads would raise ValueError

static int call(const char *method, const char *a, const char *b, const char *tail, const char *body, ns timeout) {
  begin(&mainc, method, a, b, tail, body, timeout);
  while (mainc.busy) pump(0);
  bad_json = mainc.result == OK && mainc.over;
  if (mainc.result == OK && !mainc.over) {
    const char *p = ws(mainc.in + mainc.head), *end = mainc.in + mainc.head + mainc.body;
    if (p != end && (!(p = jval(p, 0)) || ws(p) != end)) bad_json = true;
  }
  return mainc.result;
}

static void keep_failure(void) {        // the text of the exception, for the last line of all
  struct text t = {fatal, 0, sizeof fatal};
  struct conn *c = &mainc;
  add(&t, "mlp: ");
  if (c->result == HTTP) {
    add(&t, "HTTP "), add(&t, num(c->code)), add(&t, ": "), addn(&t, c->in + c->head, c->len - c->head < c->body ? c->len - c->head : c->body);
  } else if (c->result == NET) {
    if (!c->answer_begun) add(&t, "<urlopen error ");
    if (c->err > 0) add(&t, "[Errno "), add(&t, num(c->err)), add(&t, "] "), add(&t, strerror(c->err));
    else add(&t, c->err ? "Remote end closed connection without response" : "timed out");
    if (!c->answer_begun) add(&t, ">");
  } else if (c->result == OTHER && c->head && c->code) {
    add(&t, "IncompleteRead("), add(&t, num(c->body)), add(&t, " bytes read");
    if (c->want != SIZE_MAX) add(&t, ", "), add(&t, num(c->want - c->body)), add(&t, " more expected");
    add(&t, ")");
  } else if (c->result == OTHER) {
    addn(&t, c->in, strcspn(c->in, "\n")), add(&t, "\n");
  } else {
    add(&t, "Expecting value: line 1 column 1 (char 0)");
  }
  add(&t, "\n");
}

static int exit_code(void) { return rc < 0 ? 128 - rc : rc; }

static void finalize(const char *end_reason) {
  static char body[512];
  struct text t = {body, 0, sizeof body};
  add(&t, "{\"state\": \"finished\", \"exited\": true, \"wrapper\": true, \"end_reason\": \""), add(&t, end_reason), add(&t, "\"");
  if (child) {
    add(&t, ", \"child_pid\": "), add(&t, num(child));
    if (reaped) add(&t, ", \"exit_code\": "), add(&t, num(exit_code()));
  } else if (!strcmp(end_reason, "failed")) {
    add(&t, ", \"failure_stage\": \""), add(&t, stage), add(&t, "\"");
  }
  add(&t, "}");
  finalized = true;
  static const int delays[] = {0, 250, 750, 1500};      // a launchd restart can briefly interrupt a successful exit report
  for (int i = 0; i < 4; i++) {
    if (delays[i]) nap(delays[i] * MS);
    int r = call("POST", "/jobs/", o.jid, "/state", body, 3 * S);
    if (r == OK && !bad_json) return;
    if (r == HTTP && mainc.code < 500) break;
  }
  say("mlp run: could not confirm the exit of ", o.jid, " with the coordinator", NULL);
}

_Noreturn static void finish(int code) {                // the `finally:` of cmd_run, and the exit
  take_signals();
  hb_at = 0;
  for (int i = 0; i < 3; i++) signal(SIGS[i], strchr(o.ignored, '@' + SIGS[i]) ? SIG_IGN : SIG_DFL);
  if (caffeinate && waitpid(caffeinate, 0, WNOHANG) == 0) kill(caffeinate, SIGTERM);
  if (child) still_live = still_live || group_alive();
  if (!still_live) {
    if (!finalized) finalize(pending);
    if (*o.lid) call("DELETE", "/leases/", o.lid, "", 0, 10 * S);
    if (own_session) call("DELETE", "/sessions/", o.sid, "", 0, 10 * S);
  }
  put(2, fatal, strlen(fatal));
  _exit(code & 255);
}

static void stop_if_signalled(const char *when) {
  take_signals();
  if (!wait_signal) return;
  pending = wait_signal == SIGINT ? "cancelled" : "stopped";
  say("mlp run: interrupted ", when, " (signal ", num(wait_signal), ")", NULL);
  finish(128 + wait_signal);
}

// ---- the lease -------------------------------------------------------------------------------------------------------
static void say_refused(void) {         // the reason goes through bin/mlp's own scrubbing of secrets and paths: this is rare enough for a Python
  static char reason[2048];
  hold_signals(true);
  size_t n = 0;
  int in[2] = {-1, -1}, out[2] = {-1, -1}, st = 1;
  if (pipe(in) == 0 && pipe(out) == 0) {
    posix_spawn_file_actions_t fa = 0;
    posix_spawnattr_t at = 0;
    char *argv[] = {(char *)o.python, (char *)o.mlp, "_refused", 0};
    pid_t p;
    // (started without its pipes it would wait for the terminal, and with our end of its input for itself: nothing could interrupt that)
    int e = posix_spawn_file_actions_init(&fa) || posix_spawnattr_init(&at) || posix_spawnattr_setflags(&at, POSIX_SPAWN_CLOEXEC_DEFAULT) ||
            posix_spawn_file_actions_adddup2(&fa, in[0], 0) || posix_spawn_file_actions_adddup2(&fa, out[1], 1) ||
            posix_spawn_file_actions_addopen(&fa, 2, "/dev/null", O_WRONLY, 0) || posix_spawn(&p, o.python, &fa, &at, argv, environ);
    if (at) posix_spawnattr_destroy(&at);
    if (fa) posix_spawn_file_actions_destroy(&fa);
    close(in[0]), close(out[1]);
    if (!e) {
      put(in[1], mainc.in + mainc.head, strlen(mainc.in + mainc.head));
      close(in[1]);
      for (;;) {                        // to its end, also what no longer fits: it could not finish otherwise
        char spill[1024];
        bool full = n == sizeof reason - 1;
        ssize_t k = full ? read(out[0], spill, sizeof spill) : read(out[0], reason + n, sizeof reason - 1 - n);
        if (!k || (k < 0 && errno != EINTR)) break;
        if (k > 0 && !full) n += k;
      }
      while (waitpid(p, &st, 0) < 0 && errno == EINTR);
    } else close(in[1]);
    close(out[0]);
  } else for (int i = 0; i < 2; i++) if (in[i] >= 0) close(in[i]);
  hold_signals(false);
  while (n && reason[n - 1] == '\n') n--;
  reason[n] = 0;
  say("mlp run: lease refused: ", st ? "unknown" : reason, NULL);
}

static void claim_lease(void) {
  char status[64], claimed[16];
  ns disconnected = 0;
  bool queued = !strcmp(o.status, "queued");
  for (;;) {
    stop_if_signalled("while waiting for lease");
    if (queued || disconnected) for (ns end = now() + LEASE_POLL; now() < end && !wait_signal;) pump(end);
    stop_if_signalled("while waiting for lease");
    int r = call("POST", "/leases/", o.lid, "/claim", o.claim_body, 5 * S);
    if (r == NET || (r == HTTP && mainc.code >= 500)) {
      if (!disconnected) disconnected = now();
      if (now() - disconnected <= LEASE_RECONNECT) continue;    // keep the original place in line through short coordinator restarts
    }
    if (r != OK || bad_json) { keep_failure(); finish(1); }
    disconnected = 0;
    const char *body = mainc.in + mainc.head;
    if (!strncmp(ws(body), "null", 4)) {
      say("mlp run: queued lease disappeared", NULL);
      pending = "cancelled";
      finish(1);
    }
    if (!jget(body, "status", status, sizeof status) || !strcmp(status, "null")) strcpy(status, "None");
    if (!strcmp(status, "granted")) {
      if (jget(body, "claimed", claimed, sizeof claimed) == BARE && !strcmp(claimed, "true")) return;      // (true, not "true")
      say("mlp run: the coordinator did not confirm the grant", NULL);
      finish(1);
    }
    if (!strcmp(status, "refused")) {
      stage = "refused";
      say_refused();
      o.lid = "";
      finish(1);
    }
    if (!strcmp(status, "released") || !strcmp(status, "cancelled") || !strcmp(status, "expired")) {
      say("mlp run: queued lease ", status, NULL);
      o.lid = "";
      pending = "cancelled";
      finish(1);
    }
    if (strcmp(status, "queued")) {
      say("mlp run: lease not granted (status=", status, ")", NULL);
      finish(1);
    }
    queued = true;
  }
}

// ---- the command -----------------------------------------------------------------------------------------------------
static int launch(void) {               // subprocess.Popen(cmd, start_new_session=True): 0 or the errno of the exec
  posix_spawn_file_actions_t fa;
  posix_spawnattr_t at;
  if (posix_spawn_file_actions_init(&fa)) return ENOMEM;
  if (posix_spawnattr_init(&at)) { posix_spawn_file_actions_destroy(&fa); return ENOMEM; }
  int err = 0, first = 0;               // the first error that is not "not there" counts, else the last one
  for (int fd = 0; fd < 3 && !err; fd++) if (has_fd[fd]) err = posix_spawn_file_actions_addinherit_np(&fa, fd);
  sigset_t mask, dfl;
  caller_mask(&mask);
  sigemptyset(&dfl);
  sigaddset(&dfl, SIGPIPE), sigaddset(&dfl, SIGXFSZ);           // what Python resets, and the three we handle
  for (int i = 0; i < 3; i++) sigaddset(&dfl, SIGS[i]);
  if (!err) err = posix_spawnattr_setsigmask(&at, &mask);
  if (!err) err = posix_spawnattr_setsigdefault(&at, &dfl);
  if (!err) err = posix_spawnattr_setflags(&at, POSIX_SPAWN_SETSID | POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_CLOEXEC_DEFAULT);
  pid_t p = 0;
  if (err) {                            // (without them the command would run, but not as asked: no output, no process group of its own)
  } else if (strchr(cmd[0], '/')) {
    first = posix_spawn(&p, cmd[0], &fa, &at, cmd, environ);
  } else {
    const char *dir = getenv("PATH");
    if (!dir) dir = "/bin:/usr/bin";
    for (;; dir++) {
      static char path[PATH_MAX + 1];
      struct text t = {path, 0, sizeof path};
      size_t n = strcspn(dir, ":");
      addn(&t, dir, n);
      if (n && dir[n - 1] != '/') add(&t, "/");
      add(&t, cmd[0]);
      err = t.n >= PATH_MAX ? ENAMETOOLONG : posix_spawn(&p, path, &fa, &at, cmd, environ);
      if (!err) { first = 0; break; }
      if (err != ENOENT && err != ENOTDIR && !first) first = err;
      dir += n;
      if (!*dir) break;
    }
  }
  posix_spawnattr_destroy(&at);
  posix_spawn_file_actions_destroy(&fa);
  if (first || err) return first ? first : err;
  child = p;
  if (tell(child, EVFILT_PROC, EV_ADD, NOTE_EXIT, 0)) *(errno == ESRCH ? &dying : &unwatched) = true;             // (ESRCH: gone already)
  return 0;
}

static void register_worker(void) {
  static char body[128];
  struct text t = {body, 0, sizeof body};
  add(&t, "{\"pid\": "), add(&t, num(child)), add(&t, ", \"self_pid\": true, \"self_pgid\": true, \"wrapper\": true}");
  // Spawning happens once. Only the attachment is retried through a coordinator restart, and it never resets a training step to zero.
  static const int delays[] = {0, 200, 500, 1000, 2000, 4000};
  for (int i = 0; i < 6; i++) {
    if (delays[i]) {
      if (exited()) return;
      nap(delays[i] * MS);
      if (exited()) return;
    }
    int r = call("POST", "/jobs/", o.jid, "/progress", body, 3 * S);
    if (r == OK && !bad_json) return;
    if (r == HTTP && mainc.code < 500) break;
    if (r == OTHER) { keep_failure(); finish(1); }
  }
  if (!exited()) say("mlp run: could not confirm the worker for ", o.jid, ". Its lease stays active until exit.", NULL);
}

static const char *end_reason(void) {
  int sig = rc < 0 ? -rc : rc - 128;
  if (rc == 0) return "done";
  if (rc < 0) return sig == SIGINT ? "cancelled" : sig == SIGTERM || sig == SIGHUP || sig == SIGKILL ? "stopped" : "failed";
  if (sig == SIGINT && forwarded_signal == SIGINT) return "cancelled";
  if ((sig == SIGTERM || sig == SIGHUP) && (forwarded_signal == SIGTERM || forwarded_signal == SIGHUP)) return "stopped";
  return "failed";
}

// ---- start -----------------------------------------------------------------------------------------------------------
static bool read_order(void) {          // NUL-terminated strings: the fields of `o` in their order, then the command
  static char buf[70000];
  static char *args[33000];
  size_t n = 0, fields = sizeof o / sizeof(char *), k = 0;
  // Our own variables come first in the environment, MLP_RUN_FD last of them; what follows is the job's environment.
  char **e = environ;
  while (*e && strncmp(*e, "MLP_RUN_FD=", 11)) e++;
  if (!*e) return false;
  int fd = atoi(*e + 11);
  environ = e + 1;
  for (ssize_t r; (r = read(fd, buf + n, sizeof buf - 1 - n)) != 0; n += r) if (r < 0) { if (errno != EINTR) return false; r = 0; }
  close(fd);
  for (char *p = buf; p < buf + n; p += strlen(p) + 1, k++) {
    if (k < fields) ((const char **)&o)[k] = p; else if (k - fields < 32999) args[k - fields] = p; else return false;
  }
  cmd = args;
  own_session = k > fields && !strcmp(o.own_session, "1");
  return k > fields;
}

// The start needs a few descriptors: without them it could neither wait nor hear a signal. bin/mlp has seen that this process may have them, so it is the whole
// Mac that has none just now. A moment later there are some, or it ends; nothing runs yet, so a signal simply ends it too.
static void none_free(void) {
  static int times;
  const char *why = strerror(errno);
  if (++times > 50) { say("mlp run: ", why, ". The command did not start.", NULL); _exit(1); }
  hold_signals(false);
  usleep(200000);
  hold_signals(true);
}

int main(int argc, char **argv) {
  if (argc == 3 && !strcmp(argv[1], "--check")) return strcmp(argv[2], PROTOCOL) != 0;
  if (!read_order()) {
    say("mlp-run: this is the waiting part of `mlp run`, which starts it by itself", NULL);
    return 2;
  }
  // A closed one stays closed for the command, but its number must not go to one of our own files.
  for (int fd = 0; fd < 3; fd++) {
    while (!(has_fd[fd] = fcntl(fd, F_GETFD) >= 0) && errno != EBADF) if (errno != EINTR) none_free();      // (only EBADF says that it is closed)
    while (!has_fd[fd] && open("/dev/null", O_RDWR | O_CLOEXEC) < 0) if (errno != EINTR) none_free();
  }
  signal(SIGPIPE, SIG_IGN);
  while ((kq = kqueue()) < 0) none_free();
  while (pipe(bell)) none_free();
  for (int i = 0; i < 2; i++) while (!never_wait(bell[i])) none_free();
  while (tell(bell[0], EVFILT_READ, EV_ADD, 0, 0)) none_free();
  struct sigaction sa = {.sa_handler = on_arrival, .sa_flags = SA_RESTART};
  for (int i = 0; i < 3; i++) sigaddset(&sa.sa_mask, SIGS[i]);
  for (int i = 0; i < 3; i++) sigaction(SIGS[i], &sa, 0);
  hold_signals(false);
  hb_at = now() + strtoul(o.hb_ms, 0, 10) * MS;

  if (!strcmp(o.claim, "1")) claim_lease();
  stop_if_signalled("before starting command");
  stage = "spawn";
  hold_signals(true);
  int err = launch();
  if (!err) stay_awake();
  hold_signals(false);
  if (err) {
    say("mlp run: failed to start command: ", strerror(err), NULL);
    if (err == ENOENT) stage = "missing", finish(127);
    if (err == EACCES || err == EPERM) stage = "permission", finish(126);
    finish(1);
  }
  take_signals();
  register_worker();

  while (!exited()) pump(0);
  for (ns end = now() + GROUP_SETTLE; (still_live = group_alive()) && now() < end;) nap(20 * MS);
  if (still_live) {
    say("mlp run: child process group is still alive; leaving job and lease active", NULL);
    finish(exit_code());
  }
  pending = end_reason();
  finalize(pending);
  finish(exit_code());
}
