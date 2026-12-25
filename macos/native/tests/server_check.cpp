// A tiny app_* on top of the real main, loop, http and sys: what tests/server_check.py drives. Linked instead of app.cpp.
#include "../src/app.h"
#include "../src/sys.h"
#include <ctime>
#include <sys/event.h>

static std::vector<Res> clients;
static int closed = 0;
static bool busy = false;
static double mono_s() { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW) * 1e-9; }
static double arg(Req& r, const char* k, double def = 0) { auto* v = r.q(k); return v ? atof(v->c_str()) : def; }
static bool pattern(str& out, size_t& left) {            // "0123456789abcdef" over and over
  while (left && out.size() < 32768) { size_t n = std::min<size_t>(left, 16); out.append("0123456789abcdef", n); left -= n; }
  return left > 0;
}

void app_start(Core&) { }
void app_stopping() { u::log("INFO", "app_stopping"); for (auto& c : clients) c.end(); clients.clear(); }
bool app_idle() { return clients.empty() && !busy; }
double app_next_due() { return -1; }
void app_handle(std::shared_ptr<Req> r, Res res) {
  auto& p = r->path;
  if (p == "/ok") return res.text("ok");
  if (p == "/echo") {
    V h = V::arr(), q = V::arr();
    for (auto& x : r->headers) h.push(V::arr({x.first, x.second}));
    for (auto& x : r->query) q.push(V::arr({x.first, x.second}));
    return res.json(V::obj({{"method", r->method}, {"path", p}, {"headers", h}, {"query", q}, {"len", r->raw.size()}, {"over", r->over},
                            {"body", r->raw.size() < 5000 ? V(r->raw) : V()}, {"xor", [&] { unsigned x = 0; for (unsigned char c : r->raw) x = x * 31 + c; return V(x); }()}}));
  }
  if (p == "/body") { str s((size_t)arg(*r, "n"), 'x'); return res.body(std::move(s), "text/plain", (int)arg(*r, "status", 200), "X-Extra: 1\r\n"); }
  if (p == "/stream") {
    size_t left = (size_t)arg(*r, "n");
    if (arg(*r, "fail")) return res.stream("text/plain", [n = 0](str& out) mutable { if (n++ == 2) throw std::runtime_error("piece failed"); out += "piece"; return true; });
    return res.stream("text/plain", [left](str& out) mutable { return pattern(out, left); });
  }
  if (p == "/later") { loop::after(arg(*r, "s"), [res] { res.text(res.alive() ? "late" : "gone"); }); return; }
  if (p == "/drop") return;
  if (p == "/twice") { res.text("one"); res.text("two"); return; }
  if (p == "/throw") throw std::runtime_error("on purpose");
  if (p == "/bad") throw BadInput{"wrong thing"};
  if (p == "/sse") {
    auto c = res.c.get();
    res.sse([c] { closed++; for (size_t i = 0; i < clients.size(); i++) if (clients[i].c.get() == c) { clients.erase(clients.begin() + i); break; } });
    clients.push_back(res);
    if (r->q("pull")) { size_t left = (size_t)arg(*r, "pull"); res.pull([left, first = true](str& out) mutable { if (first) out += "data: "; first = false; if (pattern(out, left)) return true; out += "\n\n"; return false; }); }
    return res.send("data: hello\n\n");
  }
  if (p == "/cast") {
    str s = "data: " + str((size_t)arg(*r, "n", 10), 'z') + "\n\n"; auto shared = std::make_shared<const str>(s); size_t queued = 0;
    for (auto& c : std::vector<Res>(clients)) { if (r->q("shared")) c.send(shared); else c.send(s); queued += c.queued(); }
    return res.json(V::obj({{"clients", clients.size()}, {"queued", queued}}));
  }
  if (p == "/endall") { for (auto& c : clients) c.end(); clients.clear(); return res.text("ok"); }
  if (p == "/stats") return res.json(V::obj({{"connections", http::connections()}, {"sse", clients.size()}, {"closed", closed}, {"children", loop::children()}, {"mb", sys::rss_mb()}}));
  if (p == "/spawn") {
    V b = parse_json(r->raw); loop::Proc q;
    for (auto& a : b["argv"]) q.argv.push_back(a.s());
    for (auto& a : b["env"]) q.env.push_back(a.s());
    q.in = b["in"].s(); q.cwd = b["cwd"].s(); q.timeout_s = b.get("timeout", V(10)).d(); q.max_out = (size_t)b.get("max", V(8 << 20)).i();
    double t = mono_s();
    return loop::spawn(q, [res, t](loop::Out o) {
      res.json(V::obj({{"rc", o.rc}, {"timeout", o.timeout}, {"not_found", o.not_found}, {"n", o.out.size()}, {"out", usub(o.out, 0, 2000)}, {"err", usub(o.err, 0, 2000)}, {"s", mono_s() - t}}));
    });
  }
  if (p == "/timers") {                                  // order, cancelling, accuracy
    auto log = std::make_shared<V>(V::arr()); double t = mono_s();
    auto note = [log, t](const char* n) { log->push(V::arr({n, mono_s() - t})); };
    loop::after(0.3, [note] { note("c"); });
    loop::after(0.1, [note] { note("a"); });
    auto dead = loop::after(0.2, [note] { note("cancelled"); });
    loop::after(0.15, [note, dead] { note("b"); loop::cancel(dead); loop::cancel(dead); loop::post([note] { note("posted"); }); throw std::runtime_error("a timer may fail"); });
    loop::after(0, [note] { note("now"); });
    loop::after(0.6, [log, res] { res.json(*log); });
    return;
  }
  if (p == "/busy") { busy = arg(*r, "on"); return res.text("ok"); }
  if (p == "/sample") return res.json(sys::sample(arg(*r, "fast")));
  if (p == "/fans") return res.json(sys::fan_sample());
  if (p == "/power") { sys::watch_power([](std::function<void()> allow) { allow(); }, [] {}); return res.json(V::obj({{"mb", sys::rss_mb()}})); }
  if (p == "/relieve") { sys::relieve(); return res.json(V::obj({{"mb", sys::rss_mb()}})); }
  res.json(V::obj({{"error", "not found"}}), 404);
}
