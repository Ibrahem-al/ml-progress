"""Something odd in the database, one cell at a time, in every column of every table: does the native server answer wherever the Python one does, with
valid JSON, nothing missing, and without delay? A null in place of a value that is no number is as good.

    <venv python> odd_check.py <mlpd> <a state.db, see sample_db.py> [table.column ...]

Ports 7871 and 7872, own temp homes (the database is only read). About 2 minutes."""
import sys, os, sqlite3, json, time, signal
T = os.path.dirname(os.path.abspath(__file__))
mlpd, src, only = sys.argv[1], os.path.abspath(sys.argv[2]), sys.argv[3:]
sys.argv = [sys.argv[0], mlpd]; sys.path.insert(0, T)
from restart_check import One, harness
a, b = One("ref", 7871), One("cc", 7872)
ODD = {"text": "'abc'", "empty": "''", "none": "x''", "blob": "x'ff00ed'", "neg": "-1", "big": "9223372036854775807", "real": "1e308", "inf": "9e999", "null": "NULL", "list": "'[1,{\"a\":2}]'", "obj": "'{\"a\":[1]}'"}
TABLES = ["sessions", "tabs", "recaps", "decisions", "jobs", "leases", "events", "metrics", "versions", "baselines", "panels", "flags", "outbox", "settings", "capacity", "kv", "quarantine"]
found = []
try:
    a.up(); a.stop()
    c = sqlite3.connect(a.db_path); c.execute("ATTACH '%s' AS s" % src)
    J = "(SELECT id FROM (SELECT id FROM s.jobs WHERE archived_at IS NULL ORDER BY rowid DESC LIMIT 14))"
    for t in TABLES:
        cols = [r[1] for r in c.execute("PRAGMA table_info(%s)" % t)]; theirs = [r[1] for r in c.execute("PRAGMA s.table_info(%s)" % t)]; k = ",".join(x for x in cols if x in theirs)
        w = {"jobs": "id IN " + J, "leases": "job_id IN %s" % J, "events": "job_id IN %s" % J, "sessions": "id IN (SELECT session_id FROM s.jobs WHERE id IN %s)" % J, "settings": "1"}.get(t, "rowid > (SELECT MAX(rowid)-12 FROM s.%s)" % t)
        c.execute("INSERT OR REPLACE INTO %s(%s) SELECT %s FROM s.%s WHERE %s" % (t, k, k, t, w))
    c.execute("DELETE FROM settings WHERE key='public_site_url'"); c.execute("UPDATE sessions SET status='active', last_heartbeat=?", (time.time(),)); c.execute("UPDATE jobs SET pid=NULL, launch_pgid=NULL, backend='colab'"); c.commit()
    jid = c.execute("SELECT id FROM jobs ORDER BY rowid DESC LIMIT 1").fetchone()[0]; sid = c.execute("SELECT session_id FROM jobs ORDER BY rowid DESC LIMIT 1").fetchone()[0]
    c.execute("UPDATE jobs SET state='running' WHERE id=?", (jid,)); c.execute("INSERT INTO metrics(session_id,job_id,run,name,step,value,created_at) VALUES (?,?,'r','loss',1,0.5,?)", (sid, jid, time.time())); c.commit()
    c.close(); s2 = sqlite3.connect(a.db_path); d2 = sqlite3.connect(b.db_path); s2.backup(d2); s2.close(); d2.close()
    a.up(); b.up()
    for x in a, b: x.call("POST", "/_test", {"auto": False})
    db = [sqlite3.connect(x.db_path, isolation_level=None, timeout=10) for x in (a, b)]
    paths = ["/state?compact=1", "/state", "/jobs", "/jobs/%s" % jid, "/jobs/%s/details" % jid, "/jobs/%s/control" % jid, "/job-history?kind=archived", "/job-history", "/events", "/sessions", "/sessions/%s/inbox" % sid, "/tabs", "/leases", "/metrics", "/settings", "/publish/preview"]
    def ask(x, p):
        t = time.time()
        try: st, _, out = x.request("GET", p, timeout=6)
        except Exception as e:
            x.close_conn()
            if x.proc.poll() is not None: x.up(); x.call("POST", "/_test", {"auto": False}); return "DIED", None, 0
            return type(e).__name__, None, time.time() - t
        try: j = json.loads(out.decode("utf-8"), parse_constant=lambda n: (_ for _ in ()).throw(ValueError(n))) if st == 200 else None
        except Exception as e: return "BADJSON %s" % str(e)[:60], None, time.time() - t
        return st, j, time.time() - t
    def nulls(j, at=""):
        if isinstance(j, list):
            for i in j:
                if i is None: yield at + "[]"
                yield from nulls(i, at + "[]")
        if isinstance(j, dict):
            for k, v in j.items():
                if at.endswith("metrics") and v is None: yield at + "." + "null"
                yield from nulls(v, at + "." + (k if len(k) < 24 else "*"))
    cases = [(t, r[1]) for t in TABLES for r in db[0].execute("PRAGMA table_info(%s)" % t)]
    n = 0; t0 = time.time()
    for t, col in cases:
        if only and t + "." + col not in only: continue
        row = db[0].execute("SELECT MAX(rowid) FROM %s" % t).fetchone()[0]
        if row is None: continue
        if t == "jobs": row = db[0].execute("SELECT rowid FROM jobs WHERE id=?", (jid,)).fetchone()[0]
        if t == "sessions": row = db[0].execute("SELECT rowid FROM sessions WHERE id=?", (sid,)).fetchone()[0]
        old = db[0].execute("SELECT %s FROM %s WHERE rowid=?" % (col, t), (row,)).fetchone()[0]
        for what, v in ODD.items():
            try:
                for d in db: d.execute("UPDATE %s SET %s=%s WHERE rowid=?" % (t, col, v), (row,))
            except sqlite3.Error: continue
            n += 1; rel = [p for p in paths if t in ("jobs", "sessions", "settings", "kv", "capacity", "tabs") or p.split("?")[0] in ("/state", "/publish/preview", "/events", "/jobs/%s/details" % jid, "/metrics", "/leases", "/jobs/%s" % jid, "/sessions/%s/inbox" % sid, "/jobs/%s/control" % jid)]
            for p in rel:
                x, y = ask(b, p), ask(a, p)
                bad = None
                if x[0] != y[0] and not (y[0] != 200 and x[0] in (200, 400, 404, 409, 422)): bad = "mlpd %s, Python %s" % (x[0], y[0])
                elif x[2] > 2 and y[2] < 1: bad = "slow: %.1f s" % x[2]
                elif x[0] == 200 == y[0]:
                    more = {k for k in set(nulls(x[1])) - set(nulls(y[1])) if not k.endswith(".points[][]")}
                    if more: bad = "null in " + ", ".join(sorted(more)[:3])
                if bad: found.append((t + "." + col, what, p.replace(jid, "J").replace(sid, "S"), bad))
            for d in db:
                try: d.execute("UPDATE %s SET %s=? WHERE rowid=?" % (t, col), (old, row))
                except sqlite3.Error: d.execute("UPDATE %s SET %s=? WHERE rowid=(SELECT MAX(rowid) FROM %s)" % (t, col, t), (old,))
    seen = {}
    for f in found: seen.setdefault((f[0], f[3]), []).append("%s %s" % (f[1], f[2]))
    for k, v in sorted(seen.items()): print("%s: %s  <- %d: %s" % (k[0], k[1], len(v), "; ".join(v[:4])))
    print("%d odd values, %d differences in %d kinds, %.0f s" % (n, len(found), len(seen), time.time() - t0))
finally:
    for x in a, b:
        try: x.stop()
        except Exception: pass
        x.destroy()
sys.exit(1 if found or not n else 0)
