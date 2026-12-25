// HTTP/1.1 server for local clients. One Peer per socket, one Conn per request/answer. See loop.h.
// Input is read only when it is wanted (between requests), output is produced only as fast as the client takes it.
#include "app.h"
#include "core.h"
#include "loop.h"
#include <cerrno>
#include <cstring>
#include <ctime>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/event.h>
#include <sys/socket.h>
#include <sys/uio.h>
#include <unistd.h>

static constexpr size_t MAX_HEAD = 64 << 10, MAX_BODY = 2 << 20, MAX_DRAIN = 16 * MAX_BODY, MAX_QUEUED = 16 << 20;
static constexpr size_t MAX_PEERS = 200;                 // (launchd gives a process 256 descriptors)
static constexpr double IDLE_S = 30, STALL_S = 60, LINGER_S = 2;
static constexpr int TURN = 32;                          // reads, requests or pieces before the other connections get their turn

struct Peer;
struct Conn {
  Peer* p;                                               // null: answered, or the client has gone
  bool started = false, sse = false;
  std::function<void()> on_close;
  ~Conn();
};
struct Item { str own; std::shared_ptr<const str> shared; size_t off = 0; std::function<bool(str&)> gen;
  const str& s() const { return shared ? *shared : own; } };
struct Peer : loop::Source {
  enum State : uint8_t { HEAD, BODY, CHUNK, CHUNK_DATA, CHUNK_END, TRAILER } st = HEAD;
  int fd;
  bool readable = false;                                 // the socket may have input that was not read yet (its event is edge-triggered)
  bool fin = false;                                      // ...and after it the end: the client has closed its side
  bool closing = false;                                  // no further request on this connection
  bool reject = false;                                   // input is left unread: shut down in two steps, or the client loses the answer
  bool lingering = false, ending = false, chunked = false, http10 = false, is_head = false, pumping = false, flushing = false;
  size_t index, need = 0, seen = 0, scanned = 0, queued = 0;
  double deadline = 0;                                   // 0: none (the app is working on the answer, or an SSE client with nothing to send)
  Conn* cur = nullptr;                                   // the answer in progress
  std::shared_ptr<Conn> hold;                            // ...kept alive here once it streams
  std::shared_ptr<Req> req;
  str in;
  std::vector<Item> q;
};
struct Listener : loop::Source { int fd; };

static std::vector<Peer*> peers;
static std::vector<Listener*> listeners;
static bool on = true, full = false, draining = false;
static loop::Fn on_empty;
static uint64_t sweeper = 0;
static double sweep_at = 0;

static double mono_s() { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW) * 1e-9; }
static void accepting_now(bool yes) {
  bool ok = true;
  for (auto* l : listeners) ok &= loop::ctl(l, l->fd, EVFILT_READ, EV_ADD | (yes ? EV_ENABLE : EV_DISABLE));
  if (!ok) loop::after(0.25, [] { accepting_now(on && !full && !draining); });      // (or nobody would be let in any more)
}

static void drop(Peer* p) {                              // the socket is done with
  if (p->dead) return;
  close(p->fd);
  loop::bury(p, [](loop::Source* s) { delete (Peer*)s; });
  if (p->cur) {
    p->cur->p = nullptr;
    if (p->cur->on_close) loop::post(std::move(p->cur->on_close));
    p->cur->on_close = nullptr;
  }
  p->cur = nullptr;
  peers[p->index] = peers.back(); peers[p->index]->index = p->index; peers.pop_back();
  auto q = std::move(p->q); p->q.clear(); p->queued = 0;
  auto h = std::move(p->hold);
  if (full && !draining) { full = false; if (on) accepting_now(true); }
  if (draining && peers.empty() && on_empty) loop::post(std::move(on_empty));
}
static void sweep() {
  sweeper = 0;
  double t = mono_s(), next = 0;
  for (size_t i = peers.size(); i-- > 0;) if (i < peers.size()) {
    Peer* p = peers[i];
    if (!p->deadline) continue;
    if (p->deadline <= t) drop(p); else next = next ? std::min(next, p->deadline) : p->deadline;
  }
  if (next) { sweep_at = next; sweeper = loop::after(next - t, sweep); }
}
static void limit(Peer* p, double s) {
  p->deadline = mono_s() + s;
  if (sweeper && sweep_at <= p->deadline) return;        // it looks at every deadline when it runs
  loop::cancel(sweeper);
  sweep_at = p->deadline;
  sweeper = loop::after(s, sweep);
}
static void wake_writable(Peer* p, size_t room) {
  if (!loop::ctl(p, p->fd, EVFILT_WRITE, EV_ADD | EV_ONESHOT, NOTE_LOWAT, (int64_t)room)) limit(p, 0.25);       // cut off: the client sees it and comes back
}

