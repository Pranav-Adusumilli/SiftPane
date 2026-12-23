"""Run the two-browser onboarding test against a disposable local SiftPane instance."""

import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import uvicorn


def main():
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root))
    with tempfile.TemporaryDirectory() as folder:
        # Load the app once, away from any developer .env, database and provider keys.
        cwd = Path.cwd()
        try:
            os.chdir(folder)
            shutil.copytree(root / "evals" / "reference", "evals/reference")
            shutil.copyfile(root / "evals" / "golden_dataset.json", "evals/golden_dataset.json")
            with patch.dict(os.environ, {
                "DATABASE_PATH": str(Path(folder) / "sandbox.db"),
                "KNOWLEDGE_BASE_DIR": str(Path(folder) / "kb"),
                "ADMIN_API_KEY": secrets.token_hex(32),
                "ENCRYPTION_KEY": secrets.token_hex(32),
                "PUBLIC_SANDBOX_READONLY": "true",
                "PUBLIC_WORKSPACE_SIGNUP": "true",
                "SANDBOX_AUTOSEED": "true",
                "LLM_PROVIDER": "fallback",
                "ACTIONS_DRY_RUN": "true",
            }, clear=True):
                from app.main import app

            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                url = f"http://127.0.0.1:{sock.getsockname()[1]}/app"
                server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
                thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
                thread.start()
                try:
                    deadline = time.monotonic() + 15
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            raise RuntimeError("Local test server did not start")
                        time.sleep(0.05)
                    subprocess.run(
                        ["node", "tests/browser/workspace.cjs", url], cwd=root, check=True, timeout=90
                    )
                finally:
                    server.should_exit = True
                    thread.join(timeout=10)
        finally:
            os.chdir(cwd)


if __name__ == "__main__":
    main()
