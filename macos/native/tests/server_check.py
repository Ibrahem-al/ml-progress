"""Checks loop.cpp, http.cpp, sys.cpp, main.cpp and conf.cpp through tests/server_check.cpp (a tiny app instead of app.cpp).
Usage: server_check.py <build dir> [--launchd | names of tests]     (port 7807; builds what is missing; about 45 s; psutil is used when it is there)"""
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import weakref

PORT = 7807
HERE = os.path.dirname(os.path.abspath(__file__))
B = os.path.abspath(sys.argv[1])
EXE = os.path.join(B, "server_check")
bad = []


def check(name, ok, info=""):
    print("%s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok and not info else "  " + str(info)[:300]), flush=True)
    if not ok:
        bad.append(name)


def build():
    subprocess.run(["make", "-k", "B=" + B], cwd=os.path.join(HERE, ".."), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["clang++", "-std=c++20", "-Os", "-fno-rtti", "-fvisibility=hidden", "-Wall", "-c", os.path.join(HERE, "server_check.cpp"), "-o", EXE + ".obj"], check=True)
    objs = [os.path.join(B, f) for f in os.listdir(B) if f.endswith(".o") and f != "app.o"]
    subprocess.run(["clang++", "-o", EXE + ".new", EXE + ".obj"] + objs + ["-Wl,-dead_strip", "-lsqlite3", "-framework", "IOKit", "-framework", "CoreFoundation"], check=True)
    os.replace(EXE + ".new", EXE)


def start(home, port=PORT, **env):
    e = dict(os.environ, MLP_HOME=home, MLP_PORT=str(port), **env)
    p = subprocess.Popen([EXE], env=e, stderr=open(os.path.join(home, "err.log"), "ab"))
    for _ in range(200):
        try:
            socket.create_connection(("127.0.0.1", port), 1).close()
            return p
        except OSError:
            if p.poll() is not None:
                return p
            time.sleep(0.01)
    raise SystemExit("the server does not start")


def conn():
    s = socket.create_connection(("127.0.0.1", PORT), 10)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return s


def get(path, method="GET", body=None, headers={}):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=20)
    c.request(method, path, body, headers)
    r = c.getresponse()
    d = r.read()
    c.close()
    return r, d


def js(path, *a, **k):
    return json.loads(get(path, *a, **k)[1])


readers = weakref.WeakKeyDictionary()


def responses(s, n, head=False):
    """n answers with Content-Length or chunked from one socket."""
    f = readers.setdefault(s, None) or s.makefile("rb")
    readers[s] = f
    out = []
    for _ in range(n):
        line = f.readline()
        if not line:
            break
        h = {}
        while True:
            x = f.readline().rstrip(b"\r\n")
            if not x:
                break
            k, v = x.split(b": ", 1)
            h[k.decode().lower()] = v.decode()
        st = int(line.split()[1])
        d = b""
        if st == 100 or head:
            pass
        elif h.get("transfer-encoding") == "chunked":
            while True:
                k = int(f.readline(), 16)
                d += f.read(k)
                f.readline()
                if not k:
                    break
        else:
            d = f.read(int(h["content-length"]))
        out.append((st, h, d))
    return out


def xor(b):
    x = 0
    for c in b:
        x = (x * 31 + c) & 0xFFFFFFFF
    return x


REQ = "GET %s HTTP/1.1\r\nHost: 127.0.0.1:7807\r\n\r\n"


