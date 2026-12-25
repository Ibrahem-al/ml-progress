// The coordinator core. Every method has the name and the parameter order of its Python counterpart in coordinator/core.py;
// what only this program has is in the "extra" blocks at the end of struct Core.
#pragma once
#include "v.h"
#include "db.h"
#include "conf.h"
#include <map>
#include <memory>
#include <unordered_map>

struct Core;
// ---------------------------------------------------------------- module-level functions of core.py
namespace u {
V check_instance();
V _url_param_secret(const V& name, const V& value);
V _url_params(const V& part, const V& fragment = V(false));
V machine_names(const V& refresh = V(false));
V now();
V proc_started(const V& pid);
V proc_state(const V& pid, const V& started);
V group_members(const V& pgid);
V has_terminal(const V& pid);
V proc_backgrounded(const V& pid);
V proc_footprint(const V& pid);
V ps_lstart(const V& pids);
V job_descendants(const V& pid);
V _is_interactive_tty_child(const V& p);
V _is_mcp_or_lsp(const V& p, const V& root_pids);
V discover_agent_children(const V& exclude_pids = V::arr(), const V& exclude_pgids = V::arr());
V lease_sized(const V& l);
V new_id(const V& prefix);
V src(const V& v, const V& default_ = V("claude"));
V text(const V& v, const V& limit = V(4000));
V scrub_text(const V& v);
V job_explanation(const V& value, const V& label);
int ram_reserve_gb(double ram_bytes);              // memory that always stays free, unless the user sets another number: an eighth of what there is, 2 to 8 GB
V redact(const V& v);
V redact_json_text(const V& v);
V _redact_nested(const V& v);
V redact_repr_text(const V& v);
V scalar(const V& v, const V& limit = V(1000));
V as_list(const V& v, const V& what);
V clean_idea(const V& b);
V clean_plan_item(const V& s);
V clean_health_item(const V& r, const V& checked_at = V());
V clean_baseline(const V& d);
V clean_spec(const V& kind, const V& spec);
V public_spec(const V& kind, const V& spec);
V fnum(const V& v, const V& default_ = V());
double mono();                     // time.monotonic() (+ test clock offset). On macOS it stops during sleep: CLOCK_UPTIME_RAW
extern double clock_offset;        // tests only (/_test): added to now() and mono()
extern double wall_offset;         // tests only (/_test wall_add): added to now() only, like a sleep of the Mac
V group_who(const V& pgid);         // group_members with the creation time of each: [[pid, started], ...], or None
bool utf8(const str& s);            // is all of it valid UTF-8? Whatever comes from outside is asked, or put right (utf8_fix), before it is kept
// Ordinary files only, and never a wait: opening a named pipe would hold everybody up until somebody writes to it. -1 / false: see errno (EFTYPE: no file)
int open_file(const str& path);
bool read_file(const str& path, size_t max, str& out);                      // more than `max` bytes: EFBIG
bool write_file(const str& path, const str& tmp, const str& data, bool* renaming = nullptr);     // through a new file `tmp` beside it: it is there whole, or as it was
void log(const char* level, const str& msg);      // LOG.info / warning / error -> logs/coordinator.log (stderr), same line format
}  // namespace u

struct Core {
  DB& db;                          // the one read/write connection
  DB& rdb;                         // the read-only connection (self.rdb)
  bool dirty = true;               // state changed -> SSE broadcast (set through changed())
  str hostname;
  explicit Core(DB& db, DB& rdb);  // Core.__init__  (records.cpp)

