"""SQLite (WAL) storage. One connection guarded by a lock; all calls are short."""
import json
import os
import sqlite3
import threading
import time

SCHEMA = """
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
"""

JSON_COLS = {"idea", "plan", "health", "facts", "spec", "data", "payload", "value", "resources", "relay_seq"}
BOOL_COLS = {"private", "needs_mac", "exit_after_save", "stop_after_epoch", "cancel_requested",
             "exited", "released", "gpu", "reported", "pid_self", "resume_owed", "relaunch_wait", "presumed_gone",
             "fresh_pending", "fresh_start", "relaunch_confirm", "older_pending", "accept_older", "managed_command"}


MIGRATIONS = (      # additive only; each one fails harmlessly once it has been applied
    # Dashboard context is local. Don't infer a person's intent from a stored launch command.
    "ALTER TABLE jobs ADD COLUMN explanation TEXT",
    "ALTER TABLE jobs ADD COLUMN managed_command INTEGER DEFAULT 0",
    "ALTER TABLE jobs ADD COLUMN process_db TEXT",
    "ALTER TABLE leases ADD COLUMN waiter_pid INTEGER",
    "ALTER TABLE leases ADD COLUMN waiter_started REAL",
    "ALTER TABLE leases ADD COLUMN claim_required INTEGER DEFAULT 0",
    "ALTER TABLE leases ADD COLUMN claimed_at REAL",
    "CREATE INDEX IF NOT EXISTS jobs_by_session ON jobs(session_id, state)",
    "ALTER TABLE jobs ADD COLUMN reported INTEGER DEFAULT 0",
    "ALTER TABLE baselines ADD COLUMN session_id TEXT",
    "ALTER TABLE panels ADD COLUMN session_id TEXT",
    "ALTER TABLE flags ADD COLUMN private INTEGER DEFAULT 0",
    "ALTER TABLE leases ADD COLUMN private INTEGER DEFAULT 0",
    "ALTER TABLE events ADD COLUMN job_id TEXT",
    # when the process behind jobs.pid was created (psutil create_time): tells a job's process from
    # another one that got the same pid later
    "ALTER TABLE jobs ADD COLUMN pid_started REAL",
    # jobs.pid was reported by mlp.py about itself ("self_pid": true): one of the two kinds of process
    # the guard may signal (the running coordinator must also have heard that report itself)
    "ALTER TABLE jobs ADD COLUMN pid_self INTEGER DEFAULT 0",
    # the process group the coordinator created for the job (launch_mac_job) and its leader's start time
    "ALTER TABLE jobs ADD COLUMN launch_pgid INTEGER",
    "ALTER TABLE jobs ADD COLUMN launch_started REAL",
    "ALTER TABLE jobs ADD COLUMN stop_gen INTEGER DEFAULT 0",       # the guard's stop requests for this job, counted
    "ALTER TABLE jobs ADD COLUMN resume_owed INTEGER DEFAULT 0",    # Resume arrived after a SIGTERM: relaunch once
    "ALTER TABLE jobs ADD COLUMN relaunch_wait INTEGER DEFAULT 0",  # a Mac relaunch waiting for admission
    "ALTER TABLE jobs ADD COLUMN relaunch_lease TEXT",              # ...and the lease requested for it
    "ALTER TABLE jobs ADD COLUMN launch_gen INTEGER DEFAULT 0",     # Kaggle: Resumes that queued a push
    "ALTER TABLE jobs ADD COLUMN dispatched_gen INTEGER DEFAULT 0",  # Kaggle: the last launch_gen that was pushed
    "ALTER TABLE capacity ADD COLUMN private INTEGER DEFAULT 0",
    # the coordinator took the job's runtime/process to be gone because it had been silent (Core.check_silent);
    # cleared by the next report from the job
    "ALTER TABLE jobs ADD COLUMN presumed_gone INTEGER DEFAULT 0",
    # what the job's lease asked for (JSON: cpu_cores, ram_gb, gpu, vram_gb, est_minutes, private), kept on the
    # job so that a relaunch can ask again after housekeeping has deleted the old lease rows
    "ALTER TABLE jobs ADD COLUMN resources TEXT",
    "ALTER TABLE jobs ADD COLUMN step_rate REAL",                   # recent steps per second of compute
    # the last relay item applied per list (JSON: {p, m, pt, mt}): a drained item is applied once (app.relay_drain)
    "ALTER TABLE jobs ADD COLUMN relay_seq TEXT",
    "ALTER TABLE jobs ADD COLUMN cwd TEXT",                         # where the job was started (mlp.py sends os.getcwd()): a relaunch runs there
    # a relaunch reported that it found no checkpoint although the job had made progress: it is held until
    # the user presses Resume (fresh_pending), which lets it start from step 0 (fresh_start, in the control doc)
    "ALTER TABLE jobs ADD COLUMN fresh_pending INTEGER DEFAULT 0",
    "ALTER TABLE jobs ADD COLUMN fresh_start INTEGER DEFAULT 0",
    # Resume of a job that was only taken to be gone, with nobody to confirm that its old run has stopped:
    # the first Resume asks, the second one launches
    "ALTER TABLE jobs ADD COLUMN relaunch_confirm INTEGER DEFAULT 0",
    # (no longer written or read: an unmeasured reservation stays charged until the lease is released)
    "ALTER TABLE leases ADD COLUMN first_report_at REAL",
    # when a tab's plan and facts were last written (health has health_checked_at): what was written before the
    # visibility boundary (Core: visibility_boundary) is withheld from the public snapshot
    "ALTER TABLE tabs ADD COLUMN plan_at REAL",
    "ALTER TABLE tabs ADD COLUMN facts_at REAL",
    # a relaunch reported that it resumed from a checkpoint more than 15 minutes of work behind the last known
    # step (older_step): it is held (older_pending) until the user's Resume accepts that checkpoint (accept_older,
    # in the control doc); until then jobs.step keeps the last known step
    "ALTER TABLE jobs ADD COLUMN older_pending INTEGER DEFAULT 0",
    "ALTER TABLE jobs ADD COLUMN accept_older INTEGER DEFAULT 0",
    "ALTER TABLE jobs ADD COLUMN older_step INTEGER",
    # for the dashboard's board: when the job finished (cleared if it is started again), since when its relaunch
    # has been waiting for admission, and how often it was relaunched (by the coordinator itself, or handed to its session)
    "ALTER TABLE jobs ADD COLUMN ended_at REAL",
    "CREATE INDEX IF NOT EXISTS jobs_by_end ON jobs(state, COALESCE(ended_at,updated_at,created_at) DESC, id DESC)",
    "ALTER TABLE jobs ADD COLUMN waiting_since REAL",
    "ALTER TABLE jobs ADD COLUMN relaunches INTEGER DEFAULT 0",
    # an anomaly flag computed from metric rows, and its event: the lowest metric id among its inputs (published
    # only while those rows would be; NULL on rows from before: withheld, see core.METRIC_RULES)
    "ALTER TABLE flags ADD COLUMN inputs_from INTEGER",
    "ALTER TABLE events ADD COLUMN inputs_from INTEGER",
    # a finished cloud job whose relay lists may still hold items: drained until a drain finds them empty
    "ALTER TABLE jobs ADD COLUMN final_drain INTEGER DEFAULT 0",
    # a Mac job said it exited while its process is still there (a notebook kernel): since when (NULL: not so).
    # Its lease stays and its stop is not complete until that process has gone (Core._lingering)
    "ALTER TABLE jobs ADD COLUMN linger_since REAL",
    # orphan archive (coordinator/lifecycle.py). A job whose owner and process/runtime are verifiably gone and that
    # has been idle for long is taken off the active board: archived_at is set (NULL: not archived) with the
    # evidence in archive_reason. Nothing else on the row changes (state, desired, reason, resume_cmd, history), so
    # restore (Core.restore_archived) puts it back exactly as it was; restored_at starts its grace period, during
    # which the automatic sweep leaves it alone.
    "ALTER TABLE jobs ADD COLUMN archived_at REAL",
    "ALTER TABLE jobs ADD COLUMN archive_reason TEXT",
    "ALTER TABLE jobs ADD COLUMN restored_at REAL",
    "CREATE INDEX IF NOT EXISTS jobs_archived ON jobs(archived_at)",
    "CREATE INDEX IF NOT EXISTS jobs_state_archived ON jobs(state, archived_at)",
    "CREATE INDEX IF NOT EXISTS leases_by_job_status ON leases(job_id, status)",
    "CREATE INDEX IF NOT EXISTS leases_by_session_status ON leases(session_id, status)",
    "CREATE INDEX IF NOT EXISTS events_by_job ON events(job_id, id DESC)",
    "CREATE INDEX IF NOT EXISTS metrics_by_job ON metrics(job_id, run, name, step)",
)


