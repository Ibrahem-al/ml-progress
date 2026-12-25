// The fan limit, the CPU and GPU caps, freezing, and the watchdog that undoes them.
//
// The coordinator sends only SIGSTOP and SIGCONT here (_throttle_signal), and nothing may ever stay stopped: what it has
// stopped is in _stopped_now until its SIGCONT has gone out or the process has verifiably exited; every way out of a slice
// (an error, a changed plan, a release, the shutdown) continues it; and while anything is slowed, a /bin/sh waits on a pipe
// to do the same if this program dies. Python sliced in a thread; here the steps of a slice are timers on the event loop.
#include "core.h"
#include "loop.h"
#include "re.h"
#include <algorithm>
#include <cerrno>
#include <climits>
#include <csignal>
#include <cstring>
#include <fcntl.h>
#include <spawn.h>
#include <sys/proc.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

extern char** environ;
namespace px {                                      // proc.cpp
char stat_of(int pid);
bool cpu_seconds(int pid, double& s);
}

namespace {
constexpr double HEAT_DUTY[6] = {1, 1, 0.75, 0.50, 0.35, 0.20};     // levels 2-5: the share of every slice a slowed job runs
V fan_preset(const str& name) { return name == "quiet" ? V(2000) : name == "balanced" ? V(3500) : V(); }

V members_of(const V& kind, const V& pid) { return kind.s() == "group" ? u::group_who(pid) : V(); }
str key_of(const str& kind, int64_t pid) { return kind + ":" + std::to_string(pid); }                 // of _stopped_now
str key_of(const V& who) { return key_of(who[0].s(), who[1].i()); }
bool same_start(const V& a, const V& b) { return !a.is_null() && !b.is_null() && std::fabs(a.d() - b.d()) <= PID_START_TOLERANCE_S; }
double max2(double a, double b) { return a > b ? a : b; }
V vmax(const V& a, const V& b) { return lt(a, b) ? b : a; }        // Python's max(a, b): the first one when equal
V vmin(const V& a, const V& b) { return lt(b, a) ? b : a; }
void sort_unique(V& l) {
  auto& v = l.mut();
  std::sort(v.begin(), v.end(), [](const V& a, const V& b) { return lt(a, b); });
  v.erase(std::unique(v.begin(), v.end()), v.end());
}
int cpu_count() {
  static int n = 0;
  size_t z = sizeof n;
  if (n <= 0 && (sysctlbyname("hw.logicalcpu", &n, &z, nullptr, 0) || n <= 0)) n = (int)sysconf(_SC_NPROCESSORS_ONLN);
  return n > 0 ? n : 1;                             // (asked again next time)
}
// psutil's cpu_percent(None): the share of one core since the last call, 0.0 on the first one. False: the process cannot be
// read (its entry is dropped). A pid that belongs to another process now starts over.
bool cpu_percent(std::vector<Core::ProcCpu>& tab, int pid, double& pct) {
  auto it = std::find_if(tab.begin(), tab.end(), [&](auto& e) { return e.pid == pid; });
  V started = u::proc_started(V(pid));
  double timer = (double)clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1e9 * cpu_count(), cpu = 0;
  if (started.is_null() || !px::cpu_seconds(pid, cpu)) { if (it != tab.end()) tab.erase(it); return false; }
  pct = 0;
  if (it == tab.end()) { tab.push_back({pid, started.d(), timer, cpu}); return true; }
  if (it->started == started.d() && timer > it->timer) pct = round_nd((cpu - it->cpu) / (timer - it->timer) * 100 * cpu_count(), 1);
  *it = {pid, started.d(), timer, cpu};
  return true;
}
void forget(std::vector<Core::ProcCpu>& tab, int pid) { std::erase_if(tab, [&](auto& e) { return e.pid == pid; }); }

struct Eff { bool bg; double duty; int level; };
// GPU only tightens the duty of an eligible Mac GPU job. Other targets keep CPU/fan policy.
Eff effective(Core& c, bool gpu) {
  int h_lvl = (int)c.heat["level"].i();
  double fan_duty = h_lvl >= 2 ? HEAT_DUTY[std::min(h_lvl, 5)] : 1.0;
  bool cpu_active = bool(c.cpu_cap["active"]);
  double cpu_duty = cpu_active ? c.cpu_cap["duty"].d() : 1.0;
  bool gpu_active = gpu && c.gpu_cap["active"];
  double eff = std::min(std::min(fan_duty, cpu_duty), gpu_active ? c.gpu_cap["duty"].d() : 1.0);
  int64_t c_lim = c.cpu_cap["limit_pct"].i();
  bool early_bg = c_lim > 0 && c.mac_awake && c.cpu_cap["total_pct"].d() >= (double)c_lim * 0.85;
  if (!(h_lvl >= 1 || cpu_active || early_bg || gpu_active)) return {false, 1.0, 0};
  int el = eff <= 0.25 ? 5 : eff <= 0.40 ? 4 : eff <= 0.60 ? 3 : eff < 0.99 ? 2 : 1;
  return {true, eff, std::max(h_lvl, el)};
}
bool in_plan(const V& plan, const V& target) {      // the plan: [duty, [targets], duty, [targets], ...]
  for (size_t i = 1; i < plan.size(); i += 2) if (plan.at(i).contains(target)) return true;
  return false;
}
// Has the watchdog's shell exited? (its waitpid status is taken here; the event loop may have taken it already)
bool wd_dead(V& wd) {
  if (wd["dead"]) return true;
  int st;
  pid_t r = waitpid((pid_t)wd["pid"].i(), &st, WNOHANG);
  if (r == 0 || (r < 0 && errno == EINTR)) return false;
  wd.set("dead", true);
  return true;
}
}  // namespace

// ---------------------------------------------------------------- the fans
V Core::fan_limit_rpm() {                           // the limit in RPM, or None when there is none ("full")
  V st = settings();
  if (st["fan_limit"].s() == "custom") return V((long long)st["fan_max_rpm"].i());
  return fan_preset(st["fan_limit"].s());
}

// One reading of the fan monitor: {"ts", "fans": [{"rpm", "min", "max"}], "thermal", "ok", "fans_known"}. Anything else is
// ignored. "ok": false, or no fans at all from a Mac that has some, is not a reading of 0 RPM: the sensor is unavailable.
V Core::fan_sample(const V& s_, const V& t) {
  V s = s_;
  if (s.is_str()) { try { s = parse_json(s.s()); } catch (JsonError&) { return false; } }
  if (!s.is_obj() || !s["fans"].is_arr()) return false;
  V fan_list = V::arr(), mn_max;
  size_t n = 0;
  for (auto& f : s["fans"]) {
    if (n++ == 16) break;
    V rpm = f.is_obj() ? u::fnum(f["rpm"]) : V();
    if (rpm.is_null() || rpm.d() < 0) continue;
    V mx = u::fnum(f["max"]), mn = u::fnum(f["min"]);
    fan_list.push(V::obj({{"rpm", (long long)std::nearbyint(rpm.d())}, {"max", mx && mx.d() > 0 ? V((long long)std::nearbyint(mx.d())) : V()}}));
    if (mn && mn.d() > 0 && (mn_max.is_null() || mn.d() > mn_max.d())) mn_max = mn;
  }
  if (s["fans"] && !fan_list) return false;
  // the slowest the fans ever spin: the highest of their minimums (the limit looks at the fastest fan)
  if (mn_max && V((long long)std::nearbyint(mn_max.d())) != fan_min) {
    fan_min = V((long long)std::nearbyint(mn_max.d()));
    db.kv_set("fan_min_rpm", fan_min);
  }
  V known = u::fnum(s["fans_known"]);
  bool has_fans = known.is_null() ? !fan_min.is_null() : known.d() > 0;
  bool ok = !(s["ok"].is_bool() && !s["ok"]) && (fan_list || !has_fans);
  const str& th = s["thermal"].s();
  bool th_ok = th == "nominal" || th == "fair" || th == "serious" || th == "critical";
  fans = V::obj({{"at", t.is_null() ? u::now() : t}, {"fans", fan_list}, {"thermal", th_ok ? V(th) : V()}, {"ok", ok}});
  return true;
}