  // ------------------------------------------------------------ state (self.*). dicts are V::obj, sets are V::obj {key: true}
  // (int keys are written as decimal strings), tuples are lists; numbers and bools are plain V.
  V _process_db;
  V started_at;
  V relay_dirty;
  V mac_awake;
  V _asleep_mono;
  V last_wake_at;
  V mac;
  V mac_history;
  V guard;
  V _target;
  V _guard_asked;
  V _stops;
  V _wrapper_exits;
  V groups;
  V _self_pids;
  V _owed;
  V _relaunch_why;
  V _relaunching;
  V _housekept_at;
  V _guard_bad;
  V _guard_good;
  V _guard_ram;
  V guard_trip_samples;
  V guard_clear_samples;
  V guard_clear_margin_gb;
  V pending_kaggle;
  V _rss;
  V _drain_seen;
  V _drains_ok;
  V _metric_seen;
  V secrets;
  V _flag_last;
  V publish;
  V _settings;
  // (the ..._before of the original: here the last id that is before the line. The line itself can be one more than the highest number an id can have)
  int64_t legacy_events = -1;
  V legacy_rows_before;
  int64_t legacy_metrics = -1;
  int64_t quoted_events = -1;
  V boundary;  // metrics, recaps: the last id before it
  static bool before(const V& id, int64_t last) { return !lt(V((long long)last), id); }
  V children;
  V _doc_step;
  V fans;
  V fan_min;
  V heat;
  V _heat;
  V _throttled;
  V throttle_plan;
  V _stopped_now;
  V heat_live;
  V _wd_sig;
  V _lease_local;
  V cpu_cap;
  V _cpu_cap;
  V gpu_cap;
  V _gpu_jobs;
  V _gpu_samples;
  V _gpu_adjusted;
  V _frozen;
  V _tier3;
  V _tier3_seen;
  V _desc_scan_at;