// ------------------------------------------------------------------------------------------ output
static bool send_some(Peer* p) {                         // false: the socket is full, or gone
  iovec v[8]; int n = 0; size_t want = 0;
  for (auto& it : p->q) {
    if (it.gen || n == 8) break;
    v[n++] = {(void*)(it.s().data() + it.off), it.s().size() - it.off};
    want += v[n - 1].iov_len;
  }
  ssize_t w = want ? writev(p->fd, v, n) : 0;
  if (w < 0 && errno == EINTR) return true;
  if (w < 0 && errno != EAGAIN) { drop(p); return false; }
  size_t left = w < 0 ? 0 : (size_t)w, k = 0;
  if (left) p->deadline = 0;
  p->queued -= left;
  while (k < (size_t)n) {
    size_t has = p->q[k].s().size() - p->q[k].off;
    if (left < has) { p->q[k].off += left; break; }
    left -= has; k++;
  }
  p->q.erase(p->q.begin(), p->q.begin() + k);
  return k == (size_t)n;
}
static void produce(Peer* p) {                           // the next piece of a generator at the head of the queue
  auto gen = std::move(p->q.front().gen);
  str piece;
  size_t frame = p->chunked ? 10 : 0;
  piece.assign(frame, '0');
  bool more = false, failed = false;
  try { more = gen(piece); }
  catch (...) { failed = true; u::log("ERROR", "streaming: " + loop::error_text()); }
  if (p->dead) return;
  if (failed) { drop(p); return; }                       // the headers are out: a cut connection is the only way left to say so
  if (piece.size() > frame) {
    if (frame) { char h[11]; snprintf(h, sizeof h, "%08zx\r\n", piece.size() - frame); piece.replace(0, 10, h, 10); piece += "\r\n"; }
  } else piece.clear();
  if (more) p->q.front().gen = std::move(gen); else p->q.erase(p->q.begin());
  if (piece.empty()) return;
  p->queued += piece.size();
  Item it; it.own = std::move(piece);
  p->q.insert(p->q.begin(), std::move(it));
}
static void answered(Peer* p) {                          // the whole answer is with the kernel: ready for the next request
  if (p->cur) p->cur->p = nullptr;
  p->cur = nullptr; p->ending = false;
  auto h = std::move(p->hold);
  std::vector<Item>().swap(p->q);
  if (p->reject || ((p->closing || draining) && p->readable)) {
    shutdown(p->fd, SHUT_WR);
    p->lingering = true;
    limit(p, LINGER_S);
    if (p->readable) wake_writable(p, 1);
  } else if (p->closing || draining || full) drop(p);    // (full: others are waiting for its place)
  else {
    limit(p, IDLE_S);
    if (!p->pumping) wake_writable(p, 1);                // the next request is taken up on the next turn, never inside the app's own call
  }
}
static void flush(Peer* p) {
  if (p->flushing || p->dead) return;
  p->flushing = true;
  int n = 0;
  while (!p->dead && !p->q.empty()) {
    if (p->q.front().gen) {
      if (n++ >= TURN / 4) { limit(p, STALL_S); wake_writable(p, 1); break; }
      produce(p);
    } else if (!send_some(p)) {
      if (!p->dead) { if (!p->deadline) limit(p, STALL_S); wake_writable(p, 16384); }
      break;
    }
  }
  p->flushing = false;
  if (p->dead || !p->q.empty()) return;
  if (p->ending) answered(p); else if (p->cur) p->deadline = 0;
}
static void put(Peer* p, str&& s) { p->queued += s.size(); p->q.emplace_back(); p->q.back().own = std::move(s); }

