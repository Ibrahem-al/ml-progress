// The schema, the migrations and the column decoding sets of coordinator/db.py: a change there has to be made here too
#pragma once
static const char* const SCHEMA = R"SQL(
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY, name TEXT, task TEXT, priority INTEGER DEFAULT 2, cwd TEXT,
  status TEXT DEFAULT 'active', holding TEXT DEFAULT '', created_at REAL, last_heartbeat REAL,
  ended_at REAL, source TEXT DEFAULT 'claude', private INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS tabs (
  id TEXT PRIMARY KEY, session_id TEXT, title TEXT, source TEXT DEFAULT 'claude',
  private INTEGER DEFAULT 0, created_at REAL, updated_at REAL, idea TEXT, plan TEXT,
  health TEXT, health_checked_at REAL, facts TEXT);
CREATE TABLE IF NOT EXISTS recaps (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tab_id TEXT, msg TEXT, source TEXT DEFAULT 'claude',
  private INTEGER DEFAULT 0, created_at REAL);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tab_id TEXT, session_id TEXT, what TEXT, why TEXT,
  source TEXT DEFAULT 'claude', private INTEGER DEFAULT 0, created_at REAL);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, session_id TEXT, tab_id TEXT, backend TEXT, label TEXT,
  state TEXT DEFAULT 'running', reason TEXT, end_reason TEXT, needs_mac INTEGER DEFAULT 0,
  resume_cmd TEXT, checkpoint_dir TEXT, pid INTEGER, job_token TEXT, token_hash TEXT,
  step INTEGER, total_steps INTEGER, epoch REAL, last_checkpoint_at REAL, last_progress_at REAL,
  compute_s REAL, vram_pct REAL, desired TEXT DEFAULT 'running', exit_after_save INTEGER DEFAULT 0,
  stop_after_epoch INTEGER DEFAULT 0, cancel_requested INTEGER DEFAULT 0, exited INTEGER DEFAULT 0,
  released INTEGER DEFAULT 0, paused_at REAL, running_since REAL, relay_sent TEXT,
  created_at REAL, updated_at REAL, source TEXT DEFAULT 'claude', private INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS leases (
  id TEXT PRIMARY KEY, session_id TEXT, job_id TEXT, backend TEXT, cpu_cores REAL DEFAULT 0,
  ram_gb REAL DEFAULT 0, gpu INTEGER DEFAULT 0, vram_gb REAL DEFAULT 0, est_minutes REAL,
  status TEXT, reason TEXT, created_at REAL, granted_at REAL, released_at REAL);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, tab_id TEXT, msg TEXT,
  level TEXT DEFAULT 'info', source TEXT DEFAULT 'claude', private INTEGER DEFAULT 0, created_at REAL);
CREATE TABLE IF NOT EXISTS metrics (
  id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, tab_id TEXT, job_id TEXT, run TEXT,
  version TEXT, step REAL, name TEXT, value REAL, source TEXT DEFAULT 'claude',
  private INTEGER DEFAULT 0, created_at REAL);
CREATE INDEX IF NOT EXISTS metrics_series ON metrics(run, name, step);
CREATE INDEX IF NOT EXISTS metrics_recent ON metrics(run, name, id);
CREATE TABLE IF NOT EXISTS versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, artifact TEXT, version TEXT, kind TEXT, session_id TEXT,
  tab_id TEXT, where_ TEXT, metric TEXT, change TEXT, source TEXT DEFAULT 'claude',
  private INTEGER DEFAULT 0, created_at REAL);
CREATE TABLE IF NOT EXISTS baselines (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tab_id TEXT, data TEXT, source TEXT DEFAULT 'research',
  private INTEGER DEFAULT 0, created_at REAL);
CREATE TABLE IF NOT EXISTS panels (
  panel_id TEXT PRIMARY KEY, tab_id TEXT, title TEXT, kind TEXT, spec TEXT,
  source TEXT DEFAULT 'claude', zone TEXT, private INTEGER DEFAULT 0, updated_at REAL);