  // ------------------------------------------------------------ methods
  V drains_ok();
  void set_drains_ok(const V& n);
  V _guard_target();
  void set__guard_target(const V& v);
  V changed();
  V settings();
  V update_settings(const V& patch);
  V _private_owner(const V& session_id = V(), const V& tab_id = V(), const V& job_id = V());
  V event(const V& msg, const V& level = V("info"), const V& source = V("claude"), const V& session_id = V(), const V& tab_id = V(), const V& private_ = V(false), const V& job_id = V(), const V& inputs_from = V());
  V outbox(const V& session_id, const V& kind, const V& payload);
  V session(const V& sid, const V& must = V(true));
  V tab(const V& tid, const V& must = V(true));
  V job(const V& jid, const V& must = V(true));
  V active_jobs(const V& cloud = V(), const V& backend = V(), const V& include_archived = V(false));
  V register_session(const V& b);
  V heartbeat(const V& sid, const V& b);
  V inbox(const V& sid, const V& peek = V(true));
  V _superseded(const V& c);
  V public_settings_for_sessions();
  V end_session(const V& sid);
  V set_priority(const V& sid, const V& pr);
  V add_note(const V& sid, const V& text);
  V add_command(const V& sid, const V& b);
  V pause_session(const V& sid, const V& reason = V("user"));
  V resume_session(const V& sid);
  V set_capacity(const V& c);
  V create_tab(const V& b);
  V tab_set(const V& tid, const V& field, const V& value);
  V set_idea(const V& tid, const V& b);
  V set_plan(const V& tid, const V& b);
  V set_health(const V& tid, const V& b);
  V set_facts(const V& tid, const V& b);
  V add_recap(const V& tid, const V& b);
  V add_decision(const V& b);
  V add_event(const V& b);
  V add_metrics(const V& b);
  V insert_metric(const V& m);
  V add_version(const V& b);
  V add_baseline(const V& b);
  V upsert_panel(const V& b);
  V create_job(const V& b);
  V explain_job(const V& jid, const V& b);
  static V clean_cwd(const V& v);
  V control(const V& j);
  V _job_update(const V& j, const V& fields, const V& note = V(), const V& level = V("info"), const V& source = V("claude"), const V& private_ = V(false));
  V _liveness(const V& j);
  V _alive(const V& j);
  V _adopt_running_jobs();
  V _group_state(const V& jid);
  V _gone(const V& j);
  V _lingering(const V& j);
  V _linger_fields(const V& j, const V& b, const V& f);
  V _linger_flag(const V& j);
  V _linger_tick();
  V _proc_stopped(const V& j);
  V _pid_fields(const V& j, const V& b);
  V _attached(const V& jid, const V& pid, const V& started);
  V _detach(const V& other, const V& jid, const V& pid);
  V _authority(const V& j);
  static V reporterless(const V& j);
  V archive_orphans(const V& dry_run = V(false));
  V restore_archived(const V& jid, const V& actor = V("user"));
  V archived_listen_jobs();
  static V _refuse_archived(const V& j);
  V request_pause(const V& jid, const V& reason = V("user"), const V& exit_after_save = V(false));
  V request_stop(const V& jid, const V& reason = V("user"));
  static V reason_words(const V& r);
  V request_resume(const V& jid, const V& actor = V("user"));
  V relaunch_tick(const V& only = V());
  V _relaunch(const V& j);
  V _relaunch_admit(const V& j);
  static V _mac_jobs_words(const V& n);
  V _private_inputs(const V& backend, const V& skip = V());
  V _never_fits(const V& l);
  V launch_mac_job(const V& j);
  static V kaggle_target(const V& cmd);
  V kaggle_push(const V& jid, const V& gen = V());
  static V kaggle_own_output(const V& folder, const V& slug = V());
  V _kaggle_blocked(const V& j);
  V kaggle_wait(const V& jid, const V& gen, const V& why);
  V on_startup();
  V release_job_leases(const V& jid, const V& why);
  V report_state(const V& jid, const V& b, const V& via_relay = V(false));
  V progress(const V& jid, const V& b, const V& via_relay = V(false));
  V _step_rate(const V& j, const V& f, const V& via_relay);
  V _restore_floor(const V& j);
  V min_restore_step(const V& j);
  V _check_resume(const V& j, const V& at, const V& present = V(true));
  V _heard(const V& j, const V& b, const V& st = V(), const V& archived = V(false));
  V final_drained(const V& jids);
  V drain_pass(const V& ok, const V& jobs = V());
  V _drained_since(const V& j);
  V _expected(const V& j);
  V _silent_for(const V& j, const V& auto_ = V(true));
  V check_silent();
  V stop_after_epoch(const V& jid);
  V stop_after_save(const V& jid);
  V cancel(const V& jid);
  V pause_all();
  V resume_all();
  V check_jobs();
  V on_sleep();
  V _publishable(const V& job_ids);
  V finish_sleep(const V& waiting);
  V check_awake();
  V on_wake(const V& why = V("wake"));
  V request_lease(const V& b);
  V claim_lease(const V& lid, const V& b);
  V release_lease(const V& lid, const V& why = V("released"));
  V queue(DB* db = nullptr);
  V _promised_gb(const V& g, const V& inspect = V(true));
  V _job_rss_gb(const V& j);
  V _can_grant(const V& l, const V& granted, const V& caps = V());
  V _admit(const V& l, const V& granted, const V& caps = V());
  V _admit_(const V& l, const V& granted, const V& caps = V());
  V schedule();
  V _lease_job_alive(const V& l);
  V reap();
  V housekeeping(const V& force = V(false));
  V guard_tick(const V& sample);
  V _owed_resumes();
  V _guard_act(const V& reasons, const V& sw);
  V _unverified(const V& j);
  V _coop_running(const V& j);
  V _session_quiet(const V& j);
  V _nobody_there(const V& j);
  V _guard_note(const V& j, const V& action, const V& level = V("warn"));
  V _stop_open(const V& j, const V& prev = V());
  V _stop_gone(const V& j, const V& r);
  V _stops_tick(const V& act);
  V _land_user_stop(const V& j);
  V _stop_coop(const V& j, const V& r, const V& why);
  V _stop_tell(const V& j, const V& r, const V& unconfirmed = V(false));
  V _stops_revoke();
  V _delivered(const V& outbox_id);
  V _signal_job(const V& jid, const V& r, const V& sig);
  V fan_limit_rpm();
  V fan_sample(const V& s, const V& t = V());
  V mac_view(const V& t = V());
  V fan_release_rpm(const V& limit);
  V throttle_active();
  V _effective_throttle(const V& gpu = V(false));
  V _controlled_pids();
  V cpu_cap_tick(const V& t = V());
  V _reset_gpu_cap(const V& action = V(""));
  V gpu_cap_tick(const V& t);
  V _gpu_cap_status();
  V heat_tick(const V& t = V());
  V _heat_status(const V& status, const V& t);
  V _heat_level(const V& level, const V& t, const V& why = V(""));
  V _heat_paused();
  V _heat_pause_one(const V& t);
  V _heat_resume(const V& t, const V& why, const V& everything = V(false));
  V _freeze_job(const V& j, const V& kind, const V& pid, const V& started, const V& extra_pids = V::arr());
  V _unfreeze_job(const V& jid);
  V _frozen_tick();
  V throttle_of(const V& jid);
  V throttle_reasons(const V& jid);
  V _throttle_ok(const V& j);
  V _stopped_by_other(const V& kind, const V& pid);
  V _tier3_sync(const V& bg_on, const V& eff_duty, const V& t);
  V _throttle_sync(const V& t = V());
  V _throttle_plan();
  V _continue(const V& who);
  static V _stop_target_gone(const V& key, const V& started, const V& members = V());
  V _continue_leftovers();
  V _bg_apply(const V& rec);
  V _taskpolicy(const V& pid, const V& started, const V& on);
  V _throttle_release(const V& jid, const V& sync = V(true));
  V heat_release_all(const V& why = V(""), const V& including_frozen = V(false));
  V heat_shutdown();
  V _finish_slice(const V& targets);
  V throttle_cycle();
  static V _throttle_signal(const V& kind, const V& pid, const V& started, const V& sig);
  V _watchdog_spawn(const V& targets, const V& bg = V::arr(), const V& stopped = V::arr(), const V& extra = V::arr());
  V _wd_note(const V& op, const V& kind, const V& pid);
  static V _watchdog_retire(const V& p);
  V _watchdog_sync();
  V flag(const V& rule, const V& key, const V& msg, const V& session_id = V(), const V& job_id = V(), const V& tab_id = V(), const V& cooldown = V(600), const V& private_ = V(false), const V& level = V("warn"), const V& inputs_from = V());
  V resolve_flags(const V& job_id = V(), const V& rule = V(), const V& key = V());
  V check_metric(const V& row, const V& val);
  V _visible_sql(DB* db = nullptr);
  V _inputs_public(const V& lo, const V& any_private, const V& old_ok);
  V periodic_checks();
  V _series(DB& db, const V& run, const V& name, const V& where = V(""), const V& args = V::arr());
  V metric_series();
  V public_metric_series();
  V build_state(const V& compact = V(false));
  V job_view(const V& j);
  V jobs_page(const V& state = V(), const V& before = V(), const V& limit = V());
  static V _dashboard_job(const V& row);
  V job_details(const V& jid, const V& before = V(), const V& limit = V(20));
  V job_history(const V& kind = V("finished"), const V& q = V(""), const V& outcome = V(""), const V& cursor = V(""), const V& limit = V(30), const V& tab_id = V(""));
  static V job_progress(const V& j);
  V scrub_literals();
  V scrub(const V& v);
  V public_snapshot(const V& state = V());
  V _public_snapshot(const V& state);
  static V _public_reason(const V& r);
  V relay_control_doc(const V& j);
  V kaggle_slug(const V& j);
  V apply_relay_items(const V& jid, const V& items, const V& which);
  V _quarantine(const V& j, const V& kind, const V& item, const V& err);
  V apply_relay_item(const V& jid, const V& item);

