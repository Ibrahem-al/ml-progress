// The C++ side of util_check.py: reads one JSON value per line, prints one JSON answer per line.
// -DWITH_CORE (link every object but util.o and main.o): also `public <db> <state.json>`: the snapshot, the control documents, scrub().
#include "../src/util.cpp"
#include <cstdio>
#ifdef WITH_CORE
void conf_load();
static str slurp(const char* path) { str s; FILE* f = fopen(path, "r"); char b[65536]; size_t n; while (f && (n = fread(b, 1, sizeof b, f)) > 0) s.append(b, n); if (f) fclose(f); return s; }
#endif
#define P(x) {#x, &x}
static const std::pair<const char*, const Re*> PATTERNS[] = {
    P(PATH_RE), P(WPATH_RE), P(APP_RE), P(QPATH_RE), P(EMAIL_RE), P(WEBHOOK_RE), P(URL_RE), P(URL_ANY_RE), P(URL_USERINFO_RE), P(OPAQUE_RE), P(WORDY_RE),
    P(IP4_RE), P(IP6_RE), P(BEARER_RE), P(JWT_RE), P(PREFIX_RE), P(KEYVAL_RE), P(KEYQUOTE_RE), P(HEX_RE), P(AUTH_HEADER_RE), P(COOKIE_HEADER_RE),
    P(SECRET_JSON_RE), P(SECRET_REPR_RE), P(SECRET_NEST_RE)};
static bool read_line(str& s) { char* b = nullptr; size_t c = 0; ssize_t n = getline(&b, &c, stdin); if (n < 0) { free(b); return false; } s.assign(b, (size_t)n); free(b); return true; }
static double us() { return (double)clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1e3; }
static V quiet(const std::function<V()>& f) {
  try { return f(); } catch (ApiError& e) { return V::arr({"ApiError", e.status, e.msg}); } catch (BadInput&) { return V("BadInput"); }
}

int main(int argc, char** argv) {
  str mode = argc > 1 ? argv[1] : "", s;
  if (mode == "patterns") { V o = V::obj(); for (auto& p : PATTERNS) o.set(p.first, V::arr({V(p.second->pat), V(p.second->flags), V(p.second->mem())})); puts(dumps(o).c_str()); return 0; }
  if (mode == "uc") {                                // every character: class bits, lower case, digit value, case folding
    for (uint32_t c = 0; c < 0x110000; c++) {
      if (c >= 0xD800 && c < 0xE000) continue;
      str ch; uc::put(ch, c);
      printf("%x %d %x %d ", c, uc::word(c) | uc::digit(c) << 1 | uc::space(c) << 2, uc::lower1(c), uc::decimal(c));
      str f = uc::casefold(ch); for (size_t i = 0; i < f.size();) { int n; printf("%x,", uc::at(f, i, n)); i += n; }
      puts("");
    }
    return 0;
  }
  if (mode == "re") {                                // [pattern, flags, template, [texts]] -> per text [matches as [start, end, groups..], fullmatch, sub, split]
    while (read_line(s)) {
      V q = parse_json(s), out = V::arr(); str pat = q[0].s(); Re* re = new Re(strdup(pat.c_str()), (unsigned)q[1].i());
      try {
        for (auto& t : q[3]) {
          const str& x = t.s(); V ms = V::arr();
          re->each(x, [&](const Match& m) {
            V r = V::arr({V(ulen(x.substr(0, m.start()))), V(ulen(x.substr(0, m.end())))});
            for (int g = 1; g <= q[4].i(); g++) r.push(m.has(g) ? V(m.group(g)) : V());
            ms.push(r); return true;
          });
          V sp = V::arr(); for (auto& y : re->split(x, 2)) sp.push(y);
          Match m; bool f = re->fullmatch(x), h = re->match(x, &m);
          out.push(V::arr({ms, f, h ? V(m.group(0)) : V(), re->sub(q[2].c(), x), sp}));
        }
      } catch (std::exception& e) { out = V(e.what()); }
      puts(dumps(out).c_str());
    }
    return 0;
  }
  if (mode == "text") {                              // any value -> what every function makes of it
    while (read_line(s)) {
      V v = parse_json(s), o = V::arr();
      if (v.is_str()) {
        for (auto f : {u::scrub_text, u::redact_json_text, u::redact_repr_text, u::_redact_nested}) o.push(quiet([&] { return f(v); }));
        o.push(quiet([&] { return u::job_explanation(v, "Train the model"); }));
        o.push(quiet([&] { return u::job_explanation(v, v); }));
        o.push(u::fnum(v, -1)); o.push(u::src(v)); o.push(V(param_secret(v.s(), "x"))); o.push(V(param_secret("x", v.s()))); o.push(url_params(v.s(), false));
      }
      o.push(u::text(v)); o.push(u::text(v, 20)); o.push(u::scalar(v)); o.push(u::redact(v)); o.push(u::fnum(v)); o.push(quiet([&] { return u::as_list(v, "x"); }));
      if (v.is_obj()) {
        o.push(u::clean_idea(v)); o.push(u::clean_plan_item(v)); o.push(u::clean_health_item(v, 5)); o.push(u::clean_baseline(v));
        for (auto k : {"line", "bar", "table", "stat", "text", "comparison", "other"}) { o.push(u::clean_spec(k, v)); o.push(u::public_spec(k, v)); }
      }
      puts(dumps_db(o).c_str());
    }
    return 0;
  }
#ifdef WITH_CORE
  if (mode == "public") {
    conf_load(); DB db(argv[2]), rdb(argv[2], true); Core& core = *new Core(db, rdb);
    {
      V st = parse_json(slurp(argv[3])); core.mac = st["mac"]; core.guard = st["guard"]; core.secrets = V::obj({{"publish-token-Q", true}, {"short", true}});
      double t = us(); V snap = core.public_snapshot(st); fprintf(stderr, "%.1f\n", (us() - t) / 1e3);
      puts(dumps_db(snap).c_str());
      V docs = V::arr(); for (auto& j : db.q("SELECT * FROM jobs WHERE backend != 'mac' AND state != 'finished' ORDER BY id")) docs.push(core.relay_control_doc(j));
      for (auto r : {"heat", "detached: its process now runs job 'x'", "waiting for resources: 2 GB", "user"}) docs.push(core._public_reason(r));
      docs.push(core._public_reason(V())); docs.push(core._public_reason(5));
      puts(dumps_db(docs).c_str());
    }
    while (read_line(s)) puts(dumps_db(core.scrub(parse_json(s))).c_str());
    return 0;
  }
#endif
  if (mode == "reserve") { while (read_line(s)) printf("%d\n", u::ram_reserve_gb(parse_json(s).d())); return 0; }
  if (mode == "names") { puts(dumps_db(u::machine_names(true)).c_str()); return 0; }
  if (mode == "time") {                              // microseconds of scrub_text per line
    while (read_line(s)) {
      V v = parse_json(s); u::scrub_text(v); int n = v.size() > 5000 ? 1 : 200;
      double t = us(); for (int i = 0; i < n; i++) u::scrub_text(v); printf("%.2f\n", (us() - t) / n);
    }
    return 0;
  }
  return 1;
}
