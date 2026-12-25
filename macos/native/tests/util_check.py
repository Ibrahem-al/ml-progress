"""util.cpp, public.cpp and re.cpp against core.py: the same input to both, every difference is printed.
  clang++ -std=c++20 -Os -fno-rtti -o util_check tests/util_check.cpp <re.o v.o> -framework CoreFoundation
  MLP_HOME=<temp> MLP_DB=<a state.db, see sample_db.py> MLP_PORT=78xx ../../venv/bin/python tests/util_check.py <util_check> [section..]
Sections: patterns uc fuzz text time (default: these), and public (needs util_check built with -DWITH_CORE and every object but
util.o and main.o): the snapshot of altered copies of MLP_DB, `public:3-7` for the copies made
with seeds 3 to 7 (0: unaltered). One takes Python up to a minute."""
import json
import os
import random
import re
import signal
import sqlite3
import subprocess
import sys
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
from coordinator import core as C, oslayer  # noqa: E402

assert C.ISOLATED and os.path.realpath(C.DB_PATH) != os.path.realpath(os.path.expanduser("~/.ml-progress/state.db"))
BIN = sys.argv[1]
SECTIONS = sys.argv[2:] or ["patterns", "uc", "fuzz", "text", "time"]
bad = 0


def run(mode, lines=()):
    p = subprocess.run([BIN, mode], input="".join(json.dumps(x) + "\n" for x in lines), capture_output=True, text=True)
    if p.returncode:
        raise SystemExit("%s %s ended with %d %s" % (BIN, mode, p.returncode, p.stderr[-500:]))
    return p.stdout.split("\n")[:-1]


def differ(what, *a):
    global bad
    bad += 1
    if bad <= 40:
        print("DIFF", what, *["\n   %s" % str(x)[:600] for x in a])


# ------------------------------------------------------------------ the patterns are the original ones
def patterns():
    alt = lambda s: s.replace(C._SECRET_ALT, "|".join(sorted(C._SECRET_ALT.split("|"))))  # noqa  (a set: any order)
    got = json.loads(run("patterns")[0])
    size = 0
    for name, (pat, flags, mem) in got.items():
        rx = getattr(C, "_" + name)
        mine = re.sub(r"proxy\\-authorization\|[^)]*", lambda m: "|".join(sorted(m.group(0).split("|"))), pat)
        size += mem
        if mine != alt(rx.pattern) or bool(flags & 1) != ("(?i)" not in pat and bool(rx.flags & re.I)):
            differ("pattern " + name, pat, rx.pattern)
    if json.loads(run("names")[0]) != C.machine_names(True):
        differ("machine_names", run("names")[0], C.machine_names(True))
    # the memory reserve for every size of machine: coordinator/oslayer.py works it out once, for this one
    with open(oslayer.__file__) as f:
        rule = re.search(r"^RAM_RESERVE_GB = (.+)$", f.read(), re.M).group(1)
    sizes = [k * 2 ** 28 for k in range(1, 4 * 130)]
    want = [eval(rule, {"psutil": types.SimpleNamespace(virtual_memory=lambda: types.SimpleNamespace(total=n))}) for n in sizes]
    if [int(x) for x in run("reserve", sizes)] != want:
        differ("ram_reserve_gb", run("reserve", sizes), want)
    names = {n[1:] for n in dir(C) if n.endswith("_RE") and isinstance(getattr(C, n), re.Pattern)}
    print("patterns: %d compared, %d bytes compiled; not in util.cpp: %s" % (len(got), size, sorted(names - set(got))))


# ------------------------------------------------------------------ character classes
def uc():
    n = 0
    diffs = {"class": 0, "lower": 0, "decimal": 0, "casefold": 0}
    import unicodedata
    for line in run("uc"):
        cp, cls, low, dec, fold = line.split(" ")
        c = chr(int(cp, 16))
        if unicodedata.category(c) == "Cn":      # not in this Python's Unicode yet
            continue
        n += 1
        want = (1 if re.match(r"\w", c) else 0) | (2 if re.match(r"\d", c) else 0) | (4 if re.match(r"\s", c) else 0)
        for k, x, y in (("class", int(cls), want), ("lower", chr(int(low, 16)), c.lower()[0]),
                        ("decimal", int(dec), unicodedata.decimal(c, -1)), ("casefold", "".join(chr(int(f, 16)) for f in fold.split(",") if f), c.casefold())):
            if x != y:
                diffs[k] += 1
                if diffs[k] <= 8:
                    print("  uc %s U+%s %s: %r, Python %r" % (k, cp, unicodedata.name(c, "?"), x, y))
    print("uc: %d characters, differences: %s" % (n, diffs))


