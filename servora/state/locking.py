"""Process-scoped advisory locks. OS releases ownership on crash; CAS remains the commit guard."""

import asyncio
import fcntl
from contextlib import asynccontextmanager
from pathlib import Path
from servora.contracts import digest


@asynccontextmanager
async def run_lock(root, run_id):
    directory = Path(root) / "run-locks"
    directory.mkdir(exist_ok=True)
    with (directory / digest(run_id)).open("a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.01)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
