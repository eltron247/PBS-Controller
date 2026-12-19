"""Entry point for the bundled Linux API."""
import os
import secrets
import sys
import time
from http.client import HTTPConnection, HTTPException


def healthy() -> bool:
    client = HTTPConnection("127.0.0.1", 8765, timeout=1)
    try:
        client.request("GET", "/healthz")
        return client.getresponse().status == 200
    except (OSError, HTTPException):
        return False
    finally:
        client.close()


if sys.argv[1:] in (["--probe"], ["--wait-ready"]):
    deadline = time.monotonic() + (15 if sys.argv[1] == "--wait-ready" else 0)
    while not healthy():
        if time.monotonic() >= deadline:
            sys.exit(45)
        time.sleep(0.25)
    sys.exit(0)

import uvicorn

if sys.argv[1:] == ["--check"]:
    os.environ["PBS_CONTROLLER_TOKEN"] = secrets.token_hex(32)
    os.environ["PBS_CONTROLLER_DB"] = ":memory:"

from controller.api import app

if __name__ == "__main__" and sys.argv[1:] != ["--check"]:
    uvicorn.run(app, host="127.0.0.1", port=8765, workers=1,
                loop="asyncio", http="h11", ws="none", lifespan="on")
