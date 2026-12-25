// Cloud job routes: /api/job/control and /api/job/progress with "Authorization: Bearer <job_token>" (the
// credential stays out of request paths and logs). An unknown or malformed token gets 404 (malformed: before any
// Redis call; unknown: after exactly one read, Mac presence is fetched only once the control doc is found).
// The older token-in-path routes (/api/control/{token}, /api/progress/{token}) are retired: they
// answer 410 without touching storage (legacyGone).
import { cmd, sha256, controlView, readBody, kvConfigured, TOKEN_RE, guarded, jobKeys, PUSH_LUA, itemClass,
         PROG_CAP, PROG_HARD, EVT_CAP, MET_CAP_BYTES, LIST_TTL, SEQ_TTL } from "./kv.js";

// The retired token-in-path routes: any request -> 410, no storage access, nothing stored.
export function legacyGone(req, res) {
  res.setHeader("Cache-Control", "no-store");
  return res.status(410).json({ error: "this notebook's mlp.py is outdated; copy the current one" });
}

const ITEMS_PER_REQUEST = 20;
const ITEM_MAX = 64 * 1024;

// "Authorization: Bearer <token>" -> the token, or "" (a query string is never read on these routes)
export function headerToken(req) {
  const m = /^Bearer[ \t]+(\S+)[ \t]*$/i.exec(String((req.headers && req.headers.authorization) || ""));
  return m ? m[1] : "";
}

function parse(doc) {
  try { return typeof doc === "string" ? JSON.parse(doc) : doc; } catch { return {}; }
}

// GET: the job's desired state + when the Mac was last seen.
export const controlRoute = (tokenOf) => guarded(async function handler(req, res) {
  res.setHeader("Cache-Control", "no-store");
  if (req.method !== "GET") return res.status(405).json({ error: "method not allowed" });
  if (!kvConfigured()) return res.status(503).json({ error: "storage not configured" });
  const token = String(tokenOf(req) || "");
  if (!TOKEN_RE.test(token)) return res.status(404).json({ error: "unknown job" });
  const doc = await cmd("GET", `ctl:${sha256(token)}`);
  if (!doc) return res.status(404).json({ error: "unknown job" });
  const mac = await cmd("GET", "mac");
  return res.status(200).json(controlView(doc, mac));
});

// POST {items: [...]} (or one item): buffers progress/metrics/events for the coordinator's drain and answers
// with the job's control doc, so a job needs one request per poll. `buffered` = items stored (at most 20 per
// request; an item over 64 KB or not an object is skipped). Finished job: 410 with its control doc, nothing
// written (a job with a pending cancel still reads it here and reports back).
// Backpressure: metrics items over the job's byte cap and events/state items over its count cap
// are refused, never evicting older ones: 429 {"error": "metrics buffer full" | "events buffer full",
// buffered, refused: [indices into `items` of the refused items], control}. Everything else in the request
// (plain progress, and of each class the prefix that fits) is still stored and counted.
export const progressRoute = (tokenOf) => guarded(async function handler(req, res) {
  res.setHeader("Cache-Control", "no-store");
  if (req.method !== "POST") return res.status(405).json({ error: "method not allowed" });
  if (!kvConfigured()) return res.status(503).json({ error: "storage not configured" });
  const token = String(tokenOf(req) || "");
  if (!TOKEN_RE.test(token)) return res.status(404).json({ error: "unknown job" });
  const h = sha256(token);
  const doc = await cmd("GET", `ctl:${h}`);
  if (!doc) return res.status(404).json({ error: "unknown job" });
  const c = parse(doc) || {};
  if (c.finished === true || c.state === "finished") {
    return res.status(410).json({ error: "job finished", control: controlView(c, null) });
  }
  const mac = await cmd("GET", "mac");
  const b = await readBody(req);
  const now = Date.now();
  const args = [], index = [];
  (Array.isArray(b.items) ? b.items : [b]).slice(0, ITEMS_PER_REQUEST).forEach((it, i) => {
    if (!it || typeof it !== "object" || Array.isArray(it)) return;
    const o = { ...it, received_at: now / 1000 };
    delete o.seq;                       // the relay assigns seqs; a client's own is never stored
    const s = JSON.stringify(o);
    if (s.length > ITEM_MAX) return;
    args.push(itemClass(o), s);
    index.push(i);
  });
  let refusedM = 0, refusedE = 0, refused = [];
  if (args.length) {
    const k = jobKeys(h);
    const r = await cmd("EVAL", PUSH_LUA, "5", k.prog, k.met, k.seq, k.metb, k.evt, String(now), String(PROG_CAP),
                        String(MET_CAP_BYTES), String(LIST_TTL), String(SEQ_TTL), String(EVT_CAP), String(PROG_HARD), ...args);
    if (!Array.isArray(r) || r.length < 8) throw new Error("kv: unexpected push reply");
    refusedM = Math.max(0, Number(r[3]) || 0);
    refusedE = Math.max(0, Number(r[6]) || 0);
    refused = (Array.isArray(r[7]) ? r[7] : []).map((n) => index[Number(n) - 1]).filter((x) => x !== undefined);
  }
  const buffered = args.length / 2 - refusedM - refusedE;
  if (refusedM > 0 || refusedE > 0) {
    return res.status(429).json({ error: refusedE > 0 ? "events buffer full" : "metrics buffer full", buffered, refused,
                                  control: controlView(doc, mac) });
  }
  return res.status(200).json({ ok: true, buffered, control: controlView(doc, mac) });
});
