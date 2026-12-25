"""Kill-and-resume self-test for mlp.py (no torch needed).

    python mlp_selftest.py                 # full test: reference run vs. run killed with SIGKILL + resumed
    python mlp_selftest.py train --dir D --steps N [--sleep S] [--session-id SID] [--label L]
                                           # the dummy training job itself (also used by the e2e test)

The dummy job is SGD linear regression on a fixed synthetic dataset, with shuffled batches
(ResumableSampler) and random noise each step (exercises RNG state restore). A correct resume
must reproduce the uninterrupted run's final weights bit for bit.
"""
import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import mlp  # noqa: E402

N, D, BS, LR = 512, 8, 16, 0.05


def dataset():
    r = random.Random(1234)
    true_w = [r.uniform(-2, 2) for _ in range(D)]
    X = [[r.gauss(0, 1) for _ in range(D)] for _ in range(N)]
    y = [sum(a * b for a, b in zip(x, true_w)) + r.gauss(0, 0.1) for x in X]
    return X, y


class Model(object):
    def __init__(self):
        self.w = [0.0] * D

    def state_dict(self):
        return {"w": list(self.w)}

    def load_state_dict(self, sd):
        self.w = list(sd["w"])


def train(args):
    random.seed(7)
    X, y = dataset()
    model = Model()
    state = {"model": model, "step": 0, "epoch": 0, "batch": 0, "loss_ema": None}
    ctl = mlp.init(label=args.label, checkpoint_dir=args.dir, session_id=args.session_id, tab_id=args.tab_id,
                   total_steps=args.steps, resume_cmd=args.resume_cmd, run=args.label)
    ctl.restore(state)
    steps_per_epoch = N // BS
    while state["step"] < args.steps:
        sampler = mlp.ResumableSampler(N, seed=3, state=state, batch_size=BS)
        order = list(iter(sampler))
        for b in range(len(order) // BS):
            idx = order[b * BS:(b + 1) * BS]
            grad = [0.0] * D
            loss = 0.0
            for i in idx:
                err = sum(a * w for a, w in zip(X[i], model.w)) - y[i]
                loss += err * err
                for k in range(D):
                    grad[k] += 2 * err * X[i][k] / BS
            noise = [random.gauss(0, 0.01) for _ in range(D)]      # uses the RNG -> must be restored exactly
            model.w = [w - LR * g + n for w, g, n in zip(model.w, grad, noise)]
            loss /= BS
            state["loss_ema"] = loss if state["loss_ema"] is None else 0.9 * state["loss_ema"] + 0.1 * loss
            ctl.log(loss=loss)
            ctl.step(state)
            if args.sleep:
                time.sleep(args.sleep)
            if state["step"] >= args.steps:
                break
        if state["step"] >= args.steps:
            break
        if state["batch"] >= steps_per_epoch:
            ctl.epoch_end(state, metric=state["loss_ema"], mode="min")
    ctl.finish(state)
    with open(os.path.join(args.dir, "final.json"), "w") as f:
        json.dump({"w": model.w, "step": state["step"]}, f)


def run_test():
    tmp = tempfile.mkdtemp(prefix="mlp-selftest-")
    me = os.path.abspath(__file__)
    steps = 400
    env = dict(os.environ, MLP_CKPT_SECONDS="0.3", MLP_POLL_SECONDS="1")
    if not env.get("MLP_URL"):          # (only an instance that is named gets these test jobs, never the one in use)
        env["MLP_OFFLINE"] = "1"
    ref_env = dict(env, MLP_OFFLINE="1")
    print("[selftest] 1/3 uninterrupted reference run")
    subprocess.check_call([sys.executable, me, "train", "--dir", os.path.join(tmp, "ref"), "--steps", str(steps),
                           "--label", "selftest-ref"], env=ref_env)
    ref = json.load(open(os.path.join(tmp, "ref", "final.json")))

    print("[selftest] 2/3 run, then SIGKILL after a checkpoint")
    d = os.path.join(tmp, "killed")
    cmd = [sys.executable, me, "train", "--dir", d, "--steps", str(steps), "--sleep", "0.01",
           "--label", "selftest-kill"]
    if os.environ.get("MLP_SELFTEST_SESSION"):
        cmd += ["--session-id", os.environ["MLP_SELFTEST_SESSION"]]
    p = subprocess.Popen(cmd, env=env)
    ck_step = None
    t0 = time.time()
    while time.time() - t0 < 60:
        cks = sorted(int(f[5:-3]) for f in os.listdir(d) if f.startswith("ckpt-") and f.endswith(".pt")) \
            if os.path.isdir(d) else []
        if cks and cks[-1] >= steps // 3:
            time.sleep(0.15)           # let it run past the checkpoint so work is lost and redone
            p.kill()
            p.wait()
            cks = sorted(int(f[5:-3]) for f in os.listdir(d) if f.startswith("ckpt-") and f.endswith(".pt"))
            ck_step = cks[-1]
            break
        time.sleep(0.02)
    if ck_step is None:
        p.kill()
        print("[selftest] FAIL: no checkpoint appeared")
        return 1
    print("[selftest]    killed with SIGKILL; newest checkpoint is at step %d" % ck_step)

    print("[selftest] 3/3 relaunch the same command (resumes from the checkpoint)")
    out = subprocess.run(cmd, env=env, stderr=subprocess.PIPE, text=True)
    sys.stderr.write(out.stderr)
    resumed = None
    for line in out.stderr.splitlines():
        if "resumed from" in line and "(step " in line:
            resumed = int(line.rsplit("(step ", 1)[1].rstrip(")"))
            break
    got = json.load(open(os.path.join(d, "final.json")))
    ok = resumed == ck_step and got["step"] == ref["step"] and got["w"] == ref["w"]
    print("[selftest] resumed at step %s (expected %s); final step %s vs %s; weights identical: %s"
          % (resumed, ck_step, got["step"], ref["step"], got["w"] == ref["w"]))
    print("[selftest] %s" % ("PASS" if ok else "FAIL"))
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "train":
        ap = argparse.ArgumentParser()
        ap.add_argument("cmd")
        ap.add_argument("--dir", required=True)
        ap.add_argument("--steps", type=int, default=400)
        ap.add_argument("--sleep", type=float, default=0.0)
        ap.add_argument("--label", default="selftest")
        ap.add_argument("--session-id", default=None)
        ap.add_argument("--tab-id", default=None)
        ap.add_argument("--resume-cmd", default=None)
        train(ap.parse_args())
    else:
        sys.exit(run_test())