// The Mac's numbers as the local state shows them: the last sample plus the fans and the thermal state (None while there is
// no current reading).
V Core::mac_view(const V& t) {
  bool fresh = !fans.is_null() && (t.is_null() ? u::now() : t).d() - fans["at"].d() <= HEAT_STALE_S;
  V m = mac.copy();
  if (m.is_null()) m = V::obj();
  m.set("fans", fresh && fans.get("ok", V(true)) ? fans["fans"] : V());
  m.set("thermal", fresh ? fans["thermal"] : V());
  return m;
}

// Below this the fans count as quiet again: HEAT_MARGIN_RPM under the limit, but never less than HEAT_MIN_MARGIN_RPM above
// the speed they idle at (nothing would ever be let go), and never above the limit itself.
V Core::fan_release_rpm(const V& limit) {
  V r = limit.is_int() ? V((long long)(limit.i() - HEAT_MARGIN_RPM)) : V(limit.d() - HEAT_MARGIN_RPM);
  if (fan_min) r = vmax(r, fan_min.is_int() ? V((long long)(fan_min.i() + HEAT_MIN_MARGIN_RPM)) : V(fan_min.d() + HEAT_MIN_MARGIN_RPM));
  return vmin(r, limit);
}

// Sample once per second while a usage target or fan throttling is active.
V Core::throttle_active() {
  return cpu_cap["limit_pct"].d() > 0 || gpu_cap["limit_pct"].d() > 0 || bool(heat["level"]) || bool(cpu_cap["active"]) || bool(_throttled) || bool(_tier3);
}

V Core::_effective_throttle(const V& gpu) {
  Eff e = effective(*this, bool(gpu));
  return V::arr({e.bg, e.duty, e.level});
}

// ---------------------------------------------------------------- the CPU cap
// Live pids currently controlled by Tier 1 jobs (and opt-in Tier 3 slicing) for CPU-% accounting. -> a list without duplicates
V Core::_controlled_pids() {
  V pids = V::arr();
  for (auto& j : active_jobs(V(false))) {
    if (!_throttle_ok(j)) continue;
    V a = _authority(j);
    const V &kind = a[0], &pid = a[1], &started = a[2];
    if (kind.is_null() || started.is_null()) continue;
    if (kind.s() == "group") pids.extend(u::group_members(pid));
    else {
      pids.push(pid);
      for (auto& k : _throttled[j["id"].s()]["kids"]) pids.push(k[0]);
    }
  }
  for (auto& x : _tier3.kv()) if (x.second["duty"]) pids.push(x.second["pid"]);
  sort_unique(pids);
  return pids;
}

// The direct CPU-% cap, every second: allowed for what is controlled = max(floor, target - the rest). Cuts fast, recovers slowly.
V Core::cpu_cap_tick(const V& t_) {
  double t = t_.is_null() ? u::now().d() : t_.d();
  V c = cpu_cap, m = _cpu_cap;
  int64_t limit = settings()["cpu_cap_pct"].i();
  c.set("limit_pct", (long long)limit);
  if (limit <= 0 || !mac_awake) {
    if (c["active"] || c["duty"].d() < 1.0 || c["unreachable"] || c["action"]) {
      c.update(V::obj({{"active", false}, {"duty", 1.0}, {"controlled_pct", 0.0}, {"uncontrolled_pct", 0.0}, {"unreachable", false}, {"action", ""}}));
      changed();
    }
    return V();
  }
  double total = mac["cpu_pct"].d();
  int64_t cores = std::max<int64_t>(1, mac["cores"] ? mac["cores"].i() : cpu_count());
  V ctrl = _controlled_pids();
  std::erase_if(_proc_cpu, [&](auto& e) { return !ctrl.contains(V(e.pid)); });
  double raw = 0;
  for (auto& p : ctrl) { double pct; if (cpu_percent(_proc_cpu, (int)p.i(), pct)) raw += pct; }
  double ctrl_pct = std::min(total, raw / (double)cores), unctrl_pct = max2(0.0, total - ctrl_pct), allowed = (double)limit - unctrl_pct;
  bool unreachable = unctrl_pct >= (double)limit;
  V prev_duty = c["duty"], prev_active = c["active"], prev_unreach = c["unreachable"];
  if (total > (double)limit) {
    m.set("last_over", t);
    double cur = c["duty"].d(), next;
    if (allowed <= 0) next = CPU_DUTY_FLOOR;
    else if (ctrl_pct > 1.0) {
      // cut at once to the duty needed to hit the budget (at least a 10% cut if still over)
      double needed = cur * (allowed / ctrl_pct);
      next = std::min(needed, cur > CPU_DUTY_FLOOR ? cur - 0.10 : cur);
      next = max2(CPU_DUTY_FLOOR, std::min(1.0, next));
    } else next = ctrl ? max2(CPU_DUTY_FLOOR, cur - 0.25) : CPU_DUTY_FLOOR;     // newly seen processes or untracked load
    c.set("duty", round_nd(next, 3));
    c.set("active", true);
  } else if (c["active"] && t - m["last_over"].d() >= 3.0 && t - m["last_up"].d() >= CPU_RECOVER_S) {
    m.set("last_up", t);
    double next = std::min(1.0, round_nd(c["duty"].d() + CPU_RECOVER_STEP, 3));
    c.set("duty", next);
    if (next >= 1.0) c.set("active", false);
  }
  c.set("total_pct", round_nd(total, 1));
  c.set("controlled_pct", round_nd(ctrl_pct, 1));
  c.set("uncontrolled_pct", round_nd(unctrl_pct, 1));
  c.set("unreachable", unreachable);
  if (unreachable && total > (double)limit)
    c.set("action", fmt("cap not reachable: %.0f%% comes from untracked processes (jobs at %.0f%% duty floor)", unctrl_pct, c["duty"].d() * 100));
  else if (c["active"]) c.set("action", fmt("holding CPU under %lld%% (jobs at %lld%% duty)", (long long)limit, (long long)std::nearbyint(c["duty"].d() * 100)));
  else c.set("action", fmt("CPU cap %lld%% (under limit: %.0f%%)", (long long)limit, total));
  if (c["duty"] != prev_duty || c["active"] != prev_active || c["unreachable"] != prev_unreach) {
    u::log("INFO", fmt("cpu_cap: limit=%lld%% total=%.1f%% ctrl=%.1f%% unctrl=%.1f%% duty=%.2f active=%s", (long long)limit, total, ctrl_pct,
                       unctrl_pct, c["duty"].d(), pstr(c["active"]).c_str()));
    changed();
  }
  return V();
}

// ---------------------------------------------------------------- the GPU cap
V Core::_reset_gpu_cap(const V& action) {
  _gpu_jobs = V::obj();
  _gpu_samples = V::arr();
  _gpu_adjusted = V();
  gpu_cap.update(V::obj({{"active", false}, {"duty", 1.0}, {"total_pct", V()}, {"average_pct", V()}, {"unreachable", false},
                         {"jobs", 0}, {"slowed_jobs", 0}, {"action", action}}));
  return V();
}

