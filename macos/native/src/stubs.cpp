// Weak stand-ins for everything in core.h, so that the program links while a function is still to be written (after a change
// of the Python reference, say). A real definition anywhere wins; `make missing` lists what is still a stub.
#include "core.h"
#define W __attribute__((weak))
[[noreturn]] static V miss(const char* n) { throw std::runtime_error(str("not ported yet: ") + n); }
namespace u {
W V check_instance() { miss("check_instance"); }
W V _url_param_secret(const V&, const V&) { miss("_url_param_secret"); }
W V _url_params(const V&, const V&) { miss("_url_params"); }
W V machine_names(const V&) { miss("machine_names"); }
W V now() { miss("now"); }
W V proc_started(const V&) { miss("proc_started"); }
W V proc_state(const V&, const V&) { miss("proc_state"); }
W V group_members(const V&) { miss("group_members"); }
W V has_terminal(const V&) { miss("has_terminal"); }
W V proc_backgrounded(const V&) { miss("proc_backgrounded"); }
W V proc_footprint(const V&) { miss("proc_footprint"); }
W V ps_lstart(const V&) { miss("ps_lstart"); }
W V job_descendants(const V&) { miss("job_descendants"); }
W V _is_interactive_tty_child(const V&) { miss("_is_interactive_tty_child"); }
W V _is_mcp_or_lsp(const V&, const V&) { miss("_is_mcp_or_lsp"); }
W V discover_agent_children(const V&, const V&) { miss("discover_agent_children"); }
W V lease_sized(const V&) { miss("lease_sized"); }
W V new_id(const V&) { miss("new_id"); }
W V src(const V&, const V&) { miss("src"); }
W V text(const V&, const V&) { miss("text"); }
W V scrub_text(const V&) { miss("scrub_text"); }
W V job_explanation(const V&, const V&) { miss("job_explanation"); }
W V redact(const V&) { miss("redact"); }
W V redact_json_text(const V&) { miss("redact_json_text"); }
W V _redact_nested(const V&) { miss("_redact_nested"); }
W V redact_repr_text(const V&) { miss("redact_repr_text"); }
W V scalar(const V&, const V&) { miss("scalar"); }
W V as_list(const V&, const V&) { miss("as_list"); }
W V clean_idea(const V&) { miss("clean_idea"); }
W V clean_plan_item(const V&) { miss("clean_plan_item"); }
W V clean_health_item(const V&, const V&) { miss("clean_health_item"); }
W V clean_baseline(const V&) { miss("clean_baseline"); }
W V clean_spec(const V&, const V&) { miss("clean_spec"); }
W V public_spec(const V&, const V&) { miss("public_spec"); }
W V fnum(const V&, const V&) { miss("fnum"); }
}
W V Core::drains_ok() { miss("drains_ok"); }
W void Core::set_drains_ok(const V&) { miss("set_drains_ok"); }
W V Core::_guard_target() { miss("_guard_target"); }
W void Core::set__guard_target(const V&) { miss("set__guard_target"); }
W V Core::changed() { miss("changed"); }
W V Core::settings() { miss("settings"); }
W V Core::update_settings(const V&) { miss("update_settings"); }
W V Core::_private_owner(const V&, const V&, const V&) { miss("_private_owner"); }
W V Core::event(const V&, const V&, const V&, const V&, const V&, const V&, const V&, const V&) { miss("event"); }
W V Core::outbox(const V&, const V&, const V&) { miss("outbox"); }
W V Core::session(const V&, const V&) { miss("session"); }
W V Core::tab(const V&, const V&) { miss("tab"); }
W V Core::job(const V&, const V&) { miss("job"); }
W V Core::active_jobs(const V&, const V&, const V&) { miss("active_jobs"); }
W V Core::register_session(const V&) { miss("register_session"); }
W V Core::heartbeat(const V&, const V&) { miss("heartbeat"); }
W V Core::inbox(const V&, const V&) { miss("inbox"); }
W V Core::_superseded(const V&) { miss("_superseded"); }
W V Core::public_settings_for_sessions() { miss("public_settings_for_sessions"); }
W V Core::end_session(const V&) { miss("end_session"); }
W V Core::set_priority(const V&, const V&) { miss("set_priority"); }
W V Core::add_note(const V&, const V&) { miss("add_note"); }
W V Core::add_command(const V&, const V&) { miss("add_command"); }
W V Core::pause_session(const V&, const V&) { miss("pause_session"); }
W V Core::resume_session(const V&) { miss("resume_session"); }
W V Core::set_capacity(const V&) { miss("set_capacity"); }
W V Core::create_tab(const V&) { miss("create_tab"); }
W V Core::tab_set(const V&, const V&, const V&) { miss("tab_set"); }
W V Core::set_idea(const V&, const V&) { miss("set_idea"); }
W V Core::set_plan(const V&, const V&) { miss("set_plan"); }
W V Core::set_health(const V&, const V&) { miss("set_health"); }
W V Core::set_facts(const V&, const V&) { miss("set_facts"); }
W V Core::add_recap(const V&, const V&) { miss("add_recap"); }
W V Core::add_decision(const V&) { miss("add_decision"); }
W V Core::add_event(const V&) { miss("add_event"); }
W V Core::add_metrics(const V&) { miss("add_metrics"); }
W V Core::insert_metric(const V&) { miss("insert_metric"); }
W V Core::add_version(const V&) { miss("add_version"); }
W V Core::add_baseline(const V&) { miss("add_baseline"); }
W V Core::upsert_panel(const V&) { miss("upsert_panel"); }
W V Core::create_job(const V&) { miss("create_job"); }
W V Core::explain_job(const V&, const V&) { miss("explain_job"); }
W V Core::clean_cwd(const V&) { miss("clean_cwd"); }
W V Core::control(const V&) { miss("control"); }
W V Core::_job_update(const V&, const V&, const V&, const V&, const V&, const V&) { miss("_job_update"); }
W V Core::_liveness(const V&) { miss("_liveness"); }
W V Core::_alive(const V&) { miss("_alive"); }
W V Core::_adopt_running_jobs() { miss("_adopt_running_jobs"); }
W V Core::_group_state(const V&) { miss("_group_state"); }
W V Core::_gone(const V&) { miss("_gone"); }
W V Core::_lingering(const V&) { miss("_lingering"); }
W V Core::_linger_fields(const V&, const V&, const V&) { miss("_linger_fields"); }
W V Core::_linger_flag(const V&) { miss("_linger_flag"); }
W V Core::_linger_tick() { miss("_linger_tick"); }
W V Core::_proc_stopped(const V&) { miss("_proc_stopped"); }
W V Core::_pid_fields(const V&, const V&) { miss("_pid_fields"); }
W V Core::_attached(const V&, const V&, const V&) { miss("_attached"); }
W V Core::_detach(const V&, const V&, const V&) { miss("_detach"); }
W V Core::_authority(const V&) { miss("_authority"); }
W V Core::reporterless(const V&) { miss("reporterless"); }
W V Core::archive_orphans(const V&) { miss("archive_orphans"); }
W V Core::restore_archived(const V&, const V&) { miss("restore_archived"); }
W V Core::archived_listen_jobs() { miss("archived_listen_jobs"); }
W V Core::_refuse_archived(const V&) { miss("_refuse_archived"); }
W V Core::request_pause(const V&, const V&, const V&) { miss("request_pause"); }
W V Core::request_stop(const V&, const V&) { miss("request_stop"); }
W V Core::reason_words(const V&) { miss("reason_words"); }
W V Core::request_resume(const V&, const V&) { miss("request_resume"); }
W V Core::relaunch_tick(const V&) { miss("relaunch_tick"); }
W V Core::_relaunch(const V&) { miss("_relaunch"); }
W V Core::_relaunch_admit(const V&) { miss("_relaunch_admit"); }
W V Core::_mac_jobs_words(const V&) { miss("_mac_jobs_words"); }
W V Core::_private_inputs(const V&, const V&) { miss("_private_inputs"); }
W V Core::_never_fits(const V&) { miss("_never_fits"); }
W V Core::launch_mac_job(const V&) { miss("launch_mac_job"); }
W V Core::kaggle_target(const V&) { miss("kaggle_target"); }
W V Core::kaggle_push(const V&, const V&) { miss("kaggle_push"); }
W V Core::kaggle_own_output(const V&, const V&) { miss("kaggle_own_output"); }
W V Core::_kaggle_blocked(const V&) { miss("_kaggle_blocked"); }
W V Core::kaggle_wait(const V&, const V&, const V&) { miss("kaggle_wait"); }
W V Core::on_startup() { miss("on_startup"); }
W V Core::release_job_leases(const V&, const V&) { miss("release_job_leases"); }
W V Core::report_state(const V&, const V&, const V&) { miss("report_state"); }
W V Core::progress(const V&, const V&, const V&) { miss("progress"); }
W V Core::_step_rate(const V&, const V&, const V&) { miss("_step_rate"); }
W V Core::_restore_floor(const V&) { miss("_restore_floor"); }
W V Core::min_restore_step(const V&) { miss("min_restore_step"); }
W V Core::_check_resume(const V&, const V&, const V&) { miss("_check_resume"); }
W V Core::_heard(const V&, const V&, const V&, const V&) { miss("_heard"); }
W V Core::final_drained(const V&) { miss("final_drained"); }
W V Core::drain_pass(const V&, const V&) { miss("drain_pass"); }
W V Core::_drained_since(const V&) { miss("_drained_since"); }
W V Core::_expected(const V&) { miss("_expected"); }
W V Core::_silent_for(const V&, const V&) { miss("_silent_for"); }
W V Core::check_silent() { miss("check_silent"); }
W V Core::stop_after_epoch(const V&) { miss("stop_after_epoch"); }
W V Core::stop_after_save(const V&) { miss("stop_after_save"); }
W V Core::cancel(const V&) { miss("cancel"); }
W V Core::pause_all() { miss("pause_all"); }
W V Core::resume_all() { miss("resume_all"); }
W V Core::check_jobs() { miss("check_jobs"); }
W V Core::on_sleep() { miss("on_sleep"); }
W V Core::_publishable(const V&) { miss("_publishable"); }
W V Core::finish_sleep(const V&) { miss("finish_sleep"); }
W V Core::check_awake() { miss("check_awake"); }
W V Core::on_wake(const V&) { miss("on_wake"); }
W V Core::request_lease(const V&) { miss("request_lease"); }
W V Core::claim_lease(const V&, const V&) { miss("claim_lease"); }
W V Core::release_lease(const V&, const V&) { miss("release_lease"); }
W V Core::queue(DB*) { miss("queue"); }
W V Core::_promised_gb(const V&, const V&) { miss("_promised_gb"); }
W V Core::_job_rss_gb(const V&) { miss("_job_rss_gb"); }
W V Core::_can_grant(const V&, const V&, const V&) { miss("_can_grant"); }
W V Core::_admit(const V&, const V&, const V&) { miss("_admit"); }
W V Core::_admit_(const V&, const V&, const V&) { miss("_admit_"); }
W V Core::schedule() { miss("schedule"); }
W V Core::_lease_job_alive(const V&) { miss("_lease_job_alive"); }
W V Core::reap() { miss("reap"); }
W V Core::housekeeping(const V&) { miss("housekeeping"); }
W V Core::guard_tick(const V&) { miss("guard_tick"); }
W V Core::_owed_resumes() { miss("_owed_resumes"); }
W V Core::_guard_act(const V&, const V&) { miss("_guard_act"); }
W V Core::_unverified(const V&) { miss("_unverified"); }
W V Core::_coop_running(const V&) { miss("_coop_running"); }
W V Core::_session_quiet(const V&) { miss("_session_quiet"); }
W V Core::_nobody_there(const V&) { miss("_nobody_there"); }
W V Core::_guard_note(const V&, const V&, const V&) { miss("_guard_note"); }
W V Core::_stop_open(const V&, const V&) { miss("_stop_open"); }
W V Core::_stop_gone(const V&, const V&) { miss("_stop_gone"); }
W V Core::_stops_tick(const V&) { miss("_stops_tick"); }
W V Core::_land_user_stop(const V&) { miss("_land_user_stop"); }
W V Core::_stop_coop(const V&, const V&, const V&) { miss("_stop_coop"); }
W V Core::_stop_tell(const V&, const V&, const V&) { miss("_stop_tell"); }
W V Core::_stops_revoke() { miss("_stops_revoke"); }
W V Core::_delivered(const V&) { miss("_delivered"); }
W V Core::_signal_job(const V&, const V&, const V&) { miss("_signal_job"); }
W V Core::fan_limit_rpm() { miss("fan_limit_rpm"); }
W V Core::fan_sample(const V&, const V&) { miss("fan_sample"); }
W V Core::mac_view(const V&) { miss("mac_view"); }
W V Core::fan_release_rpm(const V&) { miss("fan_release_rpm"); }
W V Core::throttle_active() { miss("throttle_active"); }
W V Core::_effective_throttle(const V&) { miss("_effective_throttle"); }
W V Core::_controlled_pids() { miss("_controlled_pids"); }
W V Core::cpu_cap_tick(const V&) { miss("cpu_cap_tick"); }
W V Core::_reset_gpu_cap(const V&) { miss("_reset_gpu_cap"); }
W V Core::gpu_cap_tick(const V&) { miss("gpu_cap_tick"); }
W V Core::_gpu_cap_status() { miss("_gpu_cap_status"); }
W V Core::heat_tick(const V&) { miss("heat_tick"); }
W V Core::_heat_status(const V&, const V&) { miss("_heat_status"); }
W V Core::_heat_level(const V&, const V&, const V&) { miss("_heat_level"); }
W V Core::_heat_paused() { miss("_heat_paused"); }
W V Core::_heat_pause_one(const V&) { miss("_heat_pause_one"); }
W V Core::_heat_resume(const V&, const V&, const V&) { miss("_heat_resume"); }
W V Core::_freeze_job(const V&, const V&, const V&, const V&, const V&) { miss("_freeze_job"); }
W V Core::_unfreeze_job(const V&) { miss("_unfreeze_job"); }
W V Core::_frozen_tick() { miss("_frozen_tick"); }
W V Core::throttle_of(const V&) { miss("throttle_of"); }
W V Core::throttle_reasons(const V&) { miss("throttle_reasons"); }
W V Core::_throttle_ok(const V&) { miss("_throttle_ok"); }
W V Core::_stopped_by_other(const V&, const V&) { miss("_stopped_by_other"); }
W V Core::_tier3_sync(const V&, const V&, const V&) { miss("_tier3_sync"); }
W V Core::_throttle_sync(const V&) { miss("_throttle_sync"); }
W V Core::_throttle_plan() { miss("_throttle_plan"); }
W V Core::_continue(const V&) { miss("_continue"); }
W V Core::_stop_target_gone(const V&, const V&, const V&) { miss("_stop_target_gone"); }
W V Core::_continue_leftovers() { miss("_continue_leftovers"); }
W V Core::_bg_apply(const V&) { miss("_bg_apply"); }
W V Core::_taskpolicy(const V&, const V&, const V&) { miss("_taskpolicy"); }
W V Core::_throttle_release(const V&, const V&) { miss("_throttle_release"); }
W V Core::heat_release_all(const V&, const V&) { miss("heat_release_all"); }
W V Core::heat_shutdown() { miss("heat_shutdown"); }
W V Core::_finish_slice(const V&) { miss("_finish_slice"); }
W V Core::throttle_cycle() { miss("throttle_cycle"); }
W V Core::_throttle_signal(const V&, const V&, const V&, const V&) { miss("_throttle_signal"); }
W V Core::_watchdog_spawn(const V&, const V&, const V&, const V&) { miss("_watchdog_spawn"); }
W V Core::_wd_note(const V&, const V&, const V&) { miss("_wd_note"); }
W V Core::_watchdog_retire(const V&) { miss("_watchdog_retire"); }
W V Core::_watchdog_sync() { miss("_watchdog_sync"); }
W V Core::flag(const V&, const V&, const V&, const V&, const V&, const V&, const V&, const V&, const V&, const V&) { miss("flag"); }
W V Core::resolve_flags(const V&, const V&, const V&) { miss("resolve_flags"); }
W V Core::check_metric(const V&, const V&) { miss("check_metric"); }
W V Core::_visible_sql(DB*) { miss("_visible_sql"); }
W V Core::_inputs_public(const V&, const V&, const V&) { miss("_inputs_public"); }
W V Core::periodic_checks() { miss("periodic_checks"); }
W V Core::_series(DB&, const V&, const V&, const V&, const V&) { miss("_series"); }
W V Core::metric_series() { miss("metric_series"); }
W V Core::public_metric_series() { miss("public_metric_series"); }
W V Core::build_state(const V&) { miss("build_state"); }
W V Core::job_view(const V&) { miss("job_view"); }
W V Core::jobs_page(const V&, const V&, const V&) { miss("jobs_page"); }
W V Core::_dashboard_job(const V&) { miss("_dashboard_job"); }
W V Core::job_details(const V&, const V&, const V&) { miss("job_details"); }
W V Core::job_history(const V&, const V&, const V&, const V&, const V&, const V&) { miss("job_history"); }
W V Core::job_progress(const V&) { miss("job_progress"); }
W V Core::scrub_literals() { miss("scrub_literals"); }
W V Core::scrub(const V&) { miss("scrub"); }
W V Core::public_snapshot(const V&) { miss("public_snapshot"); }
W V Core::_public_snapshot(const V&) { miss("_public_snapshot"); }
W V Core::_public_reason(const V&) { miss("_public_reason"); }
W V Core::relay_control_doc(const V&) { miss("relay_control_doc"); }
W V Core::kaggle_slug(const V&) { miss("kaggle_slug"); }
W V Core::apply_relay_items(const V&, const V&, const V&) { miss("apply_relay_items"); }
W V Core::_quarantine(const V&, const V&, const V&, const V&) { miss("_quarantine"); }
W V Core::apply_relay_item(const V&, const V&) { miss("apply_relay_item"); }
namespace lifecycle {
W V _ago(const V&) { miss("_ago"); }
W V sweep_blocked(Core&, const V&) { miss("sweep_blocked"); }
W V _owner(const V&, const V&, const V&) { miss("_owner"); }
W V _last_activity(const V&) { miss("_last_activity"); }
W V checkpoint_context(const V&) { miss("checkpoint_context"); }
W V idle_limit(const V&, const V&, const V&) { miss("idle_limit"); }
W V orphan_verdict(Core&, const V&, const V&, const V&, const V&) { miss("orphan_verdict"); }
W V candidates(Core&, const V&, const V&) { miss("candidates"); }
W V _void_commands(Core&, const V&, const V&) { miss("_void_commands"); }
W V archive_orphans(Core&, const V&) { miss("archive_orphans"); }
W V retire_dead_waiter(Core&, const V&) { miss("retire_dead_waiter"); }
W V archive_tick(Core&) { miss("archive_tick"); }
W V _public_job(const V&) { miss("_public_job"); }
W V restore_archived(Core&, const V&, const V&) { miss("restore_archived"); }
W V revive(Core&, const V&, const V&) { miss("revive"); }
W V listen_jobs(Core&) { miss("listen_jobs"); }
}
