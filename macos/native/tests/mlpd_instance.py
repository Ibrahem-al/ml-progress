"""An isolated mlpd on a port and with a home folder of its own, for edge_check.py and fault_check.py."""
import http.client, json, os, shutil, socket, subprocess, tempfile, time


class Mlpd:
    def __init__(self, binary, port=7885, home=None, base=None, keep=False, **env):
        self.binary, self.port, self.keep = binary, port, keep
        self.home = home or tempfile.mkdtemp(prefix="mlpd-home-")
        self.db = os.path.join(self.home, "state.db")
        self.log = os.path.join(self.home, "err.log")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("MLP_")}
        self.env.update(MLP_HOME=self.home, MLP_PORT=str(port), MLP_TEST="1", MLP_NO_SLEEPWATCH="1", MLP_BASE=base or os.path.join(self.home, "base"))
        self.env.update(env)
        self.p = None

    def start(self, wait=True):
        self.p = subprocess.Popen([self.binary], env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=open(self.log, "ab"), start_new_session=True)
        if wait:
            for _ in range(500):
                try:
                    socket.create_connection(("127.0.0.1", self.port), 1).close()
                    return self
                except OSError:
                    if self.p.poll() is not None:
                        raise SystemExit("mlpd ended with %s\n%s" % (self.p.returncode, self.tail()))
                    time.sleep(0.02)
            raise SystemExit("mlpd does not listen")
        return self

    def tail(self, n=3000):
        with open(self.log, "rb") as f:
            return f.read()[-n:].decode("utf-8", "replace")

    def alive(self):
        return self.p.poll() is None

    def stop(self):
        if self.p and self.p.poll() is None:
            self.p.terminate()
            try:
                self.p.wait(8)
            except subprocess.TimeoutExpired:
                self.p.kill(); self.p.wait()
        rc = self.p.returncode if self.p else None
        if not self.keep:
            shutil.rmtree(self.home, ignore_errors=True)
        return rc

    def __enter__(self): return self.start()
    def __exit__(self, *a): self.stop()

    def req(self, method, path, body=None, headers=None, timeout=60):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        if body is not None and not isinstance(body, (bytes, str)):
            body = json.dumps(body)
        try:
            c.request(method, path, body.encode() if isinstance(body, str) else body, headers or {})
            r = c.getresponse(); d = r.read()
        finally:
            c.close()
        try:
            return r.status, json.loads(d)
        except ValueError:
            return r.status, d.decode("utf-8", "replace")