// Fresh device readings pace the submissions of Mac GPU jobs (a submitted kernel may outlive a slice). Never infer
// per-process GPU usage or slow unrelated CPU jobs.
V Core::gpu_cap_tick(const V& t_) {
  V c = gpu_cap, limit = c["limit_pct"];
  if (!limit || !mac_awake) {
    if (_gpu_jobs || c["action"]) _reset_gpu_cap();
    return V();
  }
  double t = t_.d();
  V total = mac["gpu_pct"], ts = mac["ts"];
  if (!total.is_num() || !(0 <= total.d() && total.d() <= 100) || !ts.is_num() || t - ts.d() > GPU_SAMPLE_TTL_S) {
    _reset_gpu_cap("GPU reading unavailable. Limiting will resume when readings return.");
    return V();
  }
  V leased = V::obj(), jobs = V::obj();
  for (auto& r : db.q("SELECT job_id FROM leases WHERE status='granted' AND backend='mac' AND gpu=1 AND job_id IS NOT NULL")) sadd(leased, r["job_id"]);
  if (leased) for (auto& j : active_jobs(V(false))) if (shas(leased, j["id"]) && _throttle_ok(j)) sadd(jobs, j["id"]);
  if (!jobs) {
    _reset_gpu_cap("Waiting for a managed Mac GPU job.");
    c.update(V::obj({{"total_pct", total}, {"unreachable", total.d() > limit.d()}}));
    return V();
  }
  bool overlap = false;
  for (auto& j : jobs.kv()) overlap = overlap || _gpu_jobs.has(j.first.s());
  double last = _gpu_samples ? _gpu_samples.at(_gpu_samples.size() - 1)[0].d() : 0;
  if (!overlap || (_gpu_samples && (ts.d() < last || ts.d() - last > GPU_SAMPLE_TTL_S))) _reset_gpu_cap();
  _gpu_jobs = jobs;
  c.update(V::obj({{"jobs", (int)jobs.size()}, {"total_pct", total}}));
  if (_gpu_samples && last == ts.d()) return V();
  _gpu_samples.push(V::arr({ts, total}));
  std::erase_if(_gpu_samples.mut(), [&](const V& s) { return !(ts.d() - s[0].d() < GPU_WINDOW_S); });
  double sum = 0;
  for (auto& s : _gpu_samples) sum += s[1].d();
  double avg = sum / (double)_gpu_samples.size();
  c.set("average_pct", round_nd(avg, 1));
  // no repeated cuts on the same burst or a single stopped portion of a cycle
  double elapsed = _gpu_adjusted.is_null() ? GPU_WINDOW_S : t - _gpu_adjusted.d(), prev = c["duty"].d();
  if (avg > limit.d() && elapsed >= GPU_WINDOW_S) {
    c.set("duty", round_nd(max2(CPU_DUTY_FLOOR, std::min(prev - 0.05, prev * limit.d() / avg)), 3));
    _gpu_adjusted = t;
  } else if (avg <= limit.d() - 2 && elapsed >= CPU_RECOVER_S && prev < 1.0) {
    c.set("duty", std::min(1.0, round_nd(prev + CPU_RECOVER_STEP, 3)));
    _gpu_adjusted = t;
  }
  c.set("active", c["duty"].d() < 1.0);
  if (c["duty"].d() != prev) changed();
  return V();
}

// Only claim a slowdown once a safe slice plan exists.
V Core::_gpu_cap_status() {
  if (!_gpu_jobs) return V();
  V c = gpu_cap;
  int count = 0;
  for (auto& j : _gpu_jobs.kv()) count += bool(_throttled[j.first.s()]["duty"]);
  c.set("slowed_jobs", c["active"] ? count : 0);
  c.set("unreachable", c["average_pct"].d() > c["limit_pct"].d() && (!count || c["duty"].d() <= CPU_DUTY_FLOOR));
  if (!c["active"]) c.set("action", "Watching GPU use.");
  else if (!count) c.set("action", "No managed GPU job can be slowed safely right now.");
  else if (c["unreachable"]) c.set("action", "GPU use is still high at the slowest safe job speed.");
  else c.set("action", fmt("Slowing %d Mac GPU job%s.", count, count == 1 ? "" : "s"));
  return V();
}

// ---------------------------------------------------------------- the fan limit
// Drive fan, CPU and GPU limits together through one safe throttle plan.
V Core::heat_tick(const V& t_) {
  V t = t_.is_null() ? u::now() : t_;
  _continue_leftovers();
  cpu_cap_tick(t);
  gpu_cap_tick(t);
  V h = heat, m = _heat, limit = fan_limit_rpm();
  h.set("limit_rpm", limit);
  bool cpu_on = cpu_cap["limit_pct"].d() > 0 || cpu_cap["active"];
  bool nothing_paused = m["paused"].is_bool() && !m["paused"];
  // (`above`: the limit was taken back while the fans were over it. Once more, so that the mark goes: nothing rests while it is there)
  if (limit.is_null() && m["above"].is_null() && !cpu_on && !gpu_cap["limit_pct"] && nothing_paused && h["status"].s() == "ok" && !h["level"] && !_throttled && !_tier3) return V();
  if (m["paused"].is_null()) m.set("paused", bool(_heat_paused()));      // after a start: jobs paused for heat are found in the database
  bool usable = !fans.is_null() && t.d() - fans["at"].d() <= HEAT_STALE_S && fans.get("ok", V(true));
  V rpm;
  if (usable) { rpm = V(0); bool first = true; for (auto& f : fans["fans"]) { rpm = first ? f["rpm"] : vmax(rpm, f["rpm"]); first = false; } }
  if (limit.is_null() || !mac_awake) {
    // no fan limit, or asleep: fan level goes to 0 (the CPU cap still syncs below when awake)
    m.update(V::obj({{"above", V()}, {"below", V()}, {"atlimit", V()}, {"nodata", V()}, {"suspended", false}}));
    if (h["level"]) _heat_level(0, t, limit.is_null() ? "the fan limit is off" : "the Mac is asleep");
    if (limit.is_null()) _heat_resume(t, "the fan limit was switched off", V(true));
    _heat_status(m["paused"] ? "cooling" : "ok", t);
    _throttle_sync(t);
    return V();
  }
  if (rpm.is_null()) {
    // No usable reading is neither "over" nor "quiet": the level stays where it is and no clock runs. After HEAT_NODATA_S
    // the limit is suspended, visibly, until readings return.
    m.update(V::obj({{"above", V()}, {"below", V()}, {"atlimit", V()}}));
    m.set("nodata", m["nodata"].or_(t));
    if (!m["suspended"] && t.d() - m["nodata"].d() >= HEAT_NODATA_S) {
      int min = (int)(HEAT_NODATA_S / 60);
      m.set("suspended", true);
      if (h["level"]) _heat_level(0, t, fmt("no fan readings for %d min", min));
      _heat_resume(t, fmt("fan readings unavailable for %d min", min), V(true));
      event(fmt("Fan readings unavailable for %d min; limit suspended: Mac jobs run at full speed, and jobs "
                "paused for the fans are resumed, until readings return", min), "warn", "claude", V(), V(), true);
    }
    _heat_status("no_readings", t);
    _throttle_sync(t);
    return V();
  }
  m.update(V::obj({{"nodata", V()}, {"suspended", false}}));
  m.set("above", lt(limit, rpm) ? m["above"].or_(t) : V());
  m.set("below", lt(rpm, fan_release_rpm(limit)) ? m["below"].or_(t) : V());
  m.set("atlimit", !lt(limit, rpm) ? m["atlimit"].or_(t) : V());
  double T = t.d();
  if (!m["above"].is_null() && T - m["above"].d() >= HEAT_OVER_S) {
    if (h["status"].s() != "over" && !h["level"])
      event(fmt("Fans over your limit (%lld RPM, limit %lld): slowing the Mac jobs that can be slowed", (long long)rpm.i(), (long long)limit.i()),
            "warn", "claude", V(), V(), true);
    _heat_status("over", t);
    int64_t level = h["level"].i();
    if (level == 0) _heat_level(3, t);              // cut fast: background priority and 50% duty at once
    else if (level < 5 && T - m["stepped"].d() >= HEAT_STEP_S) _heat_level((long long)level + 1, t);
    else if (level == 5 && T - max2(m["level5"].or_(t).d(), m["paused_at"].d()) >= HEAT_PAUSE_S) _heat_pause_one(t);
  } else {
    // recover slowly: one level down per HEAT_COOL_STEP_S under the release threshold, or HEAT_ATLIMIT_S at the limit
    if (h["level"]) {
      if (!m["below"].is_null() && T - max2(m["below"].d(), m["stepped"].d()) >= HEAT_COOL_STEP_S) _heat_level((long long)h["level"].i() - 1, t);
      else if (!m["atlimit"].is_null() && T - max2(m["atlimit"].d(), m["stepped"].d()) >= HEAT_ATLIMIT_S) _heat_level((long long)h["level"].i() - 1, t);
    }
    if (m["paused"]) {
      if (!m["below"].is_null() && T - max2(m["below"].d(), m["resumed"].d()) >= HEAT_RESUME_S)
        _heat_resume(t, "the fans are under your limit again");
      else if (!h["level"] && !m["atlimit"].is_null() && T - max2(max2(m["atlimit"].d(), m["resumed"].d()), m["stepped"].d()) >= HEAT_RESUME_S)
        _heat_resume(t, "the fans have stayed at or under your limit");
    }
    str status = h["level"] || m["paused"] ? "cooling" : "ok";
    if (status == "ok" && (h["status"].s() == "over" || h["status"].s() == "cooling"))
      event("Fans are back under your limit: Mac jobs run at full speed", "info", "claude", V(), V(), true);
    _heat_status(status, t);
  }
  _throttle_sync(t);
  return V();
}

V Core::_heat_status(const V& status, const V& t) {
  if (heat["status"] != status) {
    heat.update(V::obj({{"status", status}, {"since", t}}));
    changed();
  }
  return V();
}