# ------------------------------------------------------------------ the engine against `re`
MLP_PATTERNS = [
    (r"(?:&&|\|\||;\s|\s\|\s|\$\(|`|2>&1|>>|>/|\s<\s)", 0), (r"^[A-Za-z_][A-Za-z0-9_]*=\S+", 0), (r"(?:^|\s)--?[A-Za-z][A-Za-z0-9_-]*=\S+", 0),
    (r"(?:^|\s)(?:--[A-Za-z][A-Za-z0-9_-]*|-[A-Za-z]{1,4})(?=\s|$)", 0), (r"(?:\.(?:py|sh|zsh|bash|js|ts|cjs|mjs|rb|pl)\b|/)", re.I),
    (r"(?:^|(?<=[\s(\"'=:,]))(?:%s(?:\\ |[^\s'\"),;])*)" % C._ROOTS, 0), (r"(?:^|(?<=[\s(\"'=:,]))(?:%s[^\s'\"),;]*)" % C._WDRIVE, re.I),
    (r"(?i)(\b[A-Za-z0-9_]*?(?:token|secret|password|passwd|api[_-]?key|auth[_-]?key|access[_-]?key|private[_-]?key))"
     r"([\"']?\s*[=:]\s*)(?!\[secret\])(?:\"[^\"]*\"|'[^']*'|\S+)", 0),
    (r"[\x00-\x1f\x7f]+", 0), (r"[\W_]+", 0), (r"(?:[.!?]\s+|;\s+|\s+—\s+)", 0), (r"\[(?:path|secret)\]", 0),
    (r"^(?:python(?:\d+(?:\.\d+)?)?|pytest|bash|sh|zsh|pip3?|g\+\+|go|make)\b", re.I),
    (r"""^NAMES\s*=\s*["']([^"'\n]+)["']""", re.M), (r"https://[^\s/?#@]+(?:/[^\s?#]*)?$", re.I), (r"^[\w.-]+/[\w.-]+$", 0),
    (r"\|(?:nan|spike|stall)(?:\|private)?$", 0), (r"loss|err|perplex|ppl|mse|mae|rmse|wer|cer|nll", re.I),
    (C._METRIC_FLAG_RE.pattern, re.S), (r"(?<=foo|bar)x", 0), (r"(?<!ab|cd)x", 0), (r"(?P<q>['\"]).*?(?P=q)", re.S)]


def expected(pat, flags, tmpl, texts):
    rx = re.compile(pat, flags)
    out = []
    for t in texts:
        ms = [[m.start(), m.end()] + list(m.groups()) for m in rx.finditer(t)]
        h = rx.match(t)
        out.append([ms, bool(rx.fullmatch(t)), h.group(0) if h else None, rx.sub(tmpl, t), ["" if x is None else x for x in rx.split(t, 2)]])
    return out


def rnd_pattern(r, depth=0, st=None):
    atoms = ["a", "b", "k", "s", "i", "A", "_", " ", "-", "1", ".", r"\w", r"\d", r"\s", r"\W", r"\S", r"\D", "[ab]", "[^a]", "[a-k]", r"[^\s_]", r"[\w-]", "é", "[é-ü]", r"\.", r"\n", "[^\n]", "ß"]
    parts = []
    for _ in range(r.randint(1, 4)):
        k = r.random()
        if k < 0.55 or depth > 2:
            x = r.choice(atoms)
        elif k < 0.68:
            x = "(?:%s|%s)" % (rnd_pattern(r, depth + 1, st), rnd_pattern(r, depth + 1, st))
        elif k < 0.78 and st["g"] < 4 and not st["look"]:
            st["g"] += 1
            x = "(%s)" % rnd_pattern(r, depth + 1, st)
        elif k < 0.84:
            x = r.choice([r"\b", r"\B", "^", "$"])
        elif k < 0.94:
            st["look"] += 1
            x = r.choice(["(?=%s)", "(?!%s)", "(?<=%s)", "(?<!%s)"]) % (rnd_pattern(r, 3, st))
            st["look"] -= 1
        else:
            x = "(?:%s)" % rnd_pattern(r, depth + 1, st)
        if r.random() < 0.35 and not x.startswith(("(?=", "(?!", "(?<", r"\b", r"\B", "^", "$")):
            x += r.choice(["*", "+", "?", "*?", "+?", "??", "{2}", "{1,2}", "{0,3}?", "{2,}"])
        parts.append(x)
    return "".join(parts)