static const char* reason(int st) {
  switch (st) {
    case 200: return "OK"; case 206: return "Partial Content"; case 304: return "Not Modified"; case 307: return "Temporary Redirect";
    case 400: return "Bad Request"; case 403: return "Forbidden"; case 404: return "Not Found"; case 405: return "Method Not Allowed";
    case 409: return "Conflict"; case 410: return "Gone"; case 413: return "Content Too Large"; case 422: return "Unprocessable Content";
    case 431: return "Request Header Fields Too Large"; case 500: return "Internal Server Error"; case 502: return "Bad Gateway";
    case 503: return "Service Unavailable"; default: return "Status";
  }
}
static str head(Peer* p, int status, const char* type, const str& extra, int64_t length) {      // length < 0: streamed
  str h = "HTTP/1.1 " + std::to_string(status) + " " + reason(status) + "\r\n";
  h.reserve(h.size() + extra.size() + 320);
  if (type && *type) { h += "Content-Type: "; h += type; h += "\r\n"; }
  if (length < 0) { if (p->chunked) h += "Transfer-Encoding: chunked\r\n"; }
  else if (status != 304 && status != 204) h += "Content-Length: " + std::to_string(length) + "\r\n";
  if (!has_sub(extra, "X-Frame-Options:"))
    h += "X-Frame-Options: DENY\r\nContent-Security-Policy: frame-ancestors 'none'\r\nX-Content-Type-Options: nosniff\r\n";
  h += extra;
  if (p->closing || draining) h += "Connection: close\r\n";
  return h += "\r\n";
}
static Peer* begin(const std::shared_ptr<Conn>& c) {
  if (!c || !c->p || c->started) return nullptr;
  c->started = true;
  return c->p;
}
static void begin_stream(Peer* p, const std::shared_ptr<Conn>& c) {
  p->chunked = !p->http10;
  if (!p->chunked) p->closing = true;                    // HTTP/1.0: the end of the connection is the end of the answer
  p->hold = c;
}
static void answer(Peer* p, str&& s, const char* type, int status, const str& extra) {
  put(p, head(p, status, type, extra, (int64_t)s.size()));
  if (!p->is_head && !s.empty() && status != 304 && status != 204) put(p, std::move(s));
  p->ending = true;
  flush(p);
}
static void internal_error(Peer* p) { answer(p, "{\"error\":\"internal error (see logs/coordinator.log)\"}", "application/json", 500, ""); }
Conn::~Conn() {
  if (!p) return;
  p->cur = nullptr;                                      // (also while an answer in one piece is still on its way out)
  if (!started) internal_error(p);
}

void Res::body(str&& s, const char* type, int status, const str& extra) const { if (Peer* p = begin(c)) answer(p, std::move(s), type, status, extra); }
void Res::json(const V& v, int status) const { if (c && c->p && !c->started) { str s; dump_to(s, v); body(std::move(s), "application/json", status); } }
void Res::text(const str& s, int status, const char* type) const { body(str(s), type, status); }
void Res::stream(const char* type, std::function<bool(str&)> more, const str& extra) const {
  Peer* p = begin(c);
  if (!p) return;
  begin_stream(p, c);
  put(p, head(p, 200, type, extra, -1));
  p->ending = true;
  if (!p->is_head) {
    p->q.emplace_back(); p->q.back().gen = std::move(more);
    if (p->chunked) put(p, "0\r\n\r\n");
  }
  flush(p);
}
void Res::sse(std::function<void()> on_close) const {
  Peer* p = begin(c);
  if (!p) return;
  begin_stream(p, c);
  c->sse = true;
  c->on_close = std::move(on_close);
  put(p, head(p, 200, "text/event-stream; charset=utf-8", "Cache-Control: no-cache\r\nX-Accel-Buffering: no\r\n", -1));
  flush(p);
}
static Peer* sse_peer(const std::shared_ptr<Conn>& c) {  // ready to take another message?
  Peer* p = c && c->sse ? c->p : nullptr;
  if (!p || p->ending) return nullptr;
  if (p->queued > MAX_QUEUED) { u::log("WARNING", "a dashboard that does not read its events was cut off"); drop(p); return nullptr; }
  return p;
}
static str chunk_size(size_t n) { char h[20]; snprintf(h, sizeof h, "%zx\r\n", n); return h; }
void Res::send(const str& b) const {
  Peer* p = sse_peer(c);
  if (!p || b.empty()) return;
  if (p->chunked) { str s = chunk_size(b.size()); s.reserve(s.size() + b.size() + 2); s += b; s += "\r\n"; put(p, std::move(s)); } else put(p, str(b));
  flush(p);
}
void Res::send(std::shared_ptr<const str> b) const {
  Peer* p = sse_peer(c);
  if (!p || !b || b->empty()) return;
  if (p->chunked) put(p, chunk_size(b->size()));
  p->queued += b->size();
  p->q.emplace_back(); p->q.back().shared = std::move(b);
  if (p->chunked) put(p, "\r\n");
  flush(p);
}
void Res::pull(std::function<bool(str&)> more) const {
  Peer* p = sse_peer(c);
  if (!p) return;
  p->q.emplace_back(); p->q.back().gen = std::move(more);
  flush(p);
}
size_t Res::queued() const {
  if (!c || !c->p) return 0;
  size_t n = c->p->queued;
  for (auto& it : c->p->q) n += it.gen ? 1 : 0;
  return n;
}
bool Res::alive() const { return c && c->p; }
void Res::end() const {
  if (!c || !c->p) return;
  if (!c->started) return body("", nullptr);
  Peer* p = c->p;
  if (p->ending) return;
  c->on_close = nullptr;
  if (p->chunked) put(p, "0\r\n\r\n");
  p->ending = true;
  flush(p);
}