V Core::_heat_level(const V& level_, const V& t, const V& why) {
  int level = (int)std::max<int64_t>(0, std::min<int64_t>(5, level_.i()));
  if (V(level) == heat["level"]) return V();
  heat.set("level", level);
  _heat.set("stepped", t);
  _heat.set("level5", level == 5 ? t : V());
  str a = level == 0 ? "Mac jobs run at full speed" : level == 1 ? "Mac jobs moved to background priority"
        : fmt("Mac jobs run %d%% of the time, at background priority", (int)std::nearbyint(HEAT_DUTY[level] * 100));
  heat.set("action", why ? a + " (" + why.s() + ")" : a);
  changed();
  return V();
}

// Jobs held for the fan limit, the most important first.
V Core::_heat_paused() {
  return db.q("SELECT j.id, j.label FROM jobs j LEFT JOIN sessions s ON s.id = j.session_id "
              "WHERE j.reason='heat' AND j.desired='paused' AND j.state IN ('paused','pausing','needs_relaunch') "
              "AND j.archived_at IS NULL "
              "ORDER BY COALESCE(s.priority, 2), j.created_at");
}

// Slowing everything was not enough: pause one Mac job, the least important and, among those, the newest. A user pause is
// never touched.
V Core::_heat_pause_one(const V& t) {
  _heat.set("paused_at", t);
  V pri = V::obj();
  for (auto& s : db.q("SELECT id, priority FROM sessions")) pri.set(s["id"].s(), s["priority"]);
  std::vector<V> cands;
  for (auto& j : active_jobs(V(false)))
    if ((j["state"].s() == "running" || j["state"].s() == "resuming") && j["desired"].s() == "running" && !j["exited"] && !j["relaunch_wait"] && !j["cancel_requested"])
      cands.push_back(j);
  if (cands.empty()) { heat.set("action", "every Mac job is slowed or paused; nothing more can be done"); return V(); }
  auto prio = [&](const V& j) { return pri[j["session_id"].s()].or_(V(2)).d(); };
  std::stable_sort(cands.begin(), cands.end(), [&](const V& a, const V& b) {
    double x = prio(a), y = prio(b);
    return x != y ? x > y : a["created_at"].d() > b["created_at"].d();
  });
  V j = cands[0];
  bool ask = _authority(j)[0].is_null();            // not a process mlp.py reported: its session has to pause it
  request_pause(j["id"], "heat");
  _heat.set("paused", true);
  const char* label = j["label"].c();
  heat.set("action", fmt("paused '%s'", label));
  event(fmt("Paused '%s': the fans are still over your limit with every job slowed%s. It resumes when they are quiet",
            label, ask ? "; its session was asked to pause it" : ""), "warn", "claude", j["session_id"], j["tab_id"], true, j["id"]);
  if (ask)
    outbox(j["session_id"], "command", V::obj({
      {"kind", "stop_job"}, {"job_id", j["id"]}, {"label", j["label"]}, {"reason", "heat"},
      {"text", fmt("The fans have been over the user's limit for minutes although every job was slowed. Please pause "
                   "'%s' now (save first) and report POST /jobs/%s/state {\"state\": \"paused\", \"reason\": \"heat\"}. "
                   "It is resumed (a job_change with desired running) when the fans are quiet.", label, j["id"].c())},
      {"at", u::now()}}));
  changed();
  return V();
}

// Resume what was paused for heat: one job per HEAT_RESUME_S of quiet fans (all at once would bring the heat straight back),
// or everything when the limit no longer applies.
V Core::_heat_resume(const V& t, const V& why, const V& everything) {
  V rows = _heat_paused();
  for (auto& j : rows) {
    try { request_resume(j["id"], why); } catch (ApiError&) {}
    if (!everything) break;
  }
  _heat.set("resumed", t);
  _heat.set("paused", bool(_heat_paused()));
  return V();
}

// ---------------------------------------------------------------- freezing
// Freeze a Mac job in place via SIGSTOP (no work lost, instant CPU drop), guarded by the watchdog so it can never be left
// stopped if the coordinator dies.
V Core::_freeze_job(const V& j, const V& kind, const V& pid_, const V& started, const V& extra_pids) {
  str jid = j["id"].s();
  if (_frozen.has(jid)) return true;
  if ((kind.s() != "group" && kind.s() != "pid") || started.is_null()) return false;
  if (kind.s() == "pid" && u::has_terminal(pid_)) return false;
  _throttle_release(jid, V(false));
  V extras = V::arr(), pid = (long long)pid_.i();
  for (auto& e : extra_pids) if (e[0] && !e[1].is_null() && !u::has_terminal(e[0])) extras.push(V::arr({(long long)e[0].i(), e[1]}));
  // registered in _frozen and the watchdog armed BEFORE the SIGSTOP, so that a crash in between still continues it
  _frozen.set(jid, V::obj({{"kind", kind}, {"pid", pid}, {"started", started}, {"extra", extras}, {"at", u::now()}}));
  if (!_watchdog_sync()) { _frozen.pop(jid); return false; }
  bool stopped = false;
  auto stop = [&](const V& k, const V& p, const V& st) {
    if (!_wd_note("s", k, p)) return false;
    str key = key_of(k.s(), p.i());
    _stopped_now.set(key, V::arr({k, p, st}));
    if (_throttle_signal(k, p, st, SIGSTOP)) { _stopped_now.set(key, V::arr({k, p, st, members_of(k, p)})); return true; }
    _stopped_now.pop(key);
    _wd_note("c", k, p);
    return false;
  };
  stopped = stop(kind, pid, started);
  if (stopped) for (auto& e : extras) stop("pid", e[0], e[1]);
  if (!stopped) {
    _frozen.pop(jid);
    _watchdog_sync();
    return false;
  }
  u::log("INFO", fmt("froze job %s (%s %lld)", jid.c_str(), kind.c(), (long long)pid.i()));
  changed();
  return true;
}

V Core::_unfreeze_job(const V& jid) {
  V fr = _frozen.pop(jid.s());
  if (fr.is_null()) return false;
  V who = V::arr({V::arr({fr["kind"], fr["pid"]})});
  for (auto& e : fr["extra"]) who.push(V::arr({"pid", e[0]}));
  _continue(who);
  _watchdog_sync();
  u::log("INFO", fmt("unfroze job %s (%s %lld)", jid.c(), fr["kind"].c(), (long long)fr["pid"].i()));
  changed();
  return true;
}

// A process that was held stopped is gone (somebody killed it), whatever its job says now: there is nothing left to hold. The
// original keeps the mark; here it would keep the ticks fast and the watchdog alive for ever.
V Core::_frozen_tick() {
  V held = _frozen.copy();
  for (auto& x : held.kv()) {
    const V& fr = x.second;
    bool gone = bool(_stop_target_gone(V::arr({fr["kind"], fr["pid"]}), fr["started"], _stopped_now[key_of(fr["kind"].s(), fr["pid"].i())][3]));
    for (auto& e : fr["extra"]) gone = gone && bool(_stop_target_gone(V::arr({"pid", e[0]}), e[1]));
    if (gone) _unfreeze_job(V(x.first));
  }
  if (!_wd.is_null() && !_frozen && !_throttled && !_tier3) _watchdog_sync();
  return V();
}

// How far the fan, CPU or GPU limit slows this job right now, 0-5. A job that is never stopped (started in a terminal) stays
// at 1: background priority.
V Core::throttle_of(const V& jid) {
  const V& rec = _throttled[jid.s()];
  if (rec.is_null()) return 0;
  int level = effective(*this, _gpu_jobs.has(jid.s())).level;
  return rec["duty"] || level < 2 ? level : 1;
}

V Core::throttle_reasons(const V& jid) {
  V r = V::arr();
  if (heat["level"]) r.push("fans");
  if (cpu_cap["active"] || (cpu_cap["limit_pct"] && cpu_cap["total_pct"].d() >= cpu_cap["limit_pct"].d() * 0.85)) r.push("CPU");
  if (gpu_cap["active"] && _gpu_jobs.has(jid.s())) r.push("GPU");
  return r;
}

// May this job be slowed? Running, resuming, or pausing (whatever the reason: a job stuck in pausing must not burn on
// unthrottled). Not one that is frozen, exited, cancelled or being stopped.
V Core::_throttle_ok(const V& j) {
  if (j["backend"].s() != "mac" || j["exited"] || j["cancel_requested"] || j["exit_after_save"]) return false;
  if (_frozen.has(j["id"].s())) return false;
  const str& st = j["state"].s();
  if (st == "running" || st == "resuming") return j["desired"].s() == "running";
  return st == "pausing";
}

