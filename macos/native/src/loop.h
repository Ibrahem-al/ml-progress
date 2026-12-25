// Single-threaded kqueue event loop, HTTP server types, child processes. Implemented in loop.cpp / http.cpp.
// Everything in this program runs on this one thread: no locks anywhere, and nothing may block for more than
// a few milliseconds (Python's worker threads become spawn() callbacks or timers).
#pragma once
#include "v.h"
#include <memory>
struct kevent64_s;

namespace loop {
using Fn = std::function<void()>;
// One-shot timer (monotonic clock: it stands still while the Mac sleeps), -> id (never 0). `leeway`: how many seconds later it
// may run so that several timers share one wake-up; default 0 below 1.5 s, 5 % up to 30 s, 10 % (at most 10 s) above.
// Give 0 where the exact time matters (freeze/continue slices).
uint64_t after(double seconds, Fn f, double leeway = -1);
void cancel(uint64_t id);                          // unknown, finished or 0: nothing happens
void post(Fn f);                                   // run on the next turn of the loop
struct Proc { std::vector<str> argv; str in; str cwd; std::vector<str> env /* "K=V", empty = inherit */; double timeout_s = 10; size_t max_out = 8 << 20; };
struct Out { int rc = -1; bool timeout = false, not_found = false, more = false; str out, err; };     // more: it said more than max_out, the end of it is missing
                                                                                                   // rc -1: also when not all it said could be read, whatever it ended with
void spawn(const Proc& p, std::function<void(Out)> done);      // subprocess.run in the background (own reaping, SIGKILL at the timeout)
void on_exit(int pid, std::function<void(int status)> f);      // waitpid for a child this program started itself (raw wait status)
str error_text();                                  // inside a catch block: the message of whatever was thrown
size_t children();                                 // spawn()s that have not finished yet
bool running(const char* word);                    // one of them has this among its arguments
int run();                                         // until stop()
void stop();

// For http.cpp / sys.cpp / main.cpp: anything a kqueue can watch. Embed a Source; `fn` gets its events. bury() at the end:
// no more events are delivered, `del` runs once the current batch of events is through.
struct Source { void (*fn)(Source* self, const kevent64_s& e); bool dead = false; };
bool ctl(Source* s, uint64_t ident, int16_t filter, uint16_t flags, uint32_t fflags = 0, int64_t data = 0);   // one change; false: errno
void bury(Source* s, void (*del)(Source*));
}  // namespace loop

// ------------------------------------------------------------------ HTTP
struct Req {
  str method, path;                                // path decoded, without the query
  std::vector<std::pair<str, str>> headers;        // names lowercased
  std::vector<std::pair<str, str>> query;
  str raw;                                         // the body as received (chunked bodies decoded)
  bool over = false;                               // the body was larger than 2 MB: it was thrown away, answer 413
  const str* header(const char* name) const;
  const str* q(const char* name) const;            // query parameter or nullptr
};
struct Conn;                                       // one client connection
// An answer in progress. Copyable handle; sending after the client has gone, or a second time, is a no-op. A handle that is dropped
// without an answer gives a 500. Every answer gets the three SECURITY_HEADERS of app.py here (unless `extra_headers` brings them).
struct Res {
  std::shared_ptr<Conn> c;
  void json(const V& v, int status = 200) const;                       // jresp()
  void text(const str& s, int status = 200, const char* type = "text/plain; charset=utf-8") const;
  void body(str&& s, const char* type, int status = 200, const str& extra_headers = "") const;    // extra: "K: v\r\n"
  // Streamed answer with constant memory: `more(out)` appends the next piece (aim for ~32 KB) and returns false after the
  // last one. It is called again only when the socket has taken what it was given. Sent chunked.
  void stream(const char* type, std::function<bool(str& out)> more, const str& extra_headers = "") const;
  // Server-sent events: headers go out, then send() whenever there is something; on_close runs (once, on a later turn of the loop,
  // never from inside send()) when the client has gone or was cut off, not after end().
  void sse(std::function<void()> on_close) const;
  void send(const str& bytes) const;
  void send(std::shared_ptr<const str> bytes) const;                   // the same bytes to many clients: not copied per client
  void pull(std::function<bool(str& out)> more) const;                 // SSE: one long message in pieces, like stream() (what is sent meanwhile follows it)
  size_t queued() const;                           // bytes not yet taken by the socket (slow client?)
  bool alive() const;
  void end() const;
};
// Limits of the server: 64 KB of headers, 2 MB of body (over: see above), 30 s idle, 60 s without the client taking anything,
// 16 MB queued on one SSE client when another message is sent to it (it is cut off then and reconnects).
void utf8_fix(str& s);                                   // what is not UTF-8 becomes U+FFFD
namespace http {
bool serve(int fd);                                // accept on this listening socket
void accepting(bool on);                           // off: connections wait in the kernel (nothing is lost)
bool waiting();                                    // is a connection waiting to be accepted?
size_t connections();
void drain(loop::Fn empty);                        // stop accepting for good, close idle connections, the others after their answer
}  // namespace http