  // ------------------------------------------------------------ extra: records.cpp
  static constexpr int64_t NO_ID = INT64_MIN;       // (0 and negative ones are ids like any other: imported rows can have them)
  V metric_keys_since(int64_t id, int64_t& top);   // [[run, name], ...] of series with rows newer than id (NO_ID: of all); top = highest id now, NO_ID without any
  V metric_one(const str& run, const str& name);   // _series() of one series, as in metric_series(); nothing is cached
  static const char* const PUBLIC_ROW;             // SQL over metrics rows (alias m): stored owners are all public
  int64_t _metric_from = NO_ID;                    // periodic_checks: every row written after _metric_cut has this id or a higher one
  double _metric_cut = 0;
  long long _metric_others = 0;                    // DB::others() before it was looked for
  V _long_series;                                  // _series: running aggregates of at most 32 long series...
  long long _others = 0, _others_before = 0;       // ...as long as nobody else has written to the database (DB::others)
  void _look_for_others(bool begun);
  // ------------------------------------------------------------ extra: jobs.cpp
  // kaggle_push without blocking (kernels pull, then push). ok: V(true) pushed, V(false) failed, V() superseded, V("wait") try later
  void kaggle_push_async(const str& jid, int64_t gen, std::function<void(V ok, str msg)> done);
  // Popen objects: children[pid] and groups[jid]["child"] are the SAME dict {"pid", "returncode"} (None = not reaped yet; "child" is None for
  // adopted groups). `.returncode` = child["returncode"], `.poll()` = child_poll(child): waitpid(WNOHANG), only where Python polls. Never reap
  // it anywhere else (no loop::on_exit): the zombie leader keeps the group's identity until its last member is gone.
  static V child_poll(const V& child);
  // ------------------------------------------------------------ extra: progress.cpp
  // ------------------------------------------------------------ extra: leases.cpp
  void ensure_indexes();                           // main calls it once at start: indexes for what every tick looks up (additive)
  V auto_archive = V(true);                        // false: no automatic sweep (lifecycle::archive_tick)
  V _archive_at = V(0);                            // last automatic sweep
  // ------------------------------------------------------------ extra: throttle.cpp
  void throttle_kick();             // app.py throttle_kick: starts the slices (timers on the event loop) when there is a plan and they are not running
  double _slice_step();             // one step of throttle_cycle(); -> seconds until the next one, or < 0: the slice is over (or there was no plan)
  void _slice_run();                // steps and timers until there is no plan
  struct Slice { bool running = false; int next = -1; double remaining = 1; V plan, all; } _slice;   // next: group to continue, -1: not begun, -2: run phase
  struct ProcCpu { int pid; double started; double timer, cpu; };       // psutil's cpu_percent(None) bookkeeping
  std::vector<ProcCpu> _proc_cpu;       // Tier 1 (cpu_cap_tick)
  std::vector<ProcCpu> _tier3_procs;    // Tier 3 (_tier3_sync)
  V _wd;                            // the watchdog: {"pid", "fd"} or None
  bool _tier3_force = false;        // tests only
  // ------------------------------------------------------------ extra: state.cpp
  // ------------------------------------------------------------ extra: public.cpp
  std::shared_ptr<struct Literals> _lit;           // what scrub() replaces wherever it appears; only kept while a snapshot is built
};

namespace lifecycle {
V _ago(const V& s);
V sweep_blocked(Core& core, const V& t);
V _owner(const V& j, const V& ses, const V& t);
V _last_activity(const V& j);
V checkpoint_context(const V& j);
V idle_limit(const V& j, const V& ses, const V& gone);
V orphan_verdict(Core& core, const V& j, const V& ses, const V& leased, const V& t);
V candidates(Core& core, const V& t, const V& limit = V(1000));
V _void_commands(Core& core, const V& j, const V& t);
V archive_orphans(Core& core, const V& dry_run = V(false));
V retire_dead_waiter(Core& core, const V& lease);
V archive_tick(Core& core);
V _public_job(const V& j);
V restore_archived(Core& core, const V& jid, const V& actor = V("user"));
V revive(Core& core, const V& j, const V& why);
V listen_jobs(Core& core);
}  // namespace lifecycle

// set helpers on V::obj used as a set / int-keyed dict
inline str ks(const V& k) { return pstr(k); }
inline void sadd(V& s, const V& k) { s.set(ks(k), V(true)); }
inline bool shas(const V& s, const V& k) { return s.has(ks(k)); }
inline void sdel(V& s, const V& k) { s.pop(ks(k)); }