// ------------------------------------------------------------------------------------------ input
static bool token(char c) { return isalnum((unsigned char)c) || (c && strchr("!#$%&'*+-.^_`|~", c)); }
void utf8_fix(str& s) {                                  // what is not UTF-8 becomes U+FFFD, like bytes.decode("utf-8", "replace")
  str o; bool bad = false;
  for (size_t i = 0; i < s.size();) {
    unsigned char c = s[i]; size_t n = c < 0x80 ? 1 : c >= 0xC2 && c < 0xE0 ? 2 : c >= 0xE0 && c < 0xF0 ? 3 : c >= 0xF0 && c < 0xF5 ? 4 : 0, k = n ? 1 : 0;
    for (; k && k < n && i + k < s.size(); k++) {
      unsigned char x = s[i + k];
      if ((x & 0xC0) != 0x80 || (k == 1 && ((c == 0xE0 && x < 0xA0) || (c == 0xED && x > 0x9F) || (c == 0xF0 && x < 0x90) || (c == 0xF4 && x > 0x8F)))) break;
    }
    if (n && k == n) { if (bad) o.append(s, i, n); i += n; continue; }
    if (!bad) { bad = true; o.assign(s, 0, i); }
    o += "\xEF\xBF\xBD"; i += k ? k : 1;
  }
  if (bad) s = std::move(o);
}
static int hex(char c) { return c >= '0' && c <= '9' ? c - '0' : (c | 32) >= 'a' && (c | 32) <= 'f' ? (c | 32) - 'a' + 10 : -1; }
static str unquote(const char* b, const char* e, bool plus) {
  str o; o.reserve(e - b);
  for (; b < e; b++) {
    if (*b == '%' && e - b > 2 && hex(b[1]) >= 0 && hex(b[2]) >= 0) { o += (char)(hex(b[1]) * 16 + hex(b[2])); b += 2; }
    else o += plus && *b == '+' ? ' ' : *b;
  }
  utf8_fix(o);
  return o;
}
static void parse_query(Req& r, const char* b, const char* e) {
  while (b < e) {
    const char* amp = (const char*)memchr(b, '&', e - b); if (!amp) amp = e;
    const char* eq = (const char*)memchr(b, '=', amp - b);
    if (amp > b) r.query.emplace_back(unquote(b, eq ? eq : amp, true), eq ? unquote(eq + 1, amp, true) : str());
    b = amp + 1;
  }
}
static const str* find(const std::vector<std::pair<str, str>>& l, const char* k) { for (auto& p : l) if (p.first == k) return &p.second; return nullptr; }
const str* Req::header(const char* name) const { return find(headers, name); }
const str* Req::q(const char* name) const { return find(query, name); }