// Is the process, or any member of the group, stopped right now by somebody else (the user, a debugger)?
// A stop of our own (_stopped_now) does not count. Can't tell: yes.
V Core::_stopped_by_other(const V& kind, const V& pid) {
  if (_stopped_now.has(key_of(kind.s(), pid.i()))) return false;
  V pids = kind.s() == "pid" ? V::arr({pid}) : u::group_members(pid);
  if (pids.is_null()) return true;
  for (auto& m : pids) {
    char st = px::stat_of((int)m.i());
    if (st == SSTOP || st < 0) return true;
  }
  return false;
}

// ---------------------------------------------------------------- Tier 3: unregistered heavy agent children
// Default: background priority only. Opt-in (throttle_agent_duty): duty cycling with a 50% floor, only for processes over
// 200% CPU for more than 30 s, never MCP/LSP servers, interactive shells and lock-sensitive tools.
V Core::_tier3_sync(const V& bg_on, const V& eff_duty, const V& t_) {
  double t = t_.d();
  V st = settings();
  // A test instance never picks up unrelated processes from the live Mac.
  bool discover = (heat_live && !conf.isolated) || _tier3_force;
  bool use_bg = bg_on && st.get("throttle_agent_children", V(true)) && discover;
  bool use_duty = use_bg && st.get("throttle_agent_duty", V(false)) && eff_duty.d() < 0.99;
  auto let_go = [&](const V& info) {
    if (info["duty"]) _continue(V::arr({V::arr({"pid", info["pid"]})}));
    if (info["bg"] && !info["was_bg"]) _taskpolicy(info["pid"], info["started"], false);
  };
  if (!use_bg) {
    if (_tier3) {
      V old = _tier3.copy();
      for (auto& x : old.kv()) let_go(x.second);
      _tier3 = V::obj();
      _tier3_procs.clear();
      _tier3_seen = V::obj();
    }
    cpu_cap.set("tier3_bg", 0);
    cpu_cap.set("tier3_sliced", 0);
    return V();
  }
  // Tier 1 pids and groups are excluded: Tier 3 never duplicates or fights Tier 1
  V ex_pids = V::arr(), ex_pgids = V::arr();
  for (auto& x : _throttled.kv()) {
    const V& rec = x.second;
    if (rec["kind"].s() == "group") ex_pgids.push(rec["pid"]);
    else { ex_pids.push(rec["pid"]); for (auto& k : rec["kids"]) ex_pids.push(k[0]); }
  }
  for (auto& x : _frozen.kv()) (x.second["kind"].s() == "group" ? ex_pgids : ex_pids).push(x.second["pid"]);
  V found = u::discover_agent_children(ex_pids, ex_pgids);
  V old = _tier3.copy();
  for (auto& x : old.kv()) {                        // dead, or no longer matching
    const V& f = found[ks(x.second["pid"])];
    if (!f.is_null() && same_start(f[1], x.second["started"])) continue;
    _tier3.pop(x.first.s());
    let_go(x.second);
    forget(_tier3_procs, (int)x.second["pid"].i());
    _tier3_seen.pop(ks(x.second["pid"]));
  }
  std::erase_if(_tier3_procs, [&](auto& e) { return !found.has(std::to_string(e.pid)); });
  V seen = V::obj();                                // (older than 30 s is the same as never)
  for (auto& x : _tier3_seen.kv()) if (t - x.second.d() <= 30.0) seen.set(x.first, x.second);
  _tier3_seen = seen;
  for (auto& x : found.kv()) {
    V pid = x.second[0], started = x.second[1];
    double cpu;
    if (!cpu_percent(_tier3_procs, (int)pid.i(), cpu)) continue;
    if (cpu >= TIER3_BG_CPU_PCT) _tier3_seen.set(x.first, t);
    str key = ks(x.second);
    if (t - _tier3_seen[x.first.s()].d() > 30.0) {
      V info = _tier3.pop(key);
      if (!info.is_null()) let_go(info);
      continue;
    }
    V info = _tier3[key];
    if (info.is_null()) {
      V b = u::proc_backgrounded(pid);
      bool was_bg = !(b.is_bool() && !b);
      bool applied = !was_bg && _taskpolicy(pid, started, true);
      info = _tier3.set(key, V::obj({{"pid", pid}, {"started", started}, {"was_bg", was_bg}, {"bg", applied}, {"duty", false}, {"hot_since", V()},
                                     {"tty", u::_is_interactive_tty_child(pid)}}));
    }
    info.set("hot_since", cpu >= TIER3_HOT_CPU_PCT ? info["hot_since"].or_(t) : V());
    bool want = use_duty && !info["tty"] && !info["hot_since"].is_null() && t - info["hot_since"].d() >= TIER3_HOT_HOLD_S && !_stopped_by_other("pid", pid);
    if (bool(info["duty"]) != want) {
      info.set("duty", want);
      if (!want) _continue(V::arr({V::arr({"pid", pid})}));
    }
  }
  int n_bg = 0, n_sliced = 0;
  for (auto& x : _tier3.kv()) { n_bg += x.second["bg"] || x.second["was_bg"]; n_sliced += bool(x.second["duty"]); }
  cpu_cap.set("tier3_bg", n_bg);
  cpu_cap.set("tier3_sliced", n_sliced);
  return V();
}

// ---------------------------------------------------------------- who is slowed, and how
// Global limits also apply to agent children. GPU pacing does not.
V Core::_throttle_sync(const V& t_) {
  double t = t_.is_null() ? u::now().d() : t_.d();
  Eff all = effective(*this, false);
  bool gpu_on = bool(gpu_cap["active"]);
  if (!all.bg && !gpu_on && !_throttled && !_tier3) {
    _gpu_cap_status();
    return V();
  }
  V want = V::obj();                                // job id -> [kind, pid, started]
  if (all.bg || gpu_on)
    for (auto& j : active_jobs(V(false))) {
      if (!all.bg && !_gpu_jobs.has(j["id"].s())) continue;
      if (!_throttle_ok(j)) continue;
      V a = _authority(j);
      if (a[0].is_null() || a[2].is_null()) continue;
      want.set(j["id"].s(), V::arr({a[0], a[1], a[2]}));
    }
  V now_throttled = _throttled.copy();
  for (auto& x : now_throttled.kv()) {
    const V &w = want[x.first.s()], &r = x.second;
    // (also: another process has taken the job over)
    if (w.is_null() || w[0] != r["kind"] || w[1] != r["pid"] || w[2] != r["started"]) _throttle_release(V(x.first), V(false));
  }
  bool do_desc_scan = t - _desc_scan_at.d() >= DESC_SCAN_S;
  if (do_desc_scan) _desc_scan_at = t;
  auto workers = [](const V& pid) { V l = V::arr(); for (auto& p : u::job_descendants(pid)) if (!u::has_terminal(p[0])) l.push(p); return l; };
  for (auto& x : want.kv()) {
    const str& jid = x.first.s();
    V kind = x.second[0], pid = x.second[1], started = x.second[2];
    bool is_pid = kind.s() == "pid";
    bool slicing = effective(*this, _gpu_jobs.has(jid)).duty < 0.99;
    V rec = _throttled[jid];
    if (rec.is_null()) {
      rec = _throttled.set(jid, V::obj({{"kind", kind}, {"pid", pid}, {"started", started}, {"bg", V::arr()}, {"nobg", V::arr()}, {"was_bg", V::arr()},
                                        {"duty", false}, {"stopped", false}, {"kids", V::arr()}, {"tty", is_pid && u::has_terminal(pid)}}));
      if (is_pid) rec.set("kids", workers(pid));
      changed();
    } else if (is_pid && do_desc_scan) {
      // rescanned every 5 s, so that late-forked workers (a DataLoader's, say) are caught
      V old = rec["kids"], kids = workers(pid), gone = V::arr();
      for (auto& p : old) if (!kids.contains(p)) gone.push(V::arr({"pid", p[0]}));
      if (gone) _continue(gone);
      rec.set("kids", kids);
    }
    _bg_apply(rec);
    // (never a process, or a group with a member, that somebody else has stopped: our SIGCONT at the end of the slice
    // would undo their stop)
    bool duty = slicing && !rec["tty"] && !_stopped_by_other(kind, pid);
    if (bool(rec["duty"]) != duty) {
      rec.set("duty", duty);
      changed();
      if (!duty) {                                  // back at level 1: out of the plan first, then continued
        _throttle_plan();
        V who = V::arr({V::arr({kind, pid})});
        for (auto& k : rec["kids"]) who.push(V::arr({"pid", k[0]}));
        _continue(who);
      }
    }
  }
  _tier3_sync(all.bg, all.duty, t);
  // The plan is enabled only once a watchdog for exactly these processes is armed. If it cannot be armed, nothing is sliced
  // (background priority stays); it is tried again with the next tick.
  if (!_watchdog_sync()) {
    for (auto& x : _throttled.kv()) if (x.second["duty"]) { V r = x.second; r.set("duty", false); changed(); }
    for (auto& x : _tier3.kv()) { V i = x.second; i.set("duty", false); }
  }
  _throttle_plan();
  V cont = V::arr();
  for (auto& x : _throttled.kv()) if (!x.second["duty"]) {
    cont.push(V::arr({x.second["kind"], x.second["pid"]}));
    for (auto& k : x.second["kids"]) cont.push(V::arr({"pid", k[0]}));
  }
  _continue(cont);
  _gpu_cap_status();
  return V();
}