def fuzz():
    import warnings
    warnings.simplefilter("ignore")
    r = random.Random(7)
    alpha = "aabbkksi AB_-1.\nééüßſKİı٣—"
    jobs = [(rx.pattern, rx.flags & (re.M | re.S) | (re.I if rx.flags & re.I and "(?i)" not in rx.pattern else 0))
            for n in dir(C) if isinstance(rx := getattr(C, n), re.Pattern)] + MLP_PATTERNS
    fixed = len(jobs)
    while len(jobs) < 12000 + fixed:
        p = rnd_pattern(r, 0, {"g": 0, "look": 0})
        try:
            re.compile(p)
        except re.error:
            continue
        jobs.append((p, r.choice([0, 0, re.I, re.M, re.S, re.I | re.M])))
    nasty = HAND + ["".join(r.choice(["a", "/", "tmp", "~", " ", "'", '"', "\\", ":", "C", ".", "@", "secret", "=", "key", "10", "e", "https://", "\n", "app", "[", "]", "{", "}", ","])
                            for _ in range(r.randint(1, 25))) for _ in range(1500)]
    q, want, slow = [], [], 0

    def late(*_):
        raise TimeoutError()
    signal.signal(signal.SIGALRM, late)
    for i, (p, f) in enumerate(jobs):
        rx = re.compile(p, f)
        texts = nasty if i < fixed else ["".join(r.choice(alpha) for _ in range(r.randint(0, 14))) for _ in range(12)]
        tmpl = r"<\1>" if rx.groups else "<>"
        fl = (1 if f & re.I else 0) | (2 if f & re.M else 0) | (4 if f & re.S else 0)
        signal.setitimer(signal.ITIMER_REAL, 5 if i < fixed else 0.05)        # (random patterns can take Python for ever)
        try:
            w = expected(p, f, tmpl, texts)
        except TimeoutError:
            slow += 1
            continue
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
        q.append([p, fl, tmpl, texts, rx.groups])
        want.append(w)
    n = 0
    caps = 0
    for i, ((p, f, _, texts, _g), w, line) in enumerate(zip(q, want, run("re", q))):
        g = json.loads(line)
        if isinstance(g, str) and i >= fixed and "too many" in g:
            continue
        if isinstance(g, str):
            differ("fuzz %r" % p, g)
            continue
        for t, x, y in zip(texts, g, w):
            n += 1
            if x != y and i >= fixed and [m[:2] for m in x[0]] == [m[:2] for m in y[0]] and x[1:3] == y[1:3] and re.search(r"\)(?:[*+?]|\{[^}]*\})\?", p):
                caps += 1           # Python itself mixes up groups inside a lazy repeat (a value the group cannot match)
            elif x != y:
                differ("fuzz %r flags %d on %r" % (p, f, t), x, y)
    print("fuzz: %d patterns (%d left out: too slow in Python), %d texts; %d with other groups in a lazy repeat" % (len(want), slow, n, caps))


