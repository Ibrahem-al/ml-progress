"""Run: <venv python> -m coordinator, from the folder that holds coordinator/ (normally `mlp server start` does it)."""
import logging
import os

import uvicorn

from coordinator import ctl, oslayer
from coordinator.core import DATA, LOG_DIR, RUN_DIR, PORT, check_instance

check_instance()
os.makedirs(DATA, mode=0o700, exist_ok=True)         # (it holds commands and job tokens: nobody else on this computer reads it)
os.makedirs(LOG_DIR, exist_ok=True)
os.makedirs(RUN_DIR, exist_ok=True)
logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("mlp").setLevel(logging.INFO)

if __name__ == "__main__":
    import coordinator.app as app_mod

    class Server(uvicorn.Server):
        """SIGTERM / SIGINT: the app hears of it first (its SSE streams end and the fan limit lets go of
        everything, see app.request_shutdown), then uvicorn shuts down as usual."""

        def handle_exit(self, sig, frame):
            try:
                app_mod.request_shutdown()
            finally:
                uvicorn.Server.handle_exit(self, sig, frame)

    # timeout_graceful_shutdown=3: whatever is still open 3 s after the signal is cancelled, so the process
    # always exits (it used to wait for a connected dashboard for good, with its port already closed)
    ctl.write_pid_file()
    server = Server(uvicorn.Config(app_mod.app, host="127.0.0.1", port=PORT, log_level="warning", access_log=False,
                                   loop="asyncio", http="h11", ws="none", lifespan="on", timeout_keep_alive=30,
                                   timeout_graceful_shutdown=3))
    if oslayer.WINDOWS:         # there is no SIGTERM: `mlp server stop` and an installer ask through a named event
        oslayer.win32.on_terminate(lambda: server.handle_exit(oslayer.SIGTERM, None))
    server.run()