// One timer per distinct run fraction: a GPU job may need a smaller one than its CPU-only neighbour, and agent children have
// their own floor. -> throttle_plan: [duty, [[kind, pid, started], ...], duty, [...], ...], the smallest duty first, or None
V Core::_throttle_plan() {
  std::vector<std::pair<V, double>> targets;
  auto add = [&](const V& key, double duty, bool lower) {
    for (auto& t : targets) if (t.first == key) { if (lower) t.second = std::min(duty, t.second); return; }
    targets.emplace_back(key, std::min(duty, 1.0));
  };
  for (auto& x : _throttled.kv()) {
    V rec = x.second;
    if (!rec["duty"]) continue;
    double duty = effective(*this, _gpu_jobs.has(x.first.s())).duty;
    if (duty >= 0.99) continue;
    rec.set("stopped", true);
    add(V::arr({rec["kind"], rec["pid"], rec["started"]}), duty, true);
    if (rec["kind"].s() == "pid") for (auto& k : rec["kids"]) add(V::arr({"pid", k[0], k[1]}), duty, true);
  }
  double global = effective(*this, false).duty;
  if (global < 0.99)
    for (auto& x : _tier3.kv()) if (x.second["duty"]) add(V::arr({"pid", x.second["pid"], x.second["started"]}), max2(TIER3_DUTY_FLOOR, global), false);
  std::map<double, V> groups;
  for (auto& t : targets) groups[t.second].push(t.first);
  V plan = V::arr();
  for (auto& g : groups) { plan.push(g.first); plan.push(g.second); }
  throttle_plan = plan ? plan : V();
  return V();
}

// SIGCONT to those of `who` [[kind, pid], ...] that this coordinator has stopped and not continued yet, and to nothing else.
// One stays outstanding until its SIGCONT has gone out or it has verifiably exited (it is tried again with every tick). Which of
// the two is asked first: the number of one that has exited may be another program's by now, stopped by somebody else.
V Core::_continue(const V& who) {
  for (auto& w : who) {
    str key = key_of(w);
    V st = _stopped_now[key];
    if (st.is_null()) continue;
    V gone = _stop_target_gone(st, st[2], st[3]);     // (None: it cannot be told right now)
    if (gone.is_null()) continue;
    if (gone || _throttle_signal(st[0], st[1], st[2], SIGCONT)) {
      _stopped_now.pop(key);
      _wd_note("c", st[0], st[1]);
    }
  }
  return V();
}

// Has the process (group) stopped as `key` verifiably exited, so that nothing is left to continue? None: it cannot be told.
// A number is given to another program only when neither a process nor a group has it any more. So a group is still the one that
// was stopped if its leader is, or, without a leader, if one of its `members` [[pid, started], ...] of that moment is still in it.
V Core::_stop_target_gone(const V& key, const V& started, const V& members) {
  if (started.is_null()) return false;
  const str leader = u::proc_state(key[1], started).s();
  if (key[0].s() != "group") return leader == "unknown" ? V() : V(leader == "dead");
  V now = u::group_who(key[1]);
  if (now.is_null()) return V();
  if (now.empty()) return true;
  if (leader != "dead") return leader == "unknown" ? V() : V(false);
  char st = px::stat_of((int)key[1].i());
  if (st != 0 && st != SZOMB) return st < 0 ? V() : V(true);      // (that number is another process's now)
  if (!members) return false;
  for (auto& m : now) if (members.contains(m)) return false;
  return true;
}

// Every tick: a process that is still stopped by this coordinator although it is in no slice and not frozen (its SIGCONT
// failed) is continued again.
V Core::_continue_leftovers() {
  if (!_stopped_now) return V();
  V keep = V::obj();
  for (size_t i = 1; i < throttle_plan.size(); i += 2) for (auto& t : throttle_plan.at(i)) keep.set(key_of(t), V(true));
  for (auto& x : _frozen.kv()) {
    keep.set(key_of(x.second["kind"].s(), x.second["pid"].i()), V(true));
    for (auto& e : x.second["extra"]) keep.set(key_of("pid", e[0].i()), V(true));
  }
  V left = V::arr();
  for (auto& x : _stopped_now.kv()) if (!keep.has(x.first.s())) left.push(x.second);
  if (left) _continue(left);
  return V();
}

// Background priority for the job's process (and descendants), or for every member of its group, each process once. One that
// is at background priority already was put there by somebody else: it is left as it is, now and when the job is let go.
V Core::_bg_apply(const V& rec) {
  V procs = V::arr();
  if (rec["kind"].s() == "pid") { procs.push(V::arr({rec["pid"], rec["started"]})); procs.extend(rec["kids"]); }
  else for (auto& p : u::group_members(rec["pid"])) procs.push(V::arr({p, u::proc_started(p)}));
  V bg = rec["bg"], nobg = rec["nobg"], was_bg = rec["was_bg"];
  for (V l : {bg, nobg, was_bg}) std::erase_if(l.mut(), [](const V& p) { return u::proc_state(p[0], p[1]).s() == "dead"; });
  for (auto& p : procs) {
    if (p[1].is_null() || bg.contains(p) || nobg.contains(p) || was_bg.contains(p)) continue;
    V b = u::proc_backgrounded(p[0]);
    if (!b.is_bool() || b) was_bg.push(p);          // backgrounded by somebody else, or it cannot be told
    else if (_taskpolicy(p[0], p[1], true)) bg.push(p);
    else nobg.push(p);                              // (not tried again every 2 s)
  }
  return V();
}

// Background priority on, or undone, for one process of a job being slowed, and only if the pid still is that process.
// This is the one system call `taskpolicy -b/-B -p pid` makes for it.
V Core::_taskpolicy(const V& pid, const V& started, const V& on) {
  int64_t p = pid.i();
  if (p <= 1 || p == getpid() || p == getppid() || started.is_null()) return false;
  if (!same_start(u::proc_started(pid), started)) return false;
  return setpriority(PRIO_DARWIN_PROCESS, (id_t)p, on ? PRIO_DARWIN_BG : 0) == 0;
}

// Stop slowing a job: out of the slice plan first, then SIGCONT if (and only if) this coordinator has it stopped at this
// moment, whatever has become of the job; then the background priority undone for exactly the processes this coordinator
// moved there.
V Core::_throttle_release(const V& jid, const V& sync) {
  V rec = _throttled.pop(jid.s());
  if (rec.is_null()) return V();
  _throttle_plan();
  V who = V::arr({V::arr({rec["kind"], rec["pid"]})});
  for (auto& k : rec["kids"]) who.push(V::arr({"pid", k[0]}));
  _continue(who);
  for (auto& p : rec["bg"]) _taskpolicy(p[0], p[1], false);
  if (sync) _watchdog_sync();
  changed();
  return V();
}

