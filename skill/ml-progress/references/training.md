# Training scripts: `mlp.py`

`~/.ml-progress/client/mlp.py` needs only Python's standard library. It works on macOS, Windows, Linux, Colab and Kaggle (copy the file into a notebook). It registers the job, saves by time, resumes exactly, sends metrics and obeys Pause, Resume and Stop.

```python
import sys, os; sys.path.insert(0, os.path.expanduser("~/.ml-progress/client"))
import mlp

ctl = mlp.init(label="Candidate model", explanation="Compare the new model with the validation baseline.",
               checkpoint_dir="./ckpt", total_steps=N, resume_cmd="python train.py")
state = {"model": m, "optimizer": opt, "scheduler": sch, "scaler": scaler, "step": 0, "epoch": 0, "batch": 0}
ctl.restore(state)                                   # the newest checkpoint, if there is one
sampler = mlp.ResumableSampler(len(ds), seed=0, state=state, batch_size=B)   # exact position in the data

while state["epoch"] < EPOCHS:
    for batch in loader:                             # a loader with sampler=sampler
        ...                                          # one training step
        ctl.log(loss=loss.item())
        ctl.step(state)                              # once per step: counts, saves when due, honours pause and stop
    ctl.epoch_end(state, metric=val, mode="max")     # saves, keeps the best
ctl.finish(state)
```

- **Get a place first.** `mlp run --cpu 4 --ram 12 --gpu --label "…" --why "…" -- python train.py` is the simplest way; `mlp.init` attaches to that job.
- **Everything that matters goes into `state`:** weights, optimizer, scheduler, scaler, step, epoch, batch. Random states are saved for you. A resumed run must continue at the same step, not at the start of the epoch.
- **Long phases without steps** (validation, building a data set): call `ctl.checkpoint_if_due(state)` every few minutes inside them. A single step should stay well under 3 minutes.
- **Each run has its own checkpoint folder.** A second live run in the same folder is refused.
- **A relaunched job that finds no checkpoint** although it had made progress does not start over: it waits until the user presses Resume.
- **Test it** before a long run: start, kill, start again, and check that it continues at the right step. `python ~/.ml-progress/client/mlp_selftest.py` shows the pattern.

## Colab and Kaggle

Cloud jobs need the optional public site (`public-site/README.md` in the repository): it passes on pause and progress while the notebook cannot reach this computer. Without it, run cloud notebooks with plain checkpoints.

- Register the job from this computer: `POST /jobs {"session_id", "backend": "colab"|"kaggle", "label", "explanation", "resume_cmd"}`. The answer has a secret `job_token`; it goes into the notebook and nowhere else.
- In the notebook: `mlp.init(label=…, backend="colab", relay_url="https://<your site>", job_token=…, checkpoint_dir=…)`.
- Checkpoints must be outside the runtime's own disk: Google Drive on Colab, `/kaggle/working` on Kaggle.
- Cloud jobs go on while this computer sleeps. Set `"needs_mac": true` only when the job really depends on it.
- A paused Colab job gives its runtime back after `keep_warm_minutes` (default 20); Resume then asks its session to open the notebook again (`relaunch`).
- Kaggle needs its command line tool in the coordinator's own Python: `~/.ml-progress/venv/bin/python -m pip install kaggle` (Windows: `venv\Scripts\python.exe`), and the user's Kaggle token in `~/.kaggle`.
- Kaggle: `resume_cmd` is the folder with `kernel-metadata.json`, or `user/notebook`.