static int bad(Peer* p, int status = 400, const char* msg = "Invalid HTTP request received.") {
  p->closing = p->reject = true; p->is_head = false;
  p->req.reset();
  str().swap(p->in);
  answer(p, msg, "text/plain; charset=utf-8", status, "");
  return -1;
}
static bool parse_head(Peer* p, const char* b, const char* e) {      // [b, e): request line and headers, each with its line end
  auto r = std::make_shared<Req>();
  p->http10 = p->closing = p->chunked = p->is_head = false; p->need = p->seen = 0;
  bool first = true, expect = false, te = false, cl = false; int hosts = 0;
  while (b < e) {
    const char* nl = (const char*)memchr(b, '\n', e - b);
    const char* z = nl > b && nl[-1] == '\r' ? nl - 1 : nl;
    if (first) {
      const char* m = b; while (m < z && token(*m)) m++;
      const char* t = m + 1; const char* te_ = t; while (te_ < z && *te_ > ' ' && *te_ < 0x7f) te_++;
      if (m == b || m >= z || *m != ' ' || te_ == t || z - te_ != 9 || memcmp(te_, " HTTP/1.", 8) || (te_[8] != '0' && te_[8] != '1')) return false;
      r->method.assign(b, m);
      p->http10 = p->closing = te_[8] == '0';
      p->is_head = r->method == "HEAD";
      const char* qm = (const char*)memchr(t, '?', te_ - t);
      r->path = unquote(t, qm ? qm : te_, false);
      if (qm) parse_query(*r, qm + 1, te_);
      first = false;
    } else {
      const char* c = b; while (c < z && token(*c)) c++;
      if (c == b || c >= z || *c != ':') return false;
      str name(b, c);
      for (auto& ch : name) if (ch >= 'A' && ch <= 'Z') ch |= 32;
      const char* v = c + 1; while (v < z && (*v == ' ' || *v == '\t')) v++;
      const char* w = z; while (w > v && (w[-1] == ' ' || w[-1] == '\t')) w--;
      for (const char* x = v; x < w; x++) if (((unsigned char)*x < 0x20 && *x != '\t') || *x == 0x7f) return false;
      str val(v, w);
      if (name == "content-length") {
        if (val.empty() || val.size() > 18) return false;
        size_t n = 0; for (char ch : val) { if (ch < '0' || ch > '9') return false; n = n * 10 + (ch - '0'); }
        if (cl && n != p->need) return false;
        cl = true; p->need = n;
      } else if (name == "transfer-encoding") { if (te || lower(val) != "chunked") return false; te = true; }
      else if (name == "host") hosts++;
      else if (name == "connection") { for (auto& x : split(lower(val), ',')) if (strip(x) == "close") p->closing = true; }
      else if (name == "expect") expect = lower(val) == "100-continue";
      r->headers.emplace_back(std::move(name), std::move(val));
    }
    b = nl + 1;
  }
  if (first || hosts > 1 || (!hosts && !p->http10)) return false;
  p->st = te ? Peer::CHUNK : p->need ? Peer::BODY : Peer::HEAD;
  if (!te && p->need > MAX_BODY) r->over = true;
  if (!te && !r->over) r->raw.reserve(p->need);
  p->req = std::move(r);
  if (expect && !p->http10 && p->st != Peer::HEAD) { put(p, "HTTP/1.1 100 Continue\r\n\r\n"); flush(p); }
  return true;
}
static void take_body(Peer* p, const char* b, size_t n) {
  p->seen += n;
  if (!p->req->over && p->seen > MAX_BODY) p->req->over = true;
  if (p->req->over) str().swap(p->req->raw); else p->req->raw.append(b, n);
}
// Consumes p->in. 1: a request is complete, 0: more input is needed, -1: malformed (answered)
static int parse(Peer* p) {
  size_t pos = 0;
  int done = 0;
  str& in = p->in;
  auto line = [&]() -> const char* {                     // the end of the line at pos (after \n), or nullptr
    auto* nl = (const char*)memchr(in.data() + pos, '\n', in.size() - pos);
    return nl ? nl + 1 : nullptr;
  };
  while (!done) {
    size_t have = in.size() - pos;
    if (p->st == Peer::HEAD) {
      while (pos < in.size() && !p->scanned && (in[pos] == '\r' || in[pos] == '\n')) pos++;
      if (pos == in.size()) break;
      if (!p->scanned && !token(in[pos])) return bad(p);
      size_t i = std::max(pos, p->scanned), end = 0;     // the empty line
      for (; !end;) {
        i = in.find('\n', i);
        if (i == str::npos) { i = in.size(); break; }
        if (i + 1 < in.size() && in[i + 1] == '\n') end = i + 2;
        else if (i + 2 < in.size() && in[i + 1] == '\r' && in[i + 2] == '\n') end = i + 3;
        else if (i + 2 >= in.size()) break;              // may still become one
        else i++;
      }
      if (!end) {
        if (in.size() - pos > MAX_HEAD) return bad(p, 431, "Request headers too large.");
        in.erase(0, pos); p->scanned = i - pos;
        return 0;
      }
      if (end - pos > MAX_HEAD) return bad(p, 431, "Request headers too large.");
      size_t lines = end - (in[end - 2] == '\r' ? 2 : 1);
      p->scanned = 0;
      if (!parse_head(p, in.data() + pos, in.data() + lines)) return bad(p);
      if (p->dead) return -1;
      pos = end;
      if (p->st == Peer::HEAD) done = 1;
    } else if (p->st == Peer::BODY || p->st == Peer::CHUNK_DATA) {
      if (!have) break;
      size_t n = std::min(have, p->need);
      take_body(p, in.data() + pos, n);
      pos += n; p->need -= n;
      if (!p->need) { if (p->st == Peer::BODY) done = 1; else p->st = Peer::CHUNK_END; }
    } else {
      auto* e = line();
      if (!e) { if (have > 4096) return bad(p); break; }
      const char* b = in.data() + pos;
      size_t n = e - b - 1; if (n && b[n - 1] == '\r') n--;
      if (p->st == Peer::CHUNK_END) { if (n) return bad(p); p->st = Peer::CHUNK; }
      else if (p->st == Peer::TRAILER) { if (!n) done = 1; else if ((p->scanned += n) > MAX_HEAD) return bad(p); }
      else {
        size_t k = 0, v = 0;
        while (k < n && hex(b[k]) >= 0) { if (k >= 15) return bad(p); v = v * 16 + hex(b[k++]); }
        if (!k || (k < n && b[k] != ';' && b[k] != ' ' && b[k] != '\t')) return bad(p);
        p->need = v; p->scanned = 0;
        p->st = v ? Peer::CHUNK_DATA : Peer::TRAILER;
      }
      pos = e - in.data();
    }
    if (!done && p->req && p->seen > MAX_DRAIN) { p->closing = p->reject = true; done = 1; }     // enough: answer now, whatever still comes
  }
  if (pos) in.erase(0, pos);
  if (in.empty() && in.capacity() > 64) str().swap(in);
  if (done) { p->st = Peer::HEAD; p->scanned = 0; }
  return done;
}
static bool fill(Peer* p) {                              // false: nothing there now, or the end
  char buf[8192];
  ssize_t n = read(p->fd, buf, sizeof buf);
  if (n > 0) {
    if ((size_t)n < sizeof buf && !p->fin) p->readable = false;     // drained: the next bytes raise a new event
    if (!p->lingering) p->in.append(buf, n);
    return true;
  }
  if (n < 0 && errno == EINTR) return true;
  p->readable = false;
  if (n < 0 && errno == EAGAIN) return false;
  drop(p);
  return false;
}
static void dispatch(Peer* p) {
  auto c = std::make_shared<Conn>();
  c->p = p; p->cur = c.get(); p->deadline = 0;
  Res res{std::move(c)};
  auto req = std::move(p->req);
  str what = req->method + " " + req->path;
  try { app_handle(std::move(req), res); return; }
  catch (const ApiError& e) { return res.json(V::obj({{"error", e.msg}}), e.status); }
  catch (const BadInput& e) { return res.json(V::obj({{"error", "bad input: " + usub(e.msg, 0, 200)}}), 400); }
  catch (...) { u::log("ERROR", what + ": " + loop::error_text()); }
  if (Peer* q = begin(res.c)) internal_error(q);
}
static void pump(Peer* p) {                              // requests, one after the other: the next one when the answer before it is out
  if (p->pumping) return;
  p->pumping = true;
  for (int n = 0; !p->dead && !p->cur && p->q.empty() && !p->lingering; n++) {
    if (n >= TURN) { wake_writable(p, 1); break; }
    int r = parse(p);
    if (r < 0) break;
    if (r) dispatch(p);
    else if (!p->q.empty() || !p->readable) break;
    else if (fill(p)) limit(p, IDLE_S);
    else break;
  }
  p->pumping = false;
  if (!p->dead && !p->cur && !p->deadline) limit(p, IDLE_S);
}
static void linger(Peer* p) { for (int n = 0; p->readable && !p->dead; n++) { if (n >= TURN) { wake_writable(p, 1); return; } if (!fill(p)) return; } }
static void peer_event(loop::Source* s, const kevent64_s& e) {
  auto* p = (Peer*)s;
  if (e.filter == EVFILT_READ) {
    p->readable = true;
    if (e.flags & EV_EOF) p->fin = true;
    if ((e.flags & EV_EOF) && (e.fflags || (p->cur && p->cur->sse))) return drop(p);     // reset, or an SSE client that went away
  } else flush(p);
  if (p->dead) return;
  if (p->lingering) linger(p); else if (!p->cur && p->q.empty()) pump(p);
}