// Level 0 at once, everything slowed continued and back at normal priority (sleep, shutdown). On shutdown
// (including_frozen) frozen jobs are continued too, so nothing is ever left stopped.
V Core::heat_release_all(const V& why, const V& including_frozen) {
  if (heat["level"]) _heat_level(0, u::now(), why);
  _heat.update(V::obj({{"above", V()}, {"below", V()}, {"atlimit", V()}}));
  cpu_cap.update(V::obj({{"active", false}, {"duty", 1.0}, {"unreachable", false}, {"action", ""}, {"tier3_bg", 0}, {"tier3_sliced", 0}}));
  _reset_gpu_cap();
  V jobs = _throttled.copy(), agents = _tier3.copy();
  for (auto& x : jobs.kv()) _throttle_release(V(x.first), V(false));
  for (auto& x : agents.kv()) {
    if (x.second["duty"]) _continue(V::arr({V::arr({"pid", x.second["pid"]})}));
    if (x.second["bg"] && !x.second["was_bg"]) _taskpolicy(x.second["pid"], x.second["started"], false);
  }
  _tier3 = V::obj();
  _tier3_procs.clear();
  _tier3_seen = V::obj();
  throttle_plan = V();
  if (including_frozen) {
    V fr = _frozen.copy();
    for (auto& x : fr.kv()) _unfreeze_job(V(x.first));
    V left = V::arr();
    for (auto& x : _stopped_now.kv()) left.push(x.second);
    _continue(left);
  } else _continue_leftovers();
  _watchdog_sync();
  return V();
}

V Core::heat_shutdown() { return heat_release_all("the coordinator is stopping", true); }

// ---------------------------------------------------------------- the slices
// The targets of a slice (or of one group of it) are continued. A job frozen meanwhile stays: the old slice must never undo
// that pause.
V Core::_finish_slice(const V& targets) {
  V held = V::obj(), who = V::arr();
  for (auto& x : _frozen.kv()) {
    held.set(key_of(x.second["kind"].s(), x.second["pid"].i()), V(true));
    for (auto& e : x.second["extra"]) held.set(key_of("pid", e[0].i()), V(true));
  }
  for (auto& t : targets) {
    str key = key_of(t);
    const V& st = _stopped_now[key];
    if (!held.has(key) && !st.is_null() && st[2] == t[2]) who.push(t);
  }
  return _continue(who);
}

// One slice of HEAT_SLICE_S: all targets stopped together, then each group continued at its own point, then everything runs.
double Core::_slice_step() {
  Slice& s = _slice;
  try {
    if (s.next == -1) {
      s.plan = throttle_plan;
      if (!s.plan) return -1;
      s.all = V::arr();
      for (size_t i = 1; i < s.plan.size(); i += 2) s.all.extend(s.plan.at(i));
      for (auto& t : s.all) {
        const V &kind = t[0], &pid = t[1], &started = t[2];
        if (!in_plan(throttle_plan, t)) continue;   // released meanwhile
        // Mixed limits can add one target and remove another in the same sync: a watchdog that is still the one for the
        // old plan cannot protect a new target.
        if (heat_live && (!_wd_sig || !_wd_sig[0].contains(t))) continue;
        if (_stopped_by_other(kind, pid) || !_wd_note("s", kind, pid)) continue;
        str key = key_of(t);
        _stopped_now.set(key, V::arr({kind, pid, started}));
        if (_throttle_signal(kind, pid, started, SIGSTOP)) _stopped_now.set(key, V::arr({kind, pid, started, members_of(kind, pid)}));
        else {
          _stopped_now.pop(key);
          _wd_note("c", kind, pid);
        }
      }
      s.remaining = 1.0;
      s.next = (int)s.plan.size() - 2;
    } else if (s.next >= 0) {
      _finish_slice(s.plan[s.next + 1]);
      s.remaining = s.plan[s.next].d();
      s.next -= 2;
      if (s.next < 0) {
        _finish_slice(s.all);
        s.next = -3;
        return HEAT_SLICE_S * s.plan[0].d();
      }
    } else {                                        // the part in which all of them run is over
      s.next = -1; s.plan = V(); s.all = V();
      return -1;
    }
    return HEAT_SLICE_S * (s.remaining - s.plan[s.next].d());
  } catch (...) {
    V all = s.all;
    s.next = -1; s.plan = V(); s.all = V();
    try { _finish_slice(all); } catch (...) {}
    throw;
  }
}

void Core::_slice_run() {
  str err = "error";
  try {
    double wait = _slice_step();
    if (wait < 0) wait = _slice_step();             // that slice is over: the next one, while there is a plan
    if (wait >= 0) { loop::after(wait, [this] { _slice_run(); }, 0); return; }
    err.clear();
  }
  catch (std::exception& e) { err = e.what(); }
  catch (ApiError& e) { err = e.msg; }
  catch (BadInput& e) { err = e.msg; }
  if (!err.empty()) {
    u::log("ERROR", "fan limit slices: " + err);
    V all = _slice.all;                             // (the timer could not be set)
    _slice.next = -1; _slice.plan = V(); _slice.all = V();
    try { _finish_slice(all); } catch (...) {}
  }
  _slice.running = false;
}

void Core::throttle_kick() {
  if (!throttle_plan || _slice.running) return;
  _slice.running = true;
  _slice_run();
}

V Core::throttle_cycle() {                          // one complete slice, blocking: for tests
  double wait = _slice_step();
  if (wait < 0) return false;
  for (; wait >= 0; wait = _slice_step()) usleep((useconds_t)(wait * 1e6));
  return true;
}

// The second and last place where the coordinator sends a signal, and it sends only SIGSTOP and SIGCONT. kind/pid/started
// come from _authority: a process group this coordinator started ("group": signalled as a group) or the pid mlp.py reported
// as its own ("pid": that process alone). SIGSTOP goes out only if the pid still is that process (same creation time; for a
// group: its leader, still our own child, with members left). SIGCONT goes to exactly what was stopped, whatever has happened to
// the job since; _continue has made sure that it is still there. Never signalled: pid <= 1, the coordinator, its parent, its own group.
V Core::_throttle_signal(const V& kind, const V& pid_, const V& started, const V& sig_) {
  int sig = (int)sig_.i();
  bool group = kind.s() == "group";
  if ((sig != SIGSTOP && sig != SIGCONT) || (!group && kind.s() != "pid") || !pid_.is_num()) return false;
  int64_t p = pid_.i();
  if (p <= 1 || p > INT_MAX || p == getpid() || p == getppid() || p == getpgrp()) return false;
  pid_t pid = (pid_t)p;
  if (sig == SIGSTOP) {
    if (started.is_null()) return false;
    if (group) {
      if (u::proc_state(pid_, started).s() != "alive" && px::stat_of(pid) != SZOMB) return false;
      V left = u::group_members(pid_);
      if (!left || left.contains(V((int)getpid()))) return false;
    } else if (!same_start(u::proc_started(pid_), started)) return false;
  }
  return (group ? killpg(pid, sig) : kill(pid, sig)) == 0;
}