# ------------------------------------------------------------------ the functions
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
TOK = "Ab3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW"
HAND = [
    "", " ", "a", "plain text without anything", "loss 0.123 at step 4500, lr 1e-4",
    "/" "Users/jane/My Project/final cut.mov done", "'/" "Users/jane/My Project/final cut.mov' done", '"/' 'Users/jane/x y/z" and "~/a b.txt"',
    "saved to /" "Users/jane/run\\ 1/ckpt.pt, ok", "see ~/x, (/tmp/a b/c.txt) and /opt/x;", "/Applications/Final Cut Pro.app/Contents/x", "open /Applications/Final Cut Pro.app now",
    "https://site.org/content/x and /content/drive/MyDrive/a.ipynb", "a/root/x /root/x -/etc/y", "/data/set one/train.csv x", "/tmp/", "~/", "/" "Users/", "/var/folders/ab/cd e.f",
    "C:\\Users\\jane\\My Docs\\a b.docx!", "C:/" "Users/jane/x y.txt", "D:\\\\data\\\\x", "c:\\x", "http://x:y", "xC:\\foo", '"C:\\Program Files\\x y" z', "'unclosed /" "Users/jane/x", '"/tmp/unclosed',
    "https://user:pw@host.com/p?q=1", "https://h.com/p?token=abc&x=1#frag", "https://h.com/?X-Amz-Signature=abc&X-Goog-Date=1&a=b.", "https://h.com/a?sig=x#access_token=zz&b=1!!!",
    "https://h.com/a?%73ig=x&k%65y=1&%E2%84%AAey=2&q=%zz&%20token%20=3", "https://h.com/?" + TOK, "https://h.com/?v=" + TOK + "&w=" + TOK.lower(), "https://h.com/" + TOK, "https://h.com/#" + TOK,
    "HTTPS://H.COM/?KEY=1", "https://a.b?&&=&x=&=y", "https://hooks.slack.com/services/T0/B0/xyz ok", "https://discordapp.com/api/webhooks/1/abc", "https://ptb.discord.com/api/webhooks/1/abc>",
    "Bearer abcdefgh123", "bearer  " + TOK, "Authorization: Basic dXNlcjpwdw==", "authorization=\"Bearer abc\"", "Proxy-Authorization: digest x", "Authorization: [secret]", "Cookie: a=b; c=d\nnext", "set-cookie : x=y",
    "Cookie: [secret]", JWT, "x " + JWT + ".", "eyJaaaaaa.bbbbb", "sk-abcdefghijkl1234", "ghp_ABCDEFGHIJKL1234", "github_pat_11ABCDEFG0abcdef", "hf_abcdefghijklmn", "xoxb-123456789012-abc", "AKIAIOSFODNN7EXAMPLE",
    "AIzaSyA-1234567890abcdef", "disk-abcdefghijklmnop", "token=abc", "my_token: 'a b c' x", "password = \"a b\" y", "api-key:zzz", "apikey=", "secret 'x y' z", "password \"q\"", "token \"[CLS]\"", "tokens: 512", "PASSWD : x",
    "secret=[secret]", "d41d8cd98f00b204e9800998ecf8427e", "12345678901234567890123456789012", TOK, "x" + TOK + "-", "ResNet50-ImageNet-finetuned-Abc12345", "A" * 40, "a1B" * 11, "a1B" * 11 + "https://x.y/" + "a1B" * 11,
    "a@b.co", "mail jane.doe+x@mail.example.com.", "@handle a@b", "x@y@z.com", "10.0.0.1", "10.0.0.1:8080", "8.8.8.8", "192.168.001.1", "1.2.3.4.5", "172.16.0.1/12", "172.32.0.1", "127.0.0.1.", "169.254.1.1", "100.64.0.1", "999.1.1.1",
    "٣.0.0.1", "10.0.0.٣", "fe80::1", "::1", "fd00:1:2::3", "2001:db8::1", "::", "1::2::3", ":1:2", "12:34:56", "a:b:c:d:e:f:1:2", "fe80:::1", "fc00:1:2:3:4:5:6:7", "fc00:1:2:3:4:5:6:7:8", "::1:", "fe80::1%en0", "fe80:0:0:0:0:0:0:1", "1:2:3:4:5:6:7::", "::2:3:4:5:6:7:8",
    '{"cookie": "abc", "a": 1}', '{"a": [1, {"key": {"x": 1}}], "b": 1.50, "c": NaN, "d": 123456789012345678901234567890}', '{"token": "x", "e": "\\u00e9\\ud83d\\ude00 \\ud800", "f": "é😀\x7f", "g": 1E400, "h": -0, "i": -0.0}',
    '{"secret": "[secret]", "b":1}', '{"key": 1, "key": 2, "k": "v", "k": 3}', '{"a": {"key": 1}, "a": 5}', '{"secret": "a", "b"', '  [{"password": null}]  ', '[1, 2, {"x": {"API_KEY ": 1}}]', '{"a":1}{"b":2}', "[" * 300 + "]" * 300,
    '{"a": "say \\"token\\": \\"abc\\""}', 'log: "token": "abc", "x": 1', 'cut "password": "abc', '\\"token\\": \\"abc\\", x', '"key": 12, "auth" : true}', '"key": [1, 2, "a]"] z', "{'cookie': 'x', 'b': 1}", "{'key': {'a': '}'}, 'b': 2}", "{'token': \"it's\"}",
    "{'token': 'x", "{'secret': [1, 2", "it's: a 'key' : 5", "{'auth': None, 'session': 'q\\'r'}", "'key': '[secret]'", '"x-api-key":"v"', "{'X-Auth-Token' : ('a', 'b')}", '{"sess\\u0069on": "x"}', '{"\\u212aey": 1}', '{" key ": 1}', '{"a\\/b": 1, "key": "x"}',
    "to\u212aen=abc", "pa\u017f\u017fword: x", "émail é@é.com", "über/" "Users/jane/ü ö.txt", "日本語 /tmp/日本 語.txt", "\u00a0token\u00a0=\u00a0x", "a\u2028b", "line1\nline2 /tmp/x\ny", "tab\t/tmp/a\tb", "\x00/tmp/x\x00", "e\u0301/tmp/\u0301x",
    "python train.py --lr 1", "python3.9 -m x", "bash run.sh", "Compare A && B", "why --not this", "uses --flag=1", "npm run build", "a || b", "$(x)", "Train the model", "TRAIN  the\u00a0model ", "train the model\n", "ß vs SS", "x" * 700,
    "1e3", " 1_000.5 ", "1__0", "_1", "1_", "inf", "-Infinity", "nan", "+.5", "5.", ".", "1e", "0x10", "1e999", "٣.٥", "1 2", "", "\u00a07\u00a0", "1e+05", "1_e5", "1e1_0", "--1", "infinit", "1.5.2", "1,5", "True",
]
VALUES = [None, True, False, 0, 1, -5, 1.0, 0.1, 1e22, 1e-7, 123456789012, [], {}, [1, "a", None, 2.5], {"cookie": "abc", "n": {"Token": [1]}, "é": "\u007f\u2028"},
          {"idea": 5, "why": None, "success": ["a"], "source": "user", "private": 1}, {"idea": "x" * 5000, "source": "nobody", "private": ""},
          {"step": {"key": 1}, "state": "done", "note": 1.0, "source": "research"}, {"step": "s", "state": ["done"], "note": "n" * 2500},
          {"metric": "m" * 400, "now": 1, "expected": "e", "verdict": "watch", "why": True, "checked_at": "1e3"}, {"verdict": "unusual", "now": [1], "expected": {"a": 1}, "checked_at": None}, {"checked_at": True}, {"checked_at": "x"},
          {"metric": 1, "source_url": None, "comparable": 0, "value": [1], "year": 2024, "extra": "e"}, {"comparable": None, "title": False}, {"comparable": "no"},
          {"x_label": 1, "y_label": None, "series": [{"name": 1, "points": [[1, 2], [3], "x", [None, "4", 5]], "private": 0, "zz": 1}, 5, {"points": "no"}, {"private": True, "name": "p"}]},
          {"series": "x", "bars": [{"label": 1, "value": [2], "x": 1}, {"label": "b", "value": 0.5, "private": 1, "source": "s"}, None]}, {"columns": ["a", 1, None], "rows": [[1, "a", [2]], "x", {"label": 1}, {"label": 3, "value": {"a": 1}, "note": None, "source_url": 5}]},
          {"columns": 5, "rows": 7}, {"value": {"token": 1}, "label": 5, "sub": None, "unit": 1}, {"text": "t" * 30000}, {"metric": "acc", "higher_is_better": 1, "rows": [{"label": "a", "value": 1, "private": "x"}, {"label": "b"}]}, {"higher_is_better": None}, {"title": "é" * 400}]


