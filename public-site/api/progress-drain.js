// POST /api/progress-drain (publish token required). Called by the coordinator only while a cloud job is live.
//
// Read: {jobs: [sha256(job_token)...], max_bytes, start}
//   -> {ok, items: {hash: [items...]}, read: {hash: {p, m, e, ps, ms, es}}, next, failed}
//   Reads WITHOUT deleting, each job's prog:, met: and evt: lists merged oldest first (by seq), until the next
//   item would pass max_bytes (default 2 MB, at most 4 MB; the first item of a request is always returned).
//   Jobs are visited from index `start` (wrapping around), at most MAX_VISIT per request. `next` = the index
//   (into `jobs`) to start the next request at: the job where the budget ran out (it may have been partly
//   read) or the first job not visited; null when every job was read to its end.
//   read[hash]: p / m / e = items read from prog: / met: / evt:, ps / ms / es = the last seq read from each
//   (0 if none). The coordinator treats read[hash] as opaque and echoes it back as the ack.
// Ack: {ack: {hash: {p, m, e[, ps, ms, es]}}} -> {ok, acked: {hash: {p, m, e}}}
//   After the coordinator has durably applied the items: removes the first p, m and e items (LTRIM), never one
//   above the last seq read (echoing `read` back as the ack makes that exact), so items appended meanwhile
//   stay. A request may carry both an ack (applied first) and a read.
// Legacy: a request with only {jobs} (a coordinator from before the ack protocol) reads everything up to 4 MB
//   and deletes what it read at once, answering {ok, items, failed} as before.
// Each job is handled on its own: a storage error on one leaves its items in Redis and is counted in
// `failed`; 5xx only if every job attempted failed.
import { cmd, pipeline, authorized, readBody, kvConfigured, guarded, jobKeys, DRAIN_LUA, ACK_LUA, MARK_TTL } from "../lib/kv.js";

const HASH_RE = /^[a-f0-9]{64}$/;
const DEFAULT_BYTES = 2 * 1024 * 1024;
const MAX_BYTES = 4 * 1024 * 1024;
const MAX_VISIT = 500;      // jobs looked at per request (the rest: `next`)

const count = (v) => (Number.isSafeInteger(v) && v > 0 ? v : 0);
const seqArg = (v) => (Number.isSafeInteger(v) && v >= 0 ? String(v) : "");

async function ack(h, a) {
  const k = jobKeys(h);
  const r = await cmd("EVAL", ACK_LUA, "5", k.prog, k.met, k.metb, k.mark, k.evt,
                      String(count(a.p)), String(count(a.m)), seqArg(a.ps), seqArg(a.ms), String(count(a.e)), seqArg(a.es));
  return { p: Number(r[0]) || 0, m: Number(r[1]) || 0, e: Number(r[2]) || 0 };
}

export default guarded(async function handler(req, res) {
  res.setHeader("Cache-Control", "no-store");
  if (req.method !== "POST") return res.status(405).json({ error: "method not allowed" });
  if (!kvConfigured()) return res.status(503).json({ error: "storage not configured" });
  if (!authorized(req)) return res.status(401).json({ error: "unauthorized" });
  const b = await readBody(req);
  const out = { ok: true };
  let attempted = 0, failed = 0;

  if (b.ack && typeof b.ack === "object" && !Array.isArray(b.ack)) {
    out.acked = {};
    for (const [h, a] of Object.entries(b.ack).slice(0, MAX_VISIT * 4)) {
      if (!HASH_RE.test(h) || !a || typeof a !== "object" || !(count(a.p) || count(a.m) || count(a.e))) continue;
      attempted++;
      try {
        out.acked[h] = await ack(h, a);
      } catch (e) {
        failed++;
        console.error(String((e && e.message) || e));
      }
    }
  }

  if (Array.isArray(b.jobs)) {
    const legacy = b.max_bytes === undefined && b.start === undefined;
    const jobs = b.jobs;
    let budget = legacy ? MAX_BYTES : Math.min(MAX_BYTES, count(Math.floor(Number(b.max_bytes))) || DEFAULT_BYTES);
    const n = jobs.length;
    const start = Number.isSafeInteger(b.start) && b.start >= 0 && b.start < n ? b.start : 0;
    const order = [];
    for (let i = 0; i < n; i++) order.push((start + i) % n);
    const visit = order.slice(0, MAX_VISIT).filter((i) => typeof jobs[i] === "string" && HASH_RE.test(jobs[i]));
    // which jobs hold anything at all (one pipelined round trip), so idle jobs cost no script call
    let lens = null;
    if (visit.length) {
      try {
        lens = await pipeline(visit.flatMap((i) => { const k = jobKeys(jobs[i]); return [["LLEN", k.prog], ["LLEN", k.met], ["LLEN", k.evt]]; }));
      } catch (e) {
        console.error(String((e && e.message) || e));      // then look at every job
      }
    }
    const items = {}, read = {};
    let next = order.length > MAX_VISIT ? order[MAX_VISIT] : null, first = true, drained = 0;
    for (let v = 0; v < visit.length; v++) {
      const i = visit[v], h = jobs[i];
      if (lens && !Number(lens[3 * v]) && !Number(lens[3 * v + 1]) && !Number(lens[3 * v + 2])) continue;
      if (Object.prototype.hasOwnProperty.call(items, h)) continue;      // listed twice
      const k = jobKeys(h);
      attempted++;
      let r;
      try {
        r = await cmd("EVAL", DRAIN_LUA, "4", k.prog, k.met, k.evt, k.mark, String(budget), first ? "1" : "0", String(MARK_TTL));
      } catch (e) {
        failed++;
        console.error(String((e && e.message) || e));
        continue;
      }
      drained++;
      const [np, nm, more, ps, ms, raw, ne, es] = r;
      const list = Array.isArray(raw) ? raw : [];
      if (list.length) {
        first = false;
        budget -= list.reduce((a, s) => a + Buffer.byteLength(s) + 1, 0);
        items[h] = list.map((s) => { try { return JSON.parse(s); } catch { return null; } }).filter(Boolean);
        read[h] = { p: Number(np) || 0, m: Number(nm) || 0, e: Number(ne) || 0, ps: Number(ps) || 0, ms: Number(ms) || 0, es: Number(es) || 0 };
      }
      if (Number(more)) { next = i; break; }
    }
    if (legacy) {
      // an old coordinator expects what it got to be gone: delete it now (what fails to delete is seen again)
      for (const [h, rd] of Object.entries(read)) {
        try { await ack(h, rd); } catch (e) { console.error(String((e && e.message) || e)); }
      }
      out.items = items;
    } else {
      Object.assign(out, { items, read, next });
    }
    if (attempted && failed === attempted && !drained) return res.status(500).json({ error: "storage error" });
  } else if (attempted && failed === attempted) {
    return res.status(500).json({ error: "storage error" });
  }
  out.failed = failed;
  return res.status(200).json(out);
});