// ---------------------------------------------------------------- the watchdog
// If the coordinator dies while a process is stopped (kill -9, a crash), nobody would continue it. So while anything is slowed,
// a tiny /bin/sh waits on a pipe from the coordinator. Before every SIGSTOP the coordinator writes "s <kind> <pid>" to it, and
// "c <kind> <pid>" once that process has been continued (or has exited). The pipe closing without the word "x" means the
// coordinator is gone: it then sends SIGCONT to what is stopped at that moment, and only that, and undoes the background
// priority. It knows every process by pid AND start time (as `ps -o lstart=` prints it).
//
// targets: [[kind, pid, start time]] being stopped in slices (a group: its leader); bg: [[pid, start time]] moved to background
// priority; stopped: [[kind, pid]] stopped right now (the new watchdog starts out knowing them); extra: [[kind, pid, start
// time]] still stopped although in no slice now. -> {"pid", "fd"}. Throws if a target's identity cannot be established (then
// nothing may be sliced); an extra one that has exited meanwhile needs nothing and is left out.
V Core::_watchdog_spawn(const V& targets, const V& bg, const V& stopped, const V& extra) {
  V everything = targets.copy(), members = V::obj(), ask = V::arr();
  everything.extend(extra);
  for (auto& t : everything) {
    ask.push(t[1]);
    if (t[0].s() == "group") {                      // its members, each by its own identity, for when the leader is gone
      V m = V::arr();
      for (auto& p : u::group_members(t[1])) if (p != t[1]) m.push(p);
      members.set(ks(t[1]), m);
      ask.extend(m);
    }
  }
  for (auto& p : bg) ask.push(p[0]);
  V seen = u::ps_lstart(ask);
  str sh = "same() { [ \"$(echo $(TZ=UTC LC_ALL=C /bin/ps -o lstart= -p \"$1\" 2>/dev/null))\" = \"$2\" ]; }\n";
  for (auto& s : stopped) if (s[1].i() > 1) sh += fmt("o_%lld=1\n", (long long)s[1].i());
  sh += "while read op k p; do\n"
        "  [ \"$op\" = x ] && exit 0\n"
        "  case \"$p\" in \"\"|*[!0-9]*) continue ;; esac\n"
        "  case \"$op\" in s) eval \"o_$p=1\" ;; c) eval \"o_$p=\" ;; esac\n"
        "done\n";
  size_t n = 0;
  auto cont = [&](long long flag, long long who, const char* dash) {
    sh += fmt("[ -n \"$o_%lld\" ] && same %lld '%s' && kill -s CONT -- %s%lld 2>/dev/null\n", flag, who, seen[std::to_string(who)].c(), dash, who);
  };
  for (auto& t : everything) {
    long long pid = t[1].i();
    bool must = n++ < targets.size(), known = seen.has(std::to_string(pid));
    if (pid <= 1) continue;
    // one that waits for its SIGCONT and cannot be looked at now: the watchdog there is knows it, so that one stays (this one would let it go)
    auto missed = [&] { return must || !(t[2].is_null() || bool(_stop_target_gone(t, t[2], _stopped_now[key_of(t)][3]))); };
    if (t[0].s() == "group") {
      // the leader still there and still the same process: the group id is this job's group, and every member is continued
      // at once; otherwise each member known by its identity
      if (known) cont(pid, pid, "-");
      for (auto& m : members[std::to_string(pid)]) if (m.i() > 1 && seen.has(ks(m))) { known = true; cont(pid, m.i(), ""); }
      if (!known && missed()) throw std::runtime_error(fmt("no process of group %lld could be identified", pid));
    } else if (!known) {
      if (missed()) throw std::runtime_error(fmt("process %lld could not be identified", pid));
    } else cont(pid, pid, "");
  }
  for (auto& p : bg) {
    long long pid = p[0].i();
    if (pid > 1 && seen.has(std::to_string(pid)))   // (one that has exited needs nothing undone)
      sh += fmt("same %lld '%s' && %s -B -p %lld 2>/dev/null\n", pid, seen[std::to_string(pid)].c(), TASKPOLICY, pid);
  }
  sh += "exit 0";

  int fd[2];
  if (pipe(fd) != 0) throw std::runtime_error("the watchdog's pipe");
  for (int& f : fd) {
    if (f < 3) { int g = fcntl(f, F_DUPFD_CLOEXEC, 3); close(f); f = g; }
    fcntl(f, F_SETFD, FD_CLOEXEC);                  // no other child may hold the write end: the shell would never see it close
  }
  bool deaf = fcntl(fd[1], F_SETFL, O_NONBLOCK) || fcntl(fd[1], F_SETNOSIGPIPE, 1);      // (a pipe that blocks would stop everybody)
  posix_spawn_file_actions_t fa;
  posix_spawnattr_t at;
  sigset_t none, every;
  sigemptyset(&none); sigfillset(&every);
  int e = fd[0] < 0 || fd[1] < 0 || deaf ? EMFILE : 0;
  auto ok = [&](int r) { if (!e) e = r; };
  if (posix_spawn_file_actions_init(&fa)) fa = nullptr, ok(ENOMEM);
  if (posix_spawnattr_init(&at)) at = nullptr, ok(ENOMEM);
  if (!e) {
    ok(posix_spawn_file_actions_adddup2(&fa, fd[0], 0));
    ok(posix_spawn_file_actions_addopen(&fa, 1, "/dev/null", O_WRONLY, 0));
    ok(posix_spawn_file_actions_addopen(&fa, 2, "/dev/null", O_WRONLY, 0));
    ok(posix_spawnattr_setflags(&at, POSIX_SPAWN_SETSID | POSIX_SPAWN_CLOEXEC_DEFAULT | POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETSIGMASK));
    ok(posix_spawnattr_setsigmask(&at, &none));
    ok(posix_spawnattr_setsigdefault(&at, &every));
  }
  const char* argv[] = {"/bin/sh", "-c", sh.c_str(), nullptr};
  pid_t pid;
  if (!e) e = posix_spawn(&pid, "/bin/sh", &fa, &at, (char* const*)argv, environ);
  if (fa) posix_spawn_file_actions_destroy(&fa);
  if (at) posix_spawnattr_destroy(&at);
  close(fd[0]);
  if (e) { close(fd[1]); throw std::runtime_error(fmt("the watchdog could not be started: %s", strerror(e))); }
  return V::obj({{"pid", (int)pid}, {"fd", fd[1]}});
}

// Tell the watchdog that (kind, pid) is about to be stopped ("s") or has been continued ("c"). -> False when it cannot be
// told: the real coordinator then stops nothing (without helpers, heat_live False, there is nothing to tell).
V Core::_wd_note(const V& op, const V& kind, const V& pid) {
  if (_wd.is_null()) return !heat_live;
  if (wd_dead(_wd)) return false;
  str line = fmt("%s %s %lld\n", op.c(), kind.c(), (long long)pid.i());
  return write((int)_wd["fd"].i(), line.data(), line.size()) == (ssize_t)line.size();
}

V Core::_watchdog_retire(const V& p_) {
  if (p_.is_null()) return V();
  V p = p_;
  int fd = (int)p["fd"].i();
  while (write(fd, "x\n", 2) < 0 && errno == EINTR) {}     // (closed without it, it would let go of everything, also of what the next one now holds)
  close(fd);
  if (!wd_dead(p)) try { loop::on_exit((int)p["pid"].i(), [](int) {}); } catch (...) {}      // (it exits at once; Python waited for it)
  return V();
}

// One watchdog for exactly what is slowed now: what is about to be sliced, with the members of groups, what was moved to
// background priority, and whatever is still stopped outside the plan. A new one is armed first, then the old one is retired.
// One that has died is replaced. -> True when what is to be sliced is covered (always without helpers: heat_live is False);
// False when the new watchdog could not be started: then the old one stays, and the caller slices nothing.
V Core::_watchdog_sync() {
  if (!heat_live && _wd.is_null()) return true;
  V targets = V::arr(), groups = V::arr(), bg = V::arr(), extra = V::arr();
  if (heat_live) {
    for (auto& x : _throttled.kv()) {
      const V& r = x.second;
      if (r["duty"]) {
        targets.push(V::arr({r["kind"], r["pid"], r["started"]}));
        if (r["kind"].s() == "pid") for (auto& k : r["kids"]) targets.push(V::arr({"pid", k[0], k[1]}));
      }
      bg.extend(r["bg"]);
    }
    for (auto& x : _tier3.kv()) {
      if (x.second["duty"]) targets.push(V::arr({"pid", x.second["pid"], x.second["started"]}));
      if (x.second["bg"] && !x.second["was_bg"]) bg.push(V::arr({x.second["pid"], x.second["started"]}));
    }
    for (auto& x : _frozen.kv()) {
      targets.push(V::arr({x.second["kind"], x.second["pid"], x.second["started"]}));
      for (auto& e : x.second["extra"]) targets.push(V::arr({"pid", e[0], e[1]}));
    }
  }
  sort_unique(targets);
  sort_unique(bg);
  for (auto& t : targets) if (t[0].s() == "group") groups.push(V::arr({t[1], u::group_members(t[1]).or_(V::arr())}));
  if (heat_live)
    for (auto& x : _stopped_now.kv()) {
      bool planned = false;
      for (auto& t : targets) planned = planned || (t[0] == x.second[0] && t[1] == x.second[1]);
      if (!planned) extra.push(V::arr({x.second[0], x.second[1], x.second[2]}));
    }
  sort_unique(extra);
  V sig = V::arr({targets, groups, bg, extra});
  if (_wd_sig == sig && (_wd.is_null() || !wd_dead(_wd))) return true;
  V fresh;
  if (targets || bg || extra) {
    V stopped = V::arr();
    for (auto& x : _stopped_now.kv()) stopped.push(x.second);
    try { fresh = _watchdog_spawn(targets, bg, stopped, extra); }
    catch (std::exception& e) { u::log("ERROR", str("fan limit watchdog: ") + e.what()); return false; }
  }
  V old = _wd;
  _wd = fresh;
  _wd_sig = sig;
  _watchdog_retire(old);
  return true;
}
