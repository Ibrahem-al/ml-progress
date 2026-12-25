// Minimal Upstash Redis REST client (no dependencies). Env vars are injected by the Vercel
// Marketplace "Upstash for Redis" integration (KV_REST_API_* or UPSTASH_REDIS_REST_*).
import crypto from "node:crypto";

const URL_ = process.env.KV_REST_API_URL || process.env.UPSTASH_REDIS_REST_URL;
const TOKEN = process.env.KV_REST_API_TOKEN || process.env.UPSTASH_REDIS_REST_TOKEN;

export function kvConfigured() { return Boolean(URL_ && TOKEN); }

async function call(path, body) {
  const r = await fetch(URL_ + path, {
    method: "POST",
    headers: { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!r.ok) throw new Error(`kv ${r.status}`);
  return r.json();
}
// Upstash answers HTTP 200 even when a command inside a pipeline/transaction failed: each entry is then
// {error} instead of {result}. Any error (or a malformed reply) throws, so callers answer 5xx, never ok.
function results(r, n) {
  if (!Array.isArray(r) || r.length !== n) throw new Error((r && r.error) ? `kv: ${r.error}` : "kv: unexpected reply");
  return r.map((x) => {
    if (!x || typeof x !== "object" || x.error !== undefined) throw new Error(`kv: ${(x && x.error) || "bad entry"}`);
    return x.result;
  });
}
export async function cmd(...args) {
  const r = await call("", args);
  if (!r || typeof r !== "object" || r.error !== undefined) throw new Error(`kv: ${(r && r.error) || "unexpected reply"}`);
  return r.result;
}
export async function pipeline(cmds) { return results(await call("/pipeline", cmds), cmds.length); }
export async function multi(cmds) { return results(await call("/multi-exec", cmds), cmds.length); }

// Wraps a route: a storage failure becomes a generic 500 (no details leak to the caller).
export function guarded(fn) {
  return async (req, res) => {
    try {
      return await fn(req, res);
    } catch (e) {
      console.error(String((e && e.message) || e));
      res.setHeader("Cache-Control", "no-store");
      return res.status(500).json({ error: "storage error" });
    }
  };
}

export function sha256(s) { return crypto.createHash("sha256").update(String(s)).digest("hex"); }

export function authorized(req) {
  const want = process.env.PUBLISH_TOKEN || "";
  const got = (req.headers.authorization || "").replace(/^Bearer\s+/i, "");
  if (!want || !got) return false;
  const a = Buffer.from(sha256(want)), b = Buffer.from(sha256(got));
  return crypto.timingSafeEqual(a, b);
}

export function controlView(doc, mac) {
  if (!doc) return null;
  const c = typeof doc === "string" ? JSON.parse(doc) : doc;
  const m = mac ? (typeof mac === "string" ? JSON.parse(mac) : mac) : {};
  return { ...c, mac_last_seen: m.last_seen ?? null, mac_asleep: Boolean(m.asleep ?? c.mac_asleep) };
}

export async function readBody(req) {
  if (req.body && typeof req.body === "object") return req.body;
  if (typeof req.body === "string") return JSON.parse(req.body || "{}");
  return {};
}
export const TOKEN_RE = /^[A-Za-z0-9_-]{20,64}$/;

// Versioned snapshot write, atomic in Redis: KEYS[1] = snapshot, KEYS[2] = its rev, ARGV[1] = the snapshot
// JSON, ARGV[2] = its rev. Stored only if the rev is greater than the stored one, so an older publish that
// finishes last can't put back what a newer one removed. A missing rev counts as 0 on both sides: a
// coordinator from before revs can still publish while no rev has ever been stored, never after.
// Returns {1, rev} when stored, {0, stored rev} when stale.
export const SNAPSHOT_CAS = `local cur = tonumber(redis.call('GET', KEYS[2]) or '0') or 0
local rev = tonumber(ARGV[2]) or 0
if rev > cur or (rev == 0 and cur == 0) then
  redis.call('SET', KEYS[1], ARGV[1])
  if rev > cur then
    redis.call('SET', KEYS[2], ARGV[2])
  end
  return {1, rev}
end
return {0, cur}`;

// ------------------------------------------------------------------ cloud job buffers
// Per job (h = sha256(job_token)), three lists:
//   prog:<h>  plain progress reports (no state change): replaceable, coalesced to the newest PROG_CAP.
//   evt:<h>   events and every item that changes or reports a state (state, resumed_from_step, released,
//             exited, end_reason): never evicted. At EVT_CAP items, new ones are refused (backpressure, 429)
//             and the job keeps them until the Mac has drained the list.
//   met:<h>   metrics items, at most MET_CAP_BYTES (counted in metb:<h>); never evicted either: at the byte cap,
//             new metrics items are refused and the job keeps them in its own spool.
// Every item gets a relay-assigned seq, spliced in as its first field ({"seq":N,...}), increasing per job across
// all three lists. seq:<h> holds the last one; it is seeded from the clock (ms * 1000), so even after that key
// expires a new seq is larger than every seq handed out before. Items stored by the relay before seqs existed
// have none: they count as seq 0 (oldest). Items an older relay left in prog: (events and state
// items among them) are never coalesced away: trimming stops at the first such item (up to PROG_HARD items).
export const PROG_CAP = 50;
export const PROG_HARD = 300;
export const EVT_CAP = 2000;
export const MET_CAP_BYTES = 20 * 1024 * 1024;
export const LIST_TTL = 7 * 86400;
export const SEQ_TTL = 30 * 86400;
export const MARK_TTL = 86400;
export const jobKeys = (h) => ({ prog: `prog:${h}`, met: `met:${h}`, seq: `seq:${h}`, metb: `metb:${h}`, mark: `mark:${h}`, evt: `evt:${h}` });

// Which list an item goes to: "m" metrics, "e" events and anything that carries a state, "p" plain progress.
export function itemClass(it) {
  if (it.kind === "metrics") return "m";
  if (it.kind === "event") return "e";
  for (const k of ["state", "resumed_from_step", "released", "exited", "end_reason"]) if (it[k] !== undefined) return "e";
  return "p";
}

// Append, assigning seqs, in one atomic step (concurrent POSTs from one job never interleave a lower seq
// behind a higher one). KEYS: prog, met, seq, metb, evt. ARGV: now (ms), prog cap, met cap (bytes), list TTL,
// seq TTL, evt cap (items), prog hard cap, then pairs (class "p"/"e"/"m", item JSON starting with "{" and
// holding no seq).
// A metrics item that would take met: over the byte cap is refused, and so is every metrics item after it in
// the same request; the same for events at the evt: cap (what is stored of each class is always a prefix, so a
// client can resend the tail). Nothing in met: or evt: is ever evicted. Refused items get no seq.
// Returns {prog items added, met items added, prog items coalesced away, met items refused, last seq,
// evt items added, evt items refused, {pair numbers (1-based) of the refused items}}.
export const PUSH_LUA = `local function plain(s)
  return not (string.find(s, '"kind":"event"', 1, true) or string.find(s, '"state":', 1, true) or
    string.find(s, '"resumed_from_step":', 1, true) or string.find(s, '"released":', 1, true) or
    string.find(s, '"exited":', 1, true) or string.find(s, '"end_reason":', 1, true))
end
local seq = tonumber(redis.call('GET', KEYS[3]) or '0') or 0
local floor = (tonumber(ARGV[1]) or 0) * 1000 - 1
if floor > seq then seq = floor end
if redis.call('EXISTS', KEYS[2]) == 0 then redis.call('DEL', KEYS[4]) end
local cap = tonumber(ARGV[3]) or 0
local ecap = tonumber(ARGV[6]) or 0
local total = tonumber(redis.call('GET', KEYS[4]) or '0') or 0
local elen = redis.call('LLEN', KEYS[5])
local np, nm, ne, bytes, refused, erefused = 0, 0, 0, 0, 0, 0
local which = {}
for i = 8, #ARGV - 1, 2 do
  local s = '{"seq":' .. string.format('%.0f', seq + 1) .. ',' .. string.sub(ARGV[i + 1], 2)
  if ARGV[i] == 'm' then
    if refused > 0 or total + bytes + #s > cap then
      refused = refused + 1
      which[#which + 1] = math.floor((i - 6) / 2)
    else
      seq = seq + 1
      redis.call('RPUSH', KEYS[2], s)
      nm = nm + 1
      bytes = bytes + #s
    end
  elseif ARGV[i] == 'e' then
    if erefused > 0 or elen + ne >= ecap then
      erefused = erefused + 1
      which[#which + 1] = math.floor((i - 6) / 2)
    else
      seq = seq + 1
      redis.call('RPUSH', KEYS[5], s)
      ne = ne + 1
    end
  else
    seq = seq + 1
    redis.call('RPUSH', KEYS[1], s)
    np = np + 1
  end
end
redis.call('SET', KEYS[3], string.format('%.0f', seq), 'EX', ARGV[5])
local dp = 0
if np > 0 then
  local len = redis.call('LLEN', KEYS[1])
  local pcap, hard = tonumber(ARGV[2]) or 0, tonumber(ARGV[7]) or 0
  while len > pcap do
    if len <= hard and not plain(redis.call('LINDEX', KEYS[1], 0)) then break end
    redis.call('LPOP', KEYS[1])
    dp = dp + 1
    len = len - 1
  end
  redis.call('EXPIRE', KEYS[1], ARGV[4])
end
if ne > 0 then
  redis.call('EXPIRE', KEYS[5], ARGV[4])
end
if nm > 0 then
  redis.call('INCRBY', KEYS[4], tostring(bytes))
  redis.call('EXPIRE', KEYS[2], ARGV[4])
  redis.call('EXPIRE', KEYS[4], ARGV[4])
end
return {np, nm, dp, refused, string.format('%.0f', seq), ne, erefused, which}`;

// Read without deleting: the three lists merged oldest first (by seq), stopping before ARGV[1] bytes (each item
// counts its length + 1). ARGV[2] = "1": return the first item even if it alone is over the budget (so a
// drain always makes progress). Records the last seq read per list in KEYS[4] ("<prog> <met> <evt>", TTL
// ARGV[3]) for the ack. KEYS: prog, met, evt, mark.
// Returns {prog items read, met items read, more left (1/0), last prog seq, last met seq, {items},
// evt items read, last evt seq}.
export const DRAIN_LUA = `local function seqof(s) return tonumber(string.match(s, '^{"seq":(%d+),')) or 0 end
local budget = tonumber(ARGV[1]) or 0
local W = 100
local bufs, ix, off, done = {{}, {}, {}}, {1, 1, 1}, {0, 0, 0}, {false, false, false}
local cnt, last = {0, 0, 0}, {0, 0, 0}
local out, used = {}, 0
local function head(i)
  if ix[i] > #bufs[i] and not done[i] then
    bufs[i] = redis.call('LRANGE', KEYS[i], tostring(off[i]), tostring(off[i] + W - 1))
    off[i] = off[i] + #bufs[i]
    ix[i] = 1
    if #bufs[i] < W then done[i] = true end
  end
  return bufs[i][ix[i]]
end
while true do
  local i, s = 0, nil
  for k = 1, 3 do
    local h = head(k)
    if h and (not s or seqof(h) < seqof(s)) then i, s = k, h end
  end
  if not s then break end
  if used + #s + 1 > budget and not (ARGV[2] == '1' and #out == 0) then break end
  out[#out + 1] = s
  used = used + #s + 1
  cnt[i] = cnt[i] + 1
  ix[i] = ix[i] + 1
  local q = seqof(s)
  if q > last[i] then last[i] = q end
end
if #out > 0 then
  redis.call('SET', KEYS[4], string.format('%.0f %.0f %.0f', last[1], last[2], last[3]), 'EX', ARGV[3])
end
local more = 0
if head(1) or head(2) or head(3) then more = 1 end
return {cnt[1], cnt[2], more, string.format('%.0f', last[1]), string.format('%.0f', last[2]), out,
  cnt[3], string.format('%.0f', last[3])}`;

// Acknowledge: remove the first ARGV[1] prog, ARGV[2] met and ARGV[5] evt items (LTRIM), but never an item
// whose seq is above the last one read from its list: ARGV[3]/ARGV[4]/ARGV[6] (the ps/ms/es the drain
// returned, if the coordinator echoes them), else the mark the last drain left (an older two-field mark has
// no evt part: then evt items are not bounded by it). So items appended after the read always stay, even when
// coalescing dropped read items meanwhile. KEYS: prog, met, metb, mark, evt. Returns {prog, met, evt removed}.
export const ACK_LUA = `local function seqof(s) return tonumber(string.match(s, '^{"seq":(%d+),')) or 0 end
local mark = redis.call('GET', KEYS[4])
local mp, mm, me = nil, nil, nil
if mark then mp, mm, me = string.match(mark, '^(%d+) (%d+) ?(%d*)$') end
local lim = {tonumber(ARGV[3]) or tonumber(mp), tonumber(ARGV[4]) or tonumber(mm), tonumber(ARGV[6]) or tonumber(me)}
local want = {math.max(0, math.floor(tonumber(ARGV[1]) or 0)), math.max(0, math.floor(tonumber(ARGV[2]) or 0)),
  math.max(0, math.floor(tonumber(ARGV[5]) or 0))}
local list = {KEYS[1], KEYS[2], KEYS[5]}
local got = {0, 0, 0}
for i = 1, 3 do
  if want[i] > 0 then
    local h = redis.call('LRANGE', list[i], '0', tostring(want[i] - 1))
    local c, bytes = 0, 0
    for j = 1, #h do
      if lim[i] and seqof(h[j]) > lim[i] then break end
      c = c + 1
      bytes = bytes + #h[j]
    end
    if c > 0 then
      redis.call('LTRIM', list[i], tostring(c), '-1')
      if i == 2 then
        if redis.call('LLEN', KEYS[2]) == 0 then
          redis.call('DEL', KEYS[3])
        else
          redis.call('DECRBY', KEYS[3], tostring(bytes))
        end
      end
    end
    got[i] = c
  end
end
return got`;