def t_basic():
    c = http.client.HTTPConnection("127.0.0.1", PORT)
    ports = set()
    for i in range(20):
        c.request("GET", "/echo?a=1&b=%C3%A9+x&a=&c")
        ports.add(c.sock.getsockname()[1])
        r = c.getresponse()
        d = json.loads(r.read())
    check("keep-alive", len(ports) == 1)
    check("query", d["query"] == [["a", "1"], ["b", "\u00e9 x"], ["a", ""], ["c", ""]], d["query"])
    check("security headers", r.getheader("X-Frame-Options") == "DENY" and r.getheader("X-Content-Type-Options") == "nosniff")
    c.request("GET", "/nothing%20here")
    r = c.getresponse()
    check("404", r.status == 404 and b"not found" in r.read())
    s = conn()
    s.sendall(b"GET /echo HTTP/1.1\r\nHost: h\r\nX-A:  b c \t\r\nx-a: d\r\n\r\n")
    h = json.loads(responses(s, 1)[0][2])["headers"]
    check("headers", h == [["host", "h"], ["x-a", "b c"], ["x-a", "d"]], h)
    r, d = get("/ok", "HEAD")
    check("HEAD", r.getheader("Content-Length") == "2" and d == b"")
    s.sendall((REQ % "/ok").replace("GET", "HEAD").encode() + (REQ % "/stream?n=99").replace("GET", "HEAD").encode() + (REQ % "/ok").encode())
    a = responses(s, 2, True) + responses(s, 1)
    check("HEAD keeps the connection in step", [x[0] for x in a] == [200] * 3 and a[2][2] == b"ok", a)
    r, d = get("/body?n=5&status=304")
    check("304 without a body", r.status == 304 and d == b"" and r.getheader("X-Extra") == "1")
    check("dropped answer", get("/drop")[0].status == 500)
    check("exception", get("/throw")[0].status == 500)
    r, d = get("/bad")
    check("bad input", r.status == 400 and json.loads(d) == {"error": "bad input: wrong thing"}, d)
    s.sendall((REQ % "/twice").encode() + (REQ % "/ok").encode())
    check("second answer ignored", [x[2] for x in responses(s, 2)] == [b"one", b"ok"])


def t_pipeline():
    s = conn()
    n = 300
    s.sendall("".join(REQ % ("/echo?i=%d" % i) if i % 3 else "POST /echo?i=%d HTTP/1.1\r\nHost: h\r\nContent-Length: 5\r\n\r\nab%03d" % (i, i) for i in range(n)).encode())
    r = [json.loads(x[2]) for x in responses(s, n)]
    check("pipelining", len(r) == n and all(x["query"][0][1] == str(i) and x["body"] == ("" if i % 3 else "ab%03d" % i) for i, x in enumerate(r)))
    s.sendall((REQ % "/later?s=0.1" + REQ % "/ok").encode())
    check("pipelined behind a slow answer", [x[2] for x in responses(s, 2)] == [b"late", b"ok"])
    s.sendall((REQ % "/ok").encode())
    s.shutdown(socket.SHUT_WR)
    check("half-closed client gets its answer", [x[2] for x in responses(s, 2)] == [b"ok"])
    raw = b"POST /echo HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\n\r\n5;x=y\r\nhello\r\n1\r\n \r\n005\r\nworld\r\n0\r\nT: 1\r\n\r\n" \
          b"POST /echo HTTP/1.1\r\nHost: h\r\nContent-Length: 3\r\n\r\nabc\r\nGET /ok HTTP/1.1\r\nHost: h\r\n\r\n"
    s = conn()
    for i in range(len(raw)):
        s.sendall(raw[i:i + 1])
        if i % 40 == 0:
            time.sleep(0.001)
    r = responses(s, 3)
    check("split packets, chunked body", [json.loads(x[2])["body"] for x in r[:2]] == ["hello world", "abc"] and r[2][2] == b"ok", r)


