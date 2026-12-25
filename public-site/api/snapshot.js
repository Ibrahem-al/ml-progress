// GET: the latest public snapshot (cached at the edge for 60 s, so viewers cost almost nothing).
// A GET with a query string is refused before touching Redis: query strings bypass the edge cache.
// POST (publish token required): {snapshot?, rev?, control?: {jobs: {sha256(job_token): doc}, mac: {last_seen, asleep}}}
// A snapshot is stored only if its rev (top-level `rev`, else `snapshot.rev`; missing = 0) is greater than
// the stored rev (key snapshot_rev), checked and written in one Redis EVAL. A stale rev gets 409
// {error, rev: stored rev} and nothing in that request is written. Control-only POSTs carry no rev.
import { cmd, pipeline, authorized, readBody, kvConfigured, guarded, SNAPSHOT_CAS } from "../lib/kv.js";

// -> a safe integer >= 0 (missing = 0), or null if the value is not a valid rev
function parseRev(v) {
  if (v === undefined || v === null) return 0;
  if (typeof v === "string" && /^[0-9]{1,15}$/.test(v)) v = Number(v);
  return Number.isSafeInteger(v) && v >= 0 ? v : null;
}

export default guarded(async function handler(req, res) {
  if (req.method === "GET" && String(req.url || "").includes("?")) {
    return res.status(400).json({ error: "no query parameters" });
  }
  if (!kvConfigured()) return res.status(503).json({ error: "storage not configured" });
  if (req.method === "GET") {
    const snap = await cmd("GET", "snapshot");
    res.setHeader("Cache-Control", "public, s-maxage=60, stale-while-revalidate=600");
    if (!snap) return res.status(404).json({ error: "nothing published yet" });
    res.setHeader("Content-Type", "application/json");
    return res.status(200).send(snap);
  }
  if (req.method !== "POST") return res.status(405).json({ error: "method not allowed" });
  if (!authorized(req)) return res.status(401).json({ error: "unauthorized" });
  const b = await readBody(req);
  const cmds = [];
  const snap = b.snapshot && typeof b.snapshot === "object" ? b.snapshot : null;
  let rev = 0;
  if (snap) {
    rev = parseRev(b.rev !== undefined ? b.rev : snap.rev);
    if (rev === null) return res.status(400).json({ error: "rev must be an integer >= 0" });
  }
  const jobs = (b.control && b.control.jobs) || {};
  for (const [h, doc] of Object.entries(jobs)) {
    if (!/^[a-f0-9]{64}$/.test(h)) continue;
    cmds.push(["SET", `ctl:${h}`, JSON.stringify(doc), "EX", String(30 * 86400)]);
  }
  if (b.control && b.control.mac) cmds.push(["SET", "mac", JSON.stringify(b.control.mac)]);
  if (snap) {
    snap.server = { ...(snap.server || {}), public: true };
    const r = await cmd("EVAL", SNAPSHOT_CAS, "2", "snapshot", "snapshot_rev", JSON.stringify(snap), String(rev));
    if (!Array.isArray(r) || r.length !== 2) throw new Error("kv: unexpected EVAL reply");
    if (Number(r[0]) !== 1) {
      return res.status(409).json({ error: "stale snapshot: a newer one is already published", rev: Number(r[1]) });
    }
  }
  if (cmds.length) await pipeline(cmds);
  return res.status(200).json({ ok: true, writes: cmds.length + (snap ? 1 : 0), ...(snap ? { rev } : {}) });
});