def corpus():
    """Every string of the tables that hold text, and every structure of their JSON columns."""
    db = sqlite3.connect("file:%s?mode=ro" % C.DB_PATH, uri=True)
    seen, structs = {}, {}

    def walk(v):
        if isinstance(v, str):
            seen[v] = 1
        elif isinstance(v, dict):
            for k, x in v.items():
                seen[k] = 1
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
    for t in ("events", "jobs", "sessions", "leases", "tabs", "versions", "baselines", "panels", "decisions", "flags", "outbox", "kv"):
        try:
            rows = db.execute("SELECT * FROM %s" % t)
        except sqlite3.OperationalError:
            continue
        for row in rows:
            for v in row:
                if isinstance(v, str) and v not in seen:
                    seen[v] = 1
                    if v[:1] in "{[" and v:
                        try:
                            j = json.loads(v)
                        except ValueError:
                            continue
                        structs[v] = j
                        walk(j)
    return list(seen), list(structs.values())


def quiet(f):
    try:
        return f()
    except C.ApiError as e:
        return ["ApiError", e.status, e.msg]
    except (TypeError, ValueError):
        return "BadInput"


def answers(v):
    o = []
    if isinstance(v, str):
        o += [f(v) for f in (C.scrub_text, C.redact_json_text, C.redact_repr_text, C._redact_nested)]
        o += [quiet(lambda: C.job_explanation(v, "Train the model")), quiet(lambda: C.job_explanation(v, v)),
              C.fnum(v, -1), C.src(v), C._url_param_secret(v, "x"), C._url_param_secret("x", v), C._url_params(v)]
    o += [C.text(v), C.text(v, 20), C.scalar(v), C.redact(v), C.fnum(v), quiet(lambda: C.as_list(v, "x"))]
    if isinstance(v, dict):
        o += [C.clean_idea(v), C.clean_plan_item(v), C.clean_health_item(v, 5), C.clean_baseline(v)]
        for k in ("line", "bar", "table", "stat", "text", "comparison", "other"):
            o += [C.clean_spec(k, v), C.public_spec(k, v)]
    return o


def text():
    strings, structs = corpus()
    r = random.Random(3)
    # pieces of the hand-made cases next to each other, in quotes, cut in the middle
    mixed = []
    for _ in range(12000):
        a, b = r.choice(HAND), r.choice(HAND)
        x = r.choice(["%s %s", "%s%s", "'%s' %s", '"%s", %s', "%s: %s", '{"m": "%s", "key": "%s"}', "(%s) %s"]) % (a[:300], b[:300])
        i = r.randint(0, len(x))
        mixed.append(x if r.random() < .6 else x[:i] if r.random() < .5 else x[i:])
    vals = HAND + mixed + VALUES + structs + strings
    t = time.time()
    want = [json.dumps(answers(v)) for v in vals]
    t1 = time.time()
    got = run("text", vals)
    t2 = time.time()
    if len(got) != len(vals):
        differ("text: %d answers for %d values" % (len(got), len(vals)))
    for v, w, g in zip(vals, want, got):
        if w != g:
            a, b = json.loads(w), json.loads(g)
            for i, (x, y) in enumerate(zip(a, b)):
                if json.dumps(x) != json.dumps(y):
                    differ("text %r answer %d" % (str(v)[:300], i), "python %r" % (x,), "c++    %r" % (y,))
                    break
            else:
                differ("text (order?) %r" % str(v)[:300], w, g)
    print("text: %d values (%d strings and %d structures of the database), python %.1f s, c++ %.1f s" % (len(vals), len(strings), len(structs), t1 - t, t2 - t1))