// ------------------------------------------------------------------------------------------ connections
static bool evict() {                                    // make room: the connection that has been idle longest
  Peer* o = nullptr;
  double t = mono_s() + IDLE_S - 1;                      // (not one that has just come and had no time to ask yet)
  for (auto* p : peers) if (!p->cur && p->q.empty() && !p->req && p->in.empty() && !p->readable && p->deadline < t && (!o || p->deadline < o->deadline)) o = p;
  if (o) drop(o);
  return o;
}
static void accept_event(loop::Source* s, const kevent64_s&) {
  auto* l = (Listener*)s;
  for (int n = 0; n < TURN && on; n++) {
    if (peers.size() >= MAX_PEERS && !evict()) {         // the rest waits in the kernel's queue until one leaves, or is idle
      full = true; accepting_now(false);
      loop::after(1, [] { if (full && !draining) { full = false; if (on) accepting_now(true); } });
      return;
    }
    int fd = accept(l->fd, nullptr, nullptr);
    if (fd < 0) {
      if (errno == EINTR || errno == ECONNABORTED) continue;
      if (errno == EAGAIN) return;
      if ((errno == EMFILE || errno == ENFILE) && evict()) continue;
      u::log("ERROR", str("accept: ") + strerror(errno));
      accepting_now(false);
      loop::after(1, [] { if (on && !full && !draining) accepting_now(true); });
      return;
    }
    int one = 1;
    fcntl(fd, F_SETFD, FD_CLOEXEC);
    if (fcntl(fd, F_SETFL, O_NONBLOCK)) { close(fd); continue; }      // (one that blocks would stop everybody)
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof one);
    auto* p = new Peer;
    p->fn = peer_event; p->fd = fd; p->index = peers.size();
    peers.push_back(p);
    limit(p, IDLE_S);
    if (!loop::ctl(p, fd, EVFILT_READ, EV_ADD | EV_CLEAR)) drop(p);
  }
}
namespace http {
bool serve(int fd) {
  auto* l = new Listener;
  l->fn = accept_event; l->fd = fd;
  fcntl(fd, F_SETFD, FD_CLOEXEC);
  listeners.push_back(l);
  return !fcntl(fd, F_SETFL, O_NONBLOCK) && loop::ctl(l, fd, EVFILT_READ, EV_ADD);
}
void accepting(bool yes) { on = yes; if (!full && !draining) accepting_now(yes); }
bool waiting() {
  for (auto* l : listeners) { pollfd f{l->fd, POLLIN, 0}; if (poll(&f, 1, 0) > 0) return true; }
  return false;
}
size_t connections() { return peers.size(); }
void drain(loop::Fn empty) {
  on = false; draining = true; on_empty = std::move(empty);
  for (auto* l : listeners) { close(l->fd); loop::bury(l, [](loop::Source* s) { delete (Listener*)s; }); }
  listeners.clear();
  for (size_t i = peers.size(); i-- > 0;) if (i < peers.size() && !peers[i]->cur && !peers[i]->ending && !peers[i]->lingering) drop(peers[i]);
  if (peers.empty() && on_empty) loop::post(std::move(on_empty));
}
}  // namespace http
