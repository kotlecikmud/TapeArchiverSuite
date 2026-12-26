"""All user settings, kept in config.json next to the program."""
import json
import os
import sys
from pathlib import Path

_BASE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parents[1]
PATH = Path(os.environ.get("TAPE_ARCHIVER_CONFIG", _BASE / "config.json"))


def load():
    try:
        data = json.loads(PATH.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(data):
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), "utf-8")
    os.replace(tmp, PATH)
