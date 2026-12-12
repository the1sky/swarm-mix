"""Read the shared Models panel for the Antigravity sidecar. No execution endpoints."""
import json
import os
import sys
from pathlib import Path

from models_data import get_snapshot
from journal import read_snapshot
from simulation import simulate
from trends import report


def read(endpoint, query):
    if not isinstance(query, dict):
        raise ValueError("Invalid Models query")
    if endpoint == "decision":
        key = query.get("key")
        if not isinstance(key, str) or not 1 <= len(key) <= 96:
            raise ValueError("Invalid dispatch ID")
        return read_snapshot(key)
    host = query.get("host", "agy")
    if host not in ("codex", "claude", "agy"):
        raise ValueError("Invalid Models host")
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    if endpoint == "models":
        return get_snapshot(home / "sessions", host=host)
    if endpoint == "trends":
        return report(host, query["task"], query["days"])
    if endpoint == "simulate":
        return simulate(home, {**query, "host": host})
    raise ValueError("Invalid Models query")


if __name__ == "__main__":
    print(json.dumps(read(sys.argv[1], json.loads(sys.stdin.buffer.read(4096))), allow_nan=False))
