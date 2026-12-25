"""Differential test: every scenario on a fresh Python reference and a fresh native mlpd.

    python run.py [names or parts of names...]   [--ref-ref] [--bin <mlpd>] [--jobs 4] [--diffs n] [--ignore <regex>]...
                  [--verbose] [--list] [--strict-order]

--ref-ref: Python against Python (proves that the harness itself is deterministic). --diffs n: go on after a difference
until n different ones are found per scenario. Exit status 1 when anything differs that is not marked as known in scenarios.py.
"""
import argparse
import multiprocessing
import os
import signal
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402
import scenarios  # noqa: E402


def one(name, ports, o):
    """-> (name, findings, soft, note, seconds, steps)"""
    fn, env = scenarios.ALL[name]
    t0, note = time.time(), None
    both = harness.Both(ports, binary=o.bin, ref_ref=o.ref_ref, max_diffs=o.diffs, ignore=o.ignore, strict_order=o.strict_order,
                        env=env, verbose=o.verbose)
    try:
        both.start()
        fn(both)
        both.check()
        both.stop()
    except harness.Stop as e:
        note = str(e) if str(e) != "differs" else None
    except Exception:
        note = traceback.format_exc()
    finally:
        try:
            both.close()
        except Exception:
            note = (note or "") + traceback.format_exc()
    return name, both.found, {k: (d.ref, d.got, d.what) for k, d in both.soft.items()}, note, time.time() - t0, both.steps


def worker(k, base, tasks, results, o):
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(1))
    ports = (base + 2 * k, base + 2 * k + 1)
    while True:
        name = tasks.get()
        if name is None or os.getppid() == 1:
            return
        results.put(one(name, ports, o))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("names", nargs="*")
    ap.add_argument("--ref-ref", action="store_true")
    ap.add_argument("--bin", default=os.environ.get("MLPD") or os.path.join(harness.NATIVE, "build", "mlpd"))
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--diffs", type=int, default=1)
    ap.add_argument("--ignore", action="append", default=[])
    ap.add_argument("--base-port", type=int, default=7809)
    ap.add_argument("--strict-order", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--list", action="store_true")
    o = ap.parse_args()
    names = [n for n in scenarios.ALL if not o.names or any(x in n for x in o.names)]
    if o.list:
        print("\n".join(names))
        return 0
    if not o.ref_ref and not os.path.exists(o.bin):
        sys.exit("no native build at %s (--bin or MLPD=…)" % o.bin)
    tasks, results = multiprocessing.Queue(), multiprocessing.Queue()
    n = min(max(1, o.jobs), 4, len(names) or 1)
    for name in names:
        tasks.put(name)
    for _ in range(n):
        tasks.put(None)
    ws = [multiprocessing.Process(target=worker, args=(k, o.base_port, tasks, results, o)) for k in range(n)]
    t0 = time.time()
    for w in ws:
        w.start()
    bad, known, soft, steps = [], [], {}, 0
    try:
        for _ in names:
            name, found, sf, note, secs, st = results.get(timeout=300)
            steps += st
            for k, d in sf.items():
                soft.setdefault(k, (name, d))
            ok = not found and not note
            if not ok and found and not note and name in scenarios.KNOWN and not o.verbose and not o.ref_ref:
                known.append(name)
                print("known   %-34s %5.1f s  %3d requests: %s" % (name, secs, st, scenarios.KNOWN[name]), flush=True)
                continue
            print("%s  %-34s %5.1f s  %3d requests" % ("same  " if ok else "DIFFERS" if found else "ERROR ", name, secs, st), flush=True)
            if not ok:
                bad.append(name)
                for f in found:
                    print(harness.pretty(f))
                if note:
                    print("    " + note.replace("\n", "\n    "))
                sys.stdout.flush()
    finally:
        for w in ws:
            w.join(0.5 if sys.exc_info()[0] else 10)
            if w.is_alive():
                w.terminate()
    if soft:
        print("\nsame values, other order of keys (does not count):")
        for k, (name, d) in list(soft.items())[:20]:
            print("  %s (%s)\n     ref %s\n     got %s" % (k, name, str(d[0])[:300], str(d[1])[:300]))
    print("\n%d of %d scenarios the same, %d differ, %d with only known differences (--verbose shows them), %d requests, %.0f s%s" % (
        len(names) - len(bad) - len(known), len(names), len(bad), len(known), steps, time.time() - t0, " (Python against Python)" if o.ref_ref else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