CREATE TABLE IF NOT EXISTS flags (
  id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, job_id TEXT, tab_id TEXT, rule TEXT,
  key TEXT, msg TEXT, created_at REAL, resolved_at REAL);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, kind TEXT, payload TEXT,
  created_at REAL, delivered_at REAL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS capacity (backend TEXT PRIMARY KEY, data TEXT, session_id TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS quarantine (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, kind TEXT, item TEXT, error TEXT, created_at REAL);
)SQL";
static const char* const MIGRATIONS[] = {
R"SQL(ALTER TABLE jobs ADD COLUMN explanation TEXT)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN managed_command INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN process_db TEXT)SQL",
R"SQL(ALTER TABLE leases ADD COLUMN waiter_pid INTEGER)SQL",
R"SQL(ALTER TABLE leases ADD COLUMN waiter_started REAL)SQL",
R"SQL(ALTER TABLE leases ADD COLUMN claim_required INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE leases ADD COLUMN claimed_at REAL)SQL",
R"SQL(CREATE INDEX IF NOT EXISTS jobs_by_session ON jobs(session_id, state))SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN reported INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE baselines ADD COLUMN session_id TEXT)SQL",
R"SQL(ALTER TABLE panels ADD COLUMN session_id TEXT)SQL",
R"SQL(ALTER TABLE flags ADD COLUMN private INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE leases ADD COLUMN private INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE events ADD COLUMN job_id TEXT)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN pid_started REAL)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN pid_self INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN launch_pgid INTEGER)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN launch_started REAL)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN stop_gen INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN resume_owed INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN relaunch_wait INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN relaunch_lease TEXT)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN launch_gen INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN dispatched_gen INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE capacity ADD COLUMN private INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN presumed_gone INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN resources TEXT)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN step_rate REAL)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN relay_seq TEXT)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN cwd TEXT)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN fresh_pending INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN fresh_start INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN relaunch_confirm INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE leases ADD COLUMN first_report_at REAL)SQL",
R"SQL(ALTER TABLE tabs ADD COLUMN plan_at REAL)SQL",
R"SQL(ALTER TABLE tabs ADD COLUMN facts_at REAL)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN older_pending INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN accept_older INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN older_step INTEGER)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN ended_at REAL)SQL",
R"SQL(CREATE INDEX IF NOT EXISTS jobs_by_end ON jobs(state, COALESCE(ended_at,updated_at,created_at) DESC, id DESC))SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN waiting_since REAL)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN relaunches INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE flags ADD COLUMN inputs_from INTEGER)SQL",
R"SQL(ALTER TABLE events ADD COLUMN inputs_from INTEGER)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN final_drain INTEGER DEFAULT 0)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN linger_since REAL)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN archived_at REAL)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN archive_reason TEXT)SQL",
R"SQL(ALTER TABLE jobs ADD COLUMN restored_at REAL)SQL",
R"SQL(CREATE INDEX IF NOT EXISTS jobs_archived ON jobs(archived_at))SQL",
R"SQL(CREATE INDEX IF NOT EXISTS jobs_state_archived ON jobs(state, archived_at))SQL",
R"SQL(CREATE INDEX IF NOT EXISTS leases_by_job_status ON leases(job_id, status))SQL",
R"SQL(CREATE INDEX IF NOT EXISTS leases_by_session_status ON leases(session_id, status))SQL",
R"SQL(CREATE INDEX IF NOT EXISTS events_by_job ON events(job_id, id DESC))SQL",
R"SQL(CREATE INDEX IF NOT EXISTS metrics_by_job ON metrics(job_id, run, name, step))SQL"};
static const char* const JSON_COLS[] = {"data", "facts", "health", "idea", "payload", "plan", "relay_seq", "resources", "spec", "value"};
static const char* const BOOL_COLS[] = {"accept_older", "cancel_requested", "exit_after_save", "exited", "fresh_pending", "fresh_start", "gpu", "managed_command", "needs_mac", "older_pending", "pid_self", "presumed_gone", "private", "relaunch_confirm", "relaunch_wait", "released", "reported", "resume_owed", "stop_after_epoch"};