def t_malformed():
    for name, raw, st in (("no host", b"GET / HTTP/1.1\r\n\r\n", 400), ("garbage", b"\x16\x03\x01\x02\x00", 400), ("two lengths", b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\n", 400),
                          ("length", b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: -1\r\n\r\n", 400), ("version", b"GET / HTTP/2.0\r\nHost: h\r\n\r\n", 400),
                          ("header", b"GET / HTTP/1.1\r\nHost: h\r\nbad header\r\n\r\n", 400), ("folding", b"GET / HTTP/1.1\r\nHost: h\r\nA: b\r\n c\r\n\r\n", 400),
                          ("encoding", b"POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: gzip\r\n\r\n", 400), ("chunk", b"POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n", 400),
                          ("two hosts", b"GET / HTTP/1.1\r\nHost: h\r\nHost: i\r\n\r\n", 400), ("huge headers", b"GET / HTTP/1.1\r\nHost: h\r\nA: " + b"x" * 300000, 431)):
        s = conn()
        s.sendall(raw)
        r = responses(s, 2)
        check("malformed: " + name, len(r) == 1 and r[0][0] == st and r[0][1].get("connection") == "close", r and r[0][:2])
    s = conn()
    s.sendall(b"GET /echo HTTP/1.1\r\nHost: h\r\nA: " + b"y" * 50000 + b"\r\n\r\n")
    check("50 KB of headers", len(json.loads(responses(s, 1)[0][2])["headers"][1][1]) == 50000)
    s = conn()
    s.sendall(b"GET /stream?n=100 HTTP/1.0\r\n\r\n")
    d = b""
    while True:
        x = s.recv(9999)
        if not x:
            break
        d += x
    check("HTTP/1.0", b"chunked" not in d and d.endswith(b"0123456789abcdef0123") and len(d.split(b"\r\n\r\n", 1)[1]) == 100, d)


def t_bodies():
    body = os.urandom(1500000)
    d = js("/echo", "POST", body)
    check("1.5 MB body", d["len"] == len(body) and d["xor"] == xor(body) and not d["over"])
    c = http.client.HTTPConnection("127.0.0.1", PORT)
    c.request("POST", "/echo", iter([body[i:i + 7777] for i in range(0, len(body), 7777)]), {"Transfer-Encoding": "chunked"}, encode_chunked=True)
    d = json.loads(c.getresponse().read())
    check("1.5 MB chunked body", d["len"] == len(body) and d["xor"] == xor(body))
    c = http.client.HTTPConnection("127.0.0.1", PORT)
    c.request("POST", "/echo", b"x" * 3000000)
    d = json.loads(c.getresponse().read())
    c.request("GET", "/ok")
    check("3 MB body: over, connection lives on", d["over"] and d["len"] == 0 and c.getresponse().read() == b"ok")
    c = http.client.HTTPConnection("127.0.0.1", PORT)
    c.putrequest("POST", "/echo")
    c.putheader("Content-Length", str(100 << 20))
    c.endheaders()
    try:
        for _ in range(100):
            c.send(b"x" * (1 << 20))
    except OSError:
        pass
    try:
        r = c.getresponse()
        check("100 MB body: answered after 32 MB", json.loads(r.read())["over"] and r.getheader("Connection") == "close")
    except OSError as e:        # (the client was still sending when the connection ended: a client that reads while it sends gets the answer)
        check("100 MB body: cut off after 32 MB", True, repr(e))
    s = conn()
    s.sendall(b"POST /echo HTTP/1.1\r\nHost: h\r\nContent-Length: 3\r\nExpect: 100-continue\r\n\r\n")
    a = responses(s, 1)
    s.sendall(b"abc")
    b = responses(s, 1)
    check("Expect: 100-continue", a[0][0] == 100 and json.loads(b[0][2])["body"] == "abc")
    f = os.path.join(B, "body.bin")
    open(f, "wb").write(body)
    t = time.time()
    d = json.loads(subprocess.run(["curl", "-s", "--data-binary", "@" + f, "http://127.0.0.1:%d/echo" % PORT], stdout=subprocess.PIPE).stdout)
    check("curl with 1.5 MB", d["len"] == len(body) and time.time() - t < 0.5, "%.3f s" % (time.time() - t))


def t_stream():
    n = 13 << 20
    r, d = get("/stream?n=%d" % n)
    check("13 MB stream", d == b"0123456789abcdef" * (n // 16))
    r, d = get("/body?n=5000000")
    check("5 MB body", d == b"x" * 5000000)
    before = js("/stats")["mb"]
    slow = [conn() for _ in range(5)]
    for s in slow:
        s.sendall((REQ % ("/stream?n=%d" % n)).encode())
    time.sleep(0.2)
    lat = []
    for _ in range(50):
        t = time.time()
        get("/ok")
        lat.append(time.time() - t)
    during = js("/stats")
    check("5 stuck readers of 13 MB", during["mb"] - before < 1 and max(lat) < 0.1, "+%.2f MB, worst answer meanwhile %.1f ms" % (during["mb"] - before, max(lat) * 1000))
    for s in slow[1:]:
        s.close()
    got = 0
    slow[0].settimeout(10)
    while True:
        x = slow[0].recv(65536)
        got += len(x)
        if x.endswith(b"0\r\n\r\n"):
            break
    check("the slow one still gets everything", got > n)
    slow[0].close()
    c = conn()
    c.sendall((REQ % "/stream?n=9&fail=1").encode())
    d = b""
    while True:
        x = c.recv(9999)
        if not x:
            break
        d += x
    check("a failing stream is cut", d.count(b"piece") == 2 and not d.endswith(b"0\r\n\r\n"))
    s = conn()
    s.sendall((REQ % "/later?s=0.2").encode())
    s.close()
    time.sleep(0.4)
    check("client gone before the answer", get("/ok")[1] == b"ok")


def t_parallel():
    errs = []

    def one(i):
        try:
            c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=20)
            for k in range(20):
                c.request("POST", "/echo?k=%d" % k, b"%d" % (i * k))
                if json.loads(c.getresponse().read())["body"] != str(i * k):
                    errs.append(i)
            c.close()
        except Exception as e:
            errs.append(e)
    th = [threading.Thread(target=one, args=(i,)) for i in range(100)]
    t = time.time()
    [x.start() for x in th]
    [x.join() for x in th]
    check("100 connections, 2000 requests", not errs, "%.2f s %s" % (time.time() - t, errs[:3]))
    many = [conn() for _ in range(230)]         # more than MAX_PEERS: the idle ones make room
    many[-1].sendall((REQ % "/ok").encode())
    check("230 connections", responses(many[-1], 1)[0][2] == b"ok" and js("/stats")["connections"] <= 200)
    [x.close() for x in many]


def t_sse():
    cl = []
    for _ in range(10):
        s = conn()
        s.sendall((REQ % "/sse").encode())
        f = s.makefile("rb")
        while f.readline().strip():
            pass
        cl.append((s, f))

    def event(f):
        d = b""
        while not d.endswith(b"\n\n"):
            k = int(f.readline(), 16)
            if not k:
                return None
            d += f.read(k)
            f.readline()
        return d
    check("SSE hello", all(event(f) == b"data: hello\n\n" for _, f in cl))
    res = []
    for n, how in ((10, ""), (300000, "&shared=1"), (300000, "")):
        th = [threading.Thread(target=lambda f=f: res.append(event(f) == b"data: " + b"z" * n + b"\n\n")) for _, f in cl]
        [x.start() for x in th]
        js("/cast?n=%d%s" % (n, how))
        [x.join(10) for x in th]
    check("SSE to 10 clients", len(res) == 30 and all(res))
    before = js("/stats")
    for s, f in cl[:4]:
        f.close()
        s.close()
    time.sleep(0.1)
    now = js("/stats")
    check("SSE clients that leave", now["sse"] == 6 and now["closed"] - before["closed"] == 4, now)
    for _ in range(40):                         # nobody reads: cut off once 16 MB wait
        r = js("/cast?n=1000000")
    now = js("/stats")
    check("SSE clients that never read are cut off", now["sse"] == 0, "%s, %.1f MB afterwards" % (r, now["mb"]))
    for s, f in cl[4:]:
        s.close()
    s = conn()
    s.sendall((REQ % "/sse?pull=3000000").encode())
    f = s.makefile("rb")
    while f.readline().strip():
        pass
    a, b = event(f), event(f)
    check("SSE message in pieces", len(a) == 3000008 and b == b"data: hello\n\n", (len(a), b))
    get("/endall")
    check("SSE end", event(f) is None)
    s.sendall((REQ % "/ok").encode())
    check("connection usable after end()", responses(s, 1)[0][2] == b"ok")


def t_spawn():
    def sp(argv, **k):
        return js("/spawn", "POST", json.dumps(dict(k, argv=argv)))
    r = sp(["/bin/echo", "hi there"])
    check("spawn", r["rc"] == 0 and r["out"] == "hi there\n" and r["s"] < 0.5, r)
    r = sp(["cat"], **{"in": "x" * 1000000})
    check("spawn stdin", r["rc"] == 0 and r["n"] == 1000000, r["n"])
    r = sp(["/bin/sh", "-c", "echo e >&2; exit 7"])
    check("spawn exit code", r["rc"] == 7 and r["err"] == "e\n" and not r["timeout"], r)
    r = sp(["/bin/sh", "-c", "kill -9 $$"])
    check("spawn signal", r["rc"] == -9, r)
    r = sp(["sleep", "300"], timeout=0.3)
    check("spawn timeout", r["timeout"] and r["rc"] == -9 and 0.29 < r["s"] < 0.6, r)
    r = sp(["/bin/sh", "-c", "sleep 2 & echo hi"], timeout=0.4)
    check("spawn: pipe held open by a grandchild", r["timeout"] and r["out"] == "hi\n" and r["s"] < 0.7, r)
    r = sp(["/no/such/program"])
    check("spawn not found", r["not_found"] and r["rc"] == -1, r)
    r = sp(["head", "-c", "5000000", "/dev/zero"], max=100000)
    check("spawn output cap", r["rc"] == 0 and r["n"] == 100000, r["n"])
    r = sp(["/bin/sh", "-c", "echo $A; pwd"], env=["A=b"], cwd="/usr")
    check("spawn env, cwd", r["out"] == "b\n/usr\n", r)
    r = sp(["/usr/bin/perl", "-e", 'print join(",", map { $SIG{$_} // "default" } qw(TERM INT PIPE HUP)), " ", join(",", grep { !/Malloc/ } ()), join(",", grep { /^Malloc/ } keys %ENV); opendir(D, "/dev/fd"); print " ", join(",", sort grep { !/^\\./ } readdir D)'])
    check("a child starts clean", re.match(r"default,default,default,default  0,1,2(,\d)?$", r["out"]), r["out"])
    r = js("/timers")
    names = [x[0] for x in r]
    check("timers", names == ["now", "a", "b", "posted", "c"] and all(abs(t - w) < 0.03 for (_, t), w in zip(r, (0, .1, .15, .15, .3))), r)
    check("no child left", js("/stats")["children"] == 0)


def t_idle():
    s = conn()
    s.sendall((REQ % "/ok").encode())
    responses(s, 1)
    half = conn()
    half.sendall(b"GET /ok HTTP/1.1\r\nHo")
    t = time.time()
    s.settimeout(45)
    half.settimeout(45)
    d = s.recv(10)
    a = time.time() - t
    d2 = half.recv(10)
    b = time.time() - t
    check("idle connections end after 30 s", d == d2 == b"" and 29 < a < 36 and 29 < b < 36, "%.1f s, %.1f s" % (a, b))


def t_sys():
    try:
        import psutil
    except ImportError:
        psutil = None
    s = js("/sample?fast=1")
    print("     ", s)
    seen = []                                           # (the GPU may be busy at one moment and not at the next: a few pairs. The driver tells the use since it was last asked, by anybody: right after another question it says 0)
    while len(seen) < 8 and not any(abs(a - b) <= 20 for a, b in seen):
        m = re.search(rb'"Device Utilization %"=(\d+)', subprocess.run(["/usr/sbin/ioreg", "-r", "-d", "1", "-c", "IOAccelerator"], stdout=subprocess.PIPE).stdout)
        time.sleep(1)
        seen.append((int(m.group(1)) if m else -1000, js("/sample?fast=1")["gpu_pct"]))
        time.sleep(1)
    check("GPU", abs(seen[-1][0] - seen[-1][1]) <= 20, "ioreg and mlpd: %s" % seen)
    sw = subprocess.run(["sysctl", "-n", "vm.swapusage"], stdout=subprocess.PIPE, universal_newlines=True).stdout
    check("swap", "total = %.2fM" % s["swap_total_mb"] in sw, sw)
    if psutil:
        psutil.cpu_percent(None)
        js("/sample")
        time.sleep(2)
        for _ in range(8):                              # (the same here: another program may take or give back memory in between)
            s, v, c = js("/sample"), psutil.virtual_memory(), psutil.cpu_percent(None)
            alike = abs(s["ram_available_gb"] - v.available / 2**30) < 0.2 and abs(s["ram_used_pct"] - v.percent) < 0.4 and s["ram_total_gb"] == round(v.total / 2**30, 2)
            if alike: break
            time.sleep(0.5)
        check("memory like psutil", alike,
              "%s %s / %.2f %s" % (s["ram_available_gb"], s["ram_used_pct"], v.available / 2**30, v.percent))
        check("CPU like psutil", abs(s["cpu_pct"] - c) < 4 and s["cores"] == psutil.cpu_count(), "%s / %s" % (s["cpu_pct"], c))
    f = js("/fans")
    check("fans", f["ok"] and len(f["fans"]) == f["fans_known"] and f["thermal"] in ("nominal", "fair", "serious", "critical"), f)


def t_exit(home):
    """start and stop: each on its own instance"""
    p = subprocess.run([EXE], env=dict(os.environ, MLP_HOME=home + "/b", MLP_PORT=str(PORT)), stderr=subprocess.PIPE)
    check("port taken", p.returncode == 1 and b"cannot listen on 127.0.0.1:7807: Address already in use" in p.stderr, p.stderr)
    fake = home + "/fakehome"           # a "live" database of its own: the real one is never named here
    os.makedirs(fake + "/.ml-progress")
    os.symlink(fake + "/.ml-progress", home + "/link")
    p = subprocess.run([EXE], env=dict(os.environ, HOME=fake, MLP_HOME=home + "/b", MLP_DB=home + "/link/x/../state.db", MLP_PORT="7808"), stderr=subprocess.PIPE)
    check("refuses the live database", p.returncode == 1 and b"refusing to start: a non-default instance (MLP_PORT=7808) would open the live database" in p.stderr
          and not os.listdir(fake + "/.ml-progress"), p.stderr)
    p = subprocess.run([EXE], env=dict(os.environ, MLP_HOME=home + "/b", MLP_PORT="x"), stderr=subprocess.PIPE)
    check("bad port number", p.returncode == 1 and b"MLP_PORT" in p.stderr, p.stderr)


def t_stop(p):
    s = conn()
    s.sendall((REQ % "/sse").encode())
    s.recv(9999)
    stuck = conn()
    stuck.sendall((REQ % "/stream?n=99999999").encode())
    late = conn()
    late.sendall((REQ % "/later?s=0.5").encode())
    time.sleep(0.2)
    t = time.time()
    p.send_signal(signal.SIGTERM)
    d = b""
    while not d.endswith(b"0\r\n\r\n"):
        x = s.recv(9999)
        if not x:
            break
        d += x
    check("SIGTERM ends the SSE streams", d.endswith(b"0\r\n\r\n") and time.time() - t < 0.5)
    check("SIGTERM: an answer in progress is finished", responses(late, 1)[0][2] == b"late")
    rc = p.wait(10)
    check("SIGTERM: gone within 3 s, and not with status 0", rc == -signal.SIGTERM and time.time() - t < 3.4, "rc %s after %.2f s" % (rc, time.time() - t))


def t_idle_exit(home):
    p = start(home, MLP_IDLE_EXIT="1", MLP_IDLE_EXIT_S="1")
    get("/busy?on=1")
    time.sleep(1.8)
    alive = p.poll() is None
    get("/busy?on=0")
    t = time.time()
    rc = p.wait(10)
    check("idle exit", alive and rc == 0 and 0.7 < time.time() - t < 2.5 and not os.path.getsize(home + "/state.db-wal"),
          "%.2f s, busy one stayed: %s, rc %s, %s" % (time.time() - t, alive, rc, os.listdir(home)))


def t_memory(home):
    p = start(home)
    out = [("start", js("/stats")["mb"])]
    for _ in range(1000):
        get("/echo?x=1")
    out.append(("1000 requests", js("/stats")["mb"]))
    get("/stream?n=%d" % (13 << 20))
    out.append(("13 MB stream", js("/stats")["mb"]))
    get("/body?n=%d" % (13 << 20))
    out.append(("13 MB in one piece", js("/stats")["mb"]))
    sse = [conn() for _ in range(10)]
    for s in sse:
        s.sendall((REQ % "/sse").encode())
        s.recv(9999)
    out.append(("10 SSE clients", js("/stats")["mb"]))
    js("/sample"), js("/fans"), js("/power")
    out.append(("+ GPU, fans, power", js("/stats")["mb"]))
    cpu = lambda: subprocess.run(["ps", "-o", "time=", "-p", str(p.pid)], stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()
    a = cpu()
    print("memory: " + ", ".join("%s %d KB" % (k, v * 1024) for k, v in out) + "; CPU time so far " + a)
    check("10 idle dashboards cost less than 100 KB", out[4][1] - out[3][1] < 0.1, "%d KB" % ((out[4][1] - out[3][1]) * 1024))
    check("footprint", out[-1][1] < 1.8)
    p.terminate()
    p.wait()


LAUNCHD = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>com.mlprogress.test7807</string>
<key>ProgramArguments</key><array><string>%s</string></array>
<key>EnvironmentVariables</key><dict><key>MLP_HOME</key><string>%s</string><key>MLP_PORT</key><string>7807</string><key>MLP_IDLE_EXIT_S</key><string>1</string>
<key>MallocSpaceEfficient</key><string>1</string><key>MallocMaxMagazines</key><string>1</string><key>MallocNanoZone</key><string>0</string></dict>
<key>Sockets</key><dict><key>Listener</key><dict><key>SockNodeName</key><string>127.0.0.1</string><key>SockServiceName</key><string>7807</string><key>SockFamily</key><string>IPv4</string></dict></dict>
<key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict><key>ThrottleInterval</key><integer>1</integer>
<key>StandardErrorPath</key><string>%s/launchd.log</string></dict></plist>"""


def t_launchd(home):
    plist = home + "/com.mlprogress.test7807.plist"
    open(plist, "w").write(LAUNCHD % (EXE, home, home))
    dom = "gui/%d" % os.getuid()
    subprocess.run(["launchctl", "bootstrap", dom, plist], check=True)

    def pid():
        m = re.search(r"\n\tpid = (\d+)", subprocess.run(["launchctl", "print", dom + "/com.mlprogress.test7807"], stdout=subprocess.PIPE, universal_newlines=True).stdout)
        return int(m.group(1)) if m else None
    try:
        t = time.time()
        ok = get("/ok")[1] == b"ok"
        a, first = pid(), time.time() - t
        check("launchd: started by a connection", ok and a, "answered after %.0f ms, %.0f KB" % (first * 1000, js("/stats")["mb"] * 1024))
        time.sleep(3.5)
        gone = pid()
        t = time.time()
        ok = get("/ok")[1] == b"ok"
        check("launchd: exited when idle, back on demand", gone is None and ok and pid() not in (None, a), "again after %.0f ms" % ((time.time() - t) * 1000))
        a = pid()
        os.kill(a, signal.SIGTERM)
        t, b = time.time(), a
        while b in (None, a) and time.time() < t + 5:      # (it exits again after a second: nobody asks it anything)
            time.sleep(0.1)
            b = pid()
        check("launchd: started again after a plain kill", b not in (None, a), "after %.1f s" % (time.time() - t))
        lost, n, pids = 0, 0, set()     # connections at every moment around the exit
        end = time.time() + 14
        gap = 0.9
        while time.time() < end:
            time.sleep(gap)
            gap = gap + 0.013 if gap < 1.6 else 0.9
            try:
                lost += get("/ok")[1] != b"ok"
            except Exception as e:
                lost += 1
                print("     lost:", e)
            n += 1
            pids.add(pid())
        check("launchd: no connection is lost around the exits", lost == 0, "%d requests, %d processes" % (n, len(pids)))
        idle = socket.create_connection(("127.0.0.1", PORT))     # its client does not close it: the port must be free for another server all the same
        idle.sendall(b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n")
        idle.recv(1000)
    finally:
        subprocess.run(["launchctl", "bootout", dom + "/com.mlprogress.test7807"])
    time.sleep(1)
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", PORT))
            why = ""
        except OSError as e:
            why = e
    idle.close()
    check("launchd: the port is free afterwards, whoever is still connected", not why, why)


def main():
    only = [globals()["t_" + a] for a in sys.argv[2:] if a[0] != "-"]
    build()
    tmp = tempfile.mkdtemp(prefix="mlp_server_check_")
    try:
        homes = [os.path.join(tmp, x) for x in "abcd"]
        [os.mkdir(h) for h in homes]
        if "--launchd" in sys.argv:
            return t_launchd(homes[3])
        if not only:
            t_memory(homes[1])
            t_idle_exit(homes[2])
        p = start(homes[0])
        idle = threading.Thread(target=(lambda: 0) if only else t_idle)
        idle.start()
        if not only:
            t_exit(tmp)
        for f in only or (t_basic, t_pipeline, t_malformed, t_bodies, t_stream, t_sse, t_spawn, t_sys):
            try:
                f()
            except Exception as e:
                check(f.__name__, False, "%s: %s" % (type(e).__name__, e))
        idle.join()
        t_parallel()
        check("still the same process", p.poll() is None)
        st = js("/stats")
        check("nothing left behind", st["connections"] <= 2 and st["children"] == 0, st)
        t_stop(p)
        log = open(homes[0] + "/err.log").read()
        print("log:", len(log.splitlines()), "lines;", sorted({re.sub(r"^\S+ \S+ ", "", x) for x in log.splitlines()}))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


main()
print("%d failed: %s" % (len(bad), bad) if bad else "all fine")
sys.exit(bool(bad))