class DB:
    def __init__(self, path, _reader=False):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            if _reader:
                self.conn.execute("PRAGMA query_only=ON")
                self.conn.execute("PRAGMA cache_size=-2000")
                return
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA cache_size=-4000")  # ~4 MB page cache, keeps RSS small
            self.conn.executescript(SCHEMA)
            for sql in MIGRATIONS:
                try:
                    self.conn.execute(sql)
                except sqlite3.OperationalError:
                    pass

    def reader(self):
        """A second, read-only connection with its own lock, for long reads (state and snapshot
        building) in a worker thread: in WAL mode it never waits for, or blocks, the writer."""
        return DB(self.path, _reader=True)

    @staticmethod
    def _decode(row):
        if row is None:
            return None
        d = dict(row)
        for k, v in d.items():
            if k in JSON_COLS and isinstance(v, str):
                try:
                    d[k] = json.loads(v)
                except ValueError:
                    pass
            elif k in BOOL_COLS and v is not None:
                d[k] = bool(v)
        return d

    def q(self, sql, args=()):
        with self.lock:
            return [self._decode(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        with self.lock:
            return self._decode(self.conn.execute(sql, args).fetchone())

    def x(self, sql, args=()):
        with self.lock:
            cur = self.conn.execute(sql, args)
            return cur.lastrowid

    def read_tx(self):
        """`with db.read_tx():` everything read inside sees one consistent state of the database (one
        WAL read transaction). The connection's lock is held throughout, so no other thread's read
        lands inside the transaction; calls may nest."""
        return _ReadTx(self)

    def savepoint(self):
        """`with db.savepoint():` inside a write_tx: what is written inside is undone if it raises (the
        exception is raised again), without undoing the rest of the transaction."""
        return _Savepoint(self)

    def tx(self, statements):
        """Run several (sql, args) statements as one transaction: all of them or none."""
        with self.write_tx():
            for sql, args in statements:
                self.conn.execute(sql, args)

    def write_tx(self):
        """`with db.write_tx():` every statement inside is committed together, or none of them (an
        exception rolls back and is raised again). The connection's lock is held throughout, so another
        thread's statements wait instead of landing inside the transaction; calls may nest (the
        outermost one commits)."""
        return _WriteTx(self)

    @staticmethod
    def _enc(k, v):
        if k in JSON_COLS and not isinstance(v, str) and v is not None:
            return json.dumps(v)
        if isinstance(v, bool):
            return int(v)
        return v

    def insert(self, table, row, replace=False):
        keys = list(row.keys())
        sql = "INSERT %s INTO %s (%s) VALUES (%s)" % (
            "OR REPLACE" if replace else "", table, ",".join(keys), ",".join("?" * len(keys)))
        return self.x(sql, [self._enc(k, row[k]) for k in keys])

    def update(self, table, key_col, key, fields):
        if not fields:
            return
        sets = ",".join("%s=?" % k for k in fields)
        self.x("UPDATE %s SET %s WHERE %s=?" % (table, sets, key_col),
               [self._enc(k, v) for k, v in fields.items()] + [key])

    def kv_get(self, key, default=None):
        r = self.one("SELECT value FROM kv WHERE key=?", (key,))
        return default if r is None else r["value"]  # already JSON-decoded by _decode

    def kv_set(self, key, value):
        self.x("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, json.dumps(value)))


class _ReadTx(object):
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.lock.acquire()
        self.outer = not self.db.conn.in_transaction
        if self.outer:
            self.db.conn.execute("BEGIN")
        return self.db

    def __exit__(self, *exc):
        try:
            if self.outer:
                self.db.conn.execute("COMMIT")
        finally:
            self.db.lock.release()


class _WriteTx(object):
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.lock.acquire()
        try:
            self.outer = not self.db.conn.in_transaction
            if self.outer:
                self.db.conn.execute("BEGIN IMMEDIATE")
        except Exception:
            self.db.lock.release()
            raise
        return self.db

    def __exit__(self, exc_type, *exc):
        try:
            if self.outer:
                self.db.conn.execute("COMMIT" if exc_type is None else "ROLLBACK")
        finally:
            self.db.lock.release()


class _Savepoint(object):
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.lock.acquire()
        try:
            self.db.conn.execute("SAVEPOINT part")
        except Exception:
            self.db.lock.release()
            raise
        return self.db

    def __exit__(self, exc_type, *exc):
        try:
            if exc_type is not None:
                self.db.conn.execute("ROLLBACK TO part")
            self.db.conn.execute("RELEASE part")
        finally:
            self.db.lock.release()


def now():
    return time.time()