# ------------------------------------------------------------------ time per scrub_text
def timing():
    n = 20000
    cases = {"short text": "Epoch 12 finished: val loss 0.4312, accuracy 91.2 % (best so far)", "id": "s_0a1b2c3d4e5f", "200 characters": "The run improved after the learning rate change; see the note about warmup. " * 3,
             "a*n": "a" * n, "A1b-*n": "A1b-" * (n // 4), "a.*n": "a." * (n // 2), "1.*n": "1." * (n // 2), ":a*n": ":a" * (n // 2), "/tmp/*n": "/tmp/" * (n // 5), "\\ *n": "/tmp/" + "\\ " * (n // 2), "a@*n": "a@" * (n // 2),
             "eyJ*n": "eyJaaaaa-" * (n // 9), "eyJ*n.": "eyJaaaaa-" * (n // 9) + ".", "quote /tmp *n": "'/tmp/ " * (n // 7), "\"*n": '"' * n, "'key': *n": "'key': " * (n // 7), "\"key\": [*n": '"key": [' * (n // 8), "[*n": "[" * (n // 2) + "]" * (n // 2), "https://?*n": "https://a.b/?" + "&" * n,
             "https....*n": "https://a.b/" + "." * n + "x", "https x*n": "https://x " * (n // 10), "token *n": "token " * (n // 6), "token spaces": "token" + " " * n, "bearer spaces": ("bearer" + " " * 50) * (n // 56), "1f:*n": "1f:" * (n // 3), "é*n": "é" * n, "/tmp a *n": "/tmp/a " * (n // 7),
             "C:\\a *n": "C:\\a " * (n // 5), "authorization *n": "authorization:" * (n // 14), "cookie *n": "cookie:" * (n // 7), "/Applications *n": "/Applications/" * (n // 14), "hex*n": "0f" * (n // 2), "-*n": "-" * n, "_ *n": "_ " * (n // 2),
             "'key': 'x\\": "'key': '" + "\\" * n, "\"\\*n": "\"\\" * (n // 2), "hooks": "https://hooks.slack.com/" * (n // 24), "discord": "https://" + "a-" * (n // 2)}
    got = [float(x) for x in run("time", cases.values())]
    for (k, v), g in zip(cases.items(), got):
        t = time.time()
        a = C.scrub_text(v)
        p = (time.time() - t) * 1e6
        print("  %-18s %6d chars %10.1f us   python %10.1f us" % (k, len(v), g, p))
        if g > 50000 or (g > 5000 and g > p):
            differ("slow: " + k)
    for v, line in zip(cases.values(), run("text", cases.values())):
        if json.loads(line)[0] != C.scrub_text(v):
            differ("text %r.." % v[:60])


# ------------------------------------------------------------------ the public snapshot
def alter(path, r, nothing_private=False):
    """Make all kinds of things private, orphaned, old or odd in a copy of the database."""
    db = sqlite3.connect(path)
    q = lambda sql, *a: db.execute(sql, a).fetchall()  # noqa
    pick = lambda table, share, key="id": [x[0] for x in q("SELECT %s FROM %s" % (key, table)) if r.random() < share]  # noqa
    last = q("SELECT MAX(id) FROM events")[0][0]
    evs = [x[0] for x in q("SELECT id FROM events ORDER BY id DESC LIMIT 700")]
    recent = [x[0] for x in q("SELECT session_id FROM jobs ORDER BY updated_at DESC LIMIT 60") if x[0]] or ["none"]
    for t, share in (("sessions", .02), ("jobs", .03), ("tabs", .15), ("versions", .1), ("baselines", .1), ("panels", .1), ("flags", .05), ("recaps", .1), ("decisions", .1)):
        db.executemany("UPDATE %s SET private=1 WHERE %s=?" % (t, "panel_id" if t == "panels" else "id"), [(i,) for i in pick(t, share, "panel_id" if t == "panels" else "id")])
    db.executemany("DELETE FROM sessions WHERE id=?", [(i,) for i in pick("sessions", .02)] + [(i,) for i in recent[:20] if r.random() < .1])
    db.executemany("UPDATE sessions SET private=1 WHERE id=?", [(i,) for i in recent if r.random() < .1])
    db.executemany("DELETE FROM jobs WHERE id=? AND state='finished'", [(i,) for i in pick("jobs", .01)])
    labels = [x[0] for x in q("SELECT label FROM jobs ORDER BY RANDOM() LIMIT 60")] + [x[0] for x in q("SELECT label FROM jobs WHERE private=1 LIMIT 40")] + ["it's a 'b'", "ab", None, "x'y"]
    for lab in labels[-3:] + ["it's a 'b'"]:
        db.execute("UPDATE jobs SET label=?, private=1 WHERE id=(SELECT id FROM jobs ORDER BY RANDOM() LIMIT 1)", (lab,))
    flags = q("SELECT id, msg, key FROM flags WHERE rule IN ('loss_spike','nan','stalled')")
    user = os.path.basename(os.path.expanduser("~"))
    host = C.socket.gethostname()
    tokens = [x[0] for x in q("SELECT job_token FROM jobs WHERE job_token != '' LIMIT 5")] or ["tok-abcdef"]
    odd = HAND + ["by %s on %s" % (user, host), "%sX x%s %s's" % (user, user, user.upper()), "%s." % host.lower(), "run %s with %s." % (tokens[0], tokens[1 % len(tokens)].upper()), "publish-token-Qx",
                  "a relaunch; waiting: its lease is queued (needs 5 GB)", "Anomaly flag: val loss in run 'x' is nan at step 5", "Anomaly flag: loss jumped to 5, over 3x its rolling median 1",
                  "Anomaly flag: a in run 'b' has not improved for 500 steps", "Anomaly flag: something else", {"a": 1}]
    for i in evs:
        if r.random() < .6:
            msg = r.choice([lambda: "'%s' is paused" % r.choice(labels), lambda: "Job '%s' and '%s' done" % (r.choice(labels), r.choice(labels)), lambda: r.choice(odd), lambda: "relaunch of x; waiting: its lease is queued (%d GB)" % r.randint(1, 9),
                            lambda: "Anomaly flag: %s" % r.choice(flags)[1] if flags else "x", lambda: None if r.random() < .1 else "it's '%s'" % r.choice(labels)])()
            db.execute("UPDATE events SET msg=?, private=?, inputs_from=?, job_id=CASE WHEN ? THEN NULL ELSE job_id END, session_id=? WHERE id=?",
                       (json.dumps(msg) if isinstance(msg, dict) else msg, int(r.random() < .05), r.choice([None, None, 1, 1500, 1700, 30000]), int(r.random() < .6), r.choice(recent + [None, "", "gone"]), i))
    kv = {"legacy_events_before": last - r.choice([0, 100, 300, 5000]), "quoted_events_before": last - r.choice([0, 200, 600]), "legacy_metrics_before": r.choice([1, 1597, 30000]),
          "legacy_rows_before": r.choice([0, time.time() - 86400 * r.randint(0, 40), time.time()]),
          "visibility_boundary": {"at": time.time() - 86400 * r.randint(0, 40), "metrics": r.choice([1, 1597, 20000]), "recaps": r.choice([1, 34, 60])}}
    for k, v in kv.items():
        db.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?,?)", (k, json.dumps(v)))
    st = {"publish_unmarked": r.random() < .5, "backends": {"mac": True, "colab": r.random() < .8, "kaggle": True}, "keep_warm_minutes": 7, "pause_cloud_on_sleep": r.random() < .5, "max_mac_jobs": r.choice([0, 1, 3])}
    for k, v in st.items():
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)", (k, json.dumps(v)))
    for b in ("colab", "kaggle", "mac"):
        if r.random() < .8:
            db.execute("INSERT OR REPLACE INTO capacity (backend, data, session_id, updated_at, private) VALUES (?,?,?,?,?)", (b, json.dumps(
                {"gpu": r.choice(odd[:60]), "gpu_count": 1, "vram_total_gb": 16, "vram_used_gb": r.random() * 16, "weekly_quota_left_h": r.choice([0, 5]), "secret": "zz"}), r.choice(recent + [None]), time.time(), int(r.random() < .5)))
    # work in the queue, and granted
    alive = [x for x in q("SELECT id, session_id, backend FROM jobs WHERE state != 'finished' ORDER BY RANDOM() LIMIT 30")]
    for n, (j, s, b) in enumerate(alive):
        db.execute("INSERT INTO leases (id, session_id, job_id, backend, cpu_cores, ram_gb, gpu, vram_gb, status, reason, created_at, private) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   ("l_t%d" % n, s, r.choice([j, j, None]), r.choice([b, "colab", "kaggle", "mac"]), r.choice([0, 1, 2.5, 100]), r.choice([0, 1, 200]), int(r.random() < .4), r.choice([0, 8, 99]),
                    r.choice(["queued", "queued", "granted"]), "secret reason of someone", time.time() - n, int(r.random() < .2)))
        db.execute("UPDATE jobs SET reason=?, step=?, resume_cmd=?, cancel_requested=?, desired=?, archived_at=NULL WHERE id=?", (r.choice(["heat", "detached: its process now runs 'x'", "waiting for resources: cap", "user", None, "in /tmp/x y.py"]),
                   r.choice([None, 0, 7]), r.choice(["me/note-book", "me/../x", "kaggle kernels push -p /nonexistent", KDIR, "kaggle kernels push -p '%s'" % KDIR, None]), int(r.random() < .3), r.choice(["running", "paused"]), j))
    db.executemany("UPDATE flags SET created_at=?, resolved_at=NULL, private=0, inputs_from=? WHERE id=?", [(r.choice([5, time.time()]), r.choice([None, 1, 2000, 36000]), i[0]) for i in flags if r.random() < .5])
    db.execute("UPDATE metrics SET private=1 WHERE id % 97 = ?", (r.randint(0, 96),))
    for t, k in (("panels", "panel_id"), ("baselines", "id")):
        for i in pick(t, .3, k):
            db.execute("UPDATE %s SET session_id=?, tab_id=?, %s=? WHERE %s=?" % (t, "updated_at" if t == "panels" else "created_at", k), (r.choice(recent + ["", None, "gone"]), None, r.choice([5, None, time.time()]), i))
    kinds = ["line", "bar", "table", "stat", "text", "comparison", "other"]
    for n, v in enumerate(VALUES):
        db.execute("INSERT INTO panels (panel_id, title, kind, spec, zone, updated_at, private) VALUES (?,?,?,?,?,?,0)", ("p_t%d" % n, r.choice(HAND), r.choice(kinds), json.dumps(v), "overview", time.time()))
        if isinstance(v, dict):
            db.execute("INSERT INTO baselines (data, created_at, private) VALUES (?,?,0)", (json.dumps(v), time.time()))
    for t in pick("tabs", .7):
        dicts = [v for v in VALUES if isinstance(v, dict)]
        db.execute("UPDATE tabs SET title=?, idea=?, plan=?, health=?, facts=?, plan_at=?, facts_at=?, health_checked_at=?, updated_at=? WHERE id=?",
                   (r.choice(HAND[1:]), json.dumps(r.choice(VALUES + [{"idea": r.choice(odd), "why": "w", "private": r.random() < .5}] * 40)), *[json.dumps(r.choice([5, None, "x", r.sample(dicts, 5) + [3, "s"], [{"label": r.choice(odd), "step": r.choice(odd), "value": r.choice(odd), "metric": "m", "session_id": r.choice(recent + [None] * 40), "private": r.random() < .3} for _ in range(9)]])) for _ in range(3)],
                    *[r.choice([None, 5, time.time()]) for _ in range(3)], time.time(), t))
    if nothing_private:                 # then old records without an owner are published too
        for t in ("sessions", "tabs", "jobs"):
            db.execute("UPDATE %s SET private=0" % t)
    db.commit()
    db.close()


KDIR = os.path.join(C.DATA, "note book")


def public(seeds):
    from coordinator.db import DB
    os.makedirs(KDIR, exist_ok=True)
    with open(os.path.join(KDIR, "kernel-metadata.json"), "w") as f:
        json.dump({"id": "someone/a-note.book"}, f)
    count, sizes, times = {}, [], []
    for seed in seeds:
        r = random.Random(seed)
        path, sj = os.path.join(C.DATA, "alt%d.db" % seed), os.path.join(C.DATA, "state%d.json" % seed)
        for x in ("", "-wal", "-shm"):
            if os.path.exists(path + x):
                os.unlink(path + x)
        subprocess.run(["cp", "-c", C.DB_PATH, path], check=True)
        if seed:
            alter(path, r, seed % 4 == 0)
        db = DB(path)
        core = C.Core(db)
        core.secrets = {"publish-token-Q", "short"}
        core.mac["ram_available_gb"] = r.choice([3, 20, 400])
        state = json.loads(json.dumps(core.build_state()))
        core.mac, core.guard = state["mac"], state["guard"]
        with open(sj, "w") as f:
            json.dump(state, f)
        t = time.time()
        snap = core.public_snapshot(state)
        t = time.time() - t
        docs = [core.relay_control_doc(j) for j in db.q("SELECT * FROM jobs WHERE backend != 'mac' AND state != 'finished' ORDER BY id")]
        docs += [core._public_reason(x) for x in ("heat", "detached: its process now runs job 'x'", "waiting for resources: 2 GB", "user", None, 5)]
        toks = [x["job_token"] for x in db.q("SELECT job_token FROM jobs WHERE job_token != '' LIMIT 40")]
        names = list(C.machine_names())
        words = toks + names + [x.upper() for x in names] + [x.replace("s", "\u017f").replace("i", "\u0131") for x in names] + [x.replace("k", "\u212a").replace("i", "\u0130") for x in names] + ["publish-token-Q", "PUBLISH-TOKEN-q", "short"]
        texts = HAND + [r.choice(["%s", "x%s", "%s's", "é%s é", "_%s_", "(%s)", "%s%s", "%s %s 1", "%s\u0131", "K%s"]).replace("%s", "\0").replace("\0", r.choice(words), 1).replace("\0", r.choice(words)) for _ in range(1500)] + VALUES
        want = [json.dumps(core.scrub(x)) for x in texts]
        p = subprocess.run([BIN, "public", path, sj], input="".join(json.dumps(x) + "\n" for x in texts), capture_output=True, text=True)
        if p.returncode:
            raise SystemExit("public ended with %d %s" % (p.returncode, p.stderr[-800:]))
        out = p.stdout.split("\n")[:-1]
        mine, mdocs = json.loads(out[0]), json.loads(out[1])
        snap = json.loads(json.dumps(snap))
        for a in (snap, mine):
            a.pop("generated_at")
            a["server"]["publish"].pop("last_at")
        for d in [x for x in docs + mdocs if isinstance(x, dict)]:
            d.pop("updated_at")
        def cmp(at, x, y):
            if json.dumps(x) == json.dumps(y):
                return
            if isinstance(x, dict) and isinstance(y, dict) and list(x) == list(y):
                for k in x:
                    cmp(at + "." + k[:40], x[k], y[k])
            elif isinstance(x, list) and isinstance(y, list) and len(x) == len(y):
                for i, (a, b) in enumerate(zip(x, y)):
                    cmp("%s[%d]" % (at, i), a, b)
            else:
                differ("seed %d %s" % (seed, at), "python " + json.dumps(x), "c++    " + json.dumps(y))
        cmp("snap", snap, mine)
        cmp("docs", docs, mdocs)
        for x, a, b in zip(texts, want, out[2:]):
            if a != b:
                differ("seed %d scrub %r" % (seed, x), a, b)
        if len(out) != len(texts) + 2:
            differ("answers", len(out), len(texts) + 2)
        for k, v in snap.items():
            count[k] = count.get(k, 0) + len(v) if isinstance(v, (list, dict)) else 0
        count["docs"] = count.get("docs", 0) + len(docs)
        count["idea"] = count.get("idea", 0) + sum(bool(x["idea"]) for x in snap["tabs"])
        for k in ("plan", "health", "facts", "recap"):
            count[k] = count.get(k, 0) + sum(len(x[k]) for x in snap["tabs"])
        for x in snap["queue"]:
            count["reason: %s" % x["reason"][:30]] = count.get("reason: %s" % x["reason"][:30], 0) + 1
        sizes.append(len(json.dumps(snap)))
        times.append((t * 1000, float(p.stderr.split()[-1])))
        db.close() if hasattr(db, "close") else None
        for x in ("", "-wal", "-shm"):
            if os.path.exists(path + x):
                os.unlink(path + x)
        os.unlink(sj)
    print("public: %d databases, snapshots of %s bytes; ms python, c++: %s\n  compared: %s" % (len(seeds), sizes, ", ".join("%.0f %.0f" % x for x in times), count))


for s in SECTIONS:
    if s.startswith("public"):
        a, _, b = (s.partition(":")[2] or "0-5").partition("-")
        public(range(int(a), int(b or a) + 1))
        continue
    {"patterns": patterns, "uc": uc, "fuzz": fuzz, "text": text, "time": timing}[s]()
print("%d differences" % bad)
sys.exit(bool(bad))
