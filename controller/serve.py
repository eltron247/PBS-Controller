"""Entry point for the bundled Linux API."""
import os
import secrets
import sys

import uvicorn

if sys.argv[1:] == ["--check"]:
    os.environ["PBS_CONTROLLER_TOKEN"] = secrets.token_hex(32)
    os.environ["PBS_CONTROLLER_DB"] = ":memory:"

from controller.api import app

if __name__ == "__main__" and sys.argv[1:] != ["--check"]:
    uvicorn.run(app, host="127.0.0.1", port=8765, workers=1,
                loop="asyncio", http="h11", ws="none", lifespan="on")
