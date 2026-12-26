"""Index of what is on which tape (JSON in the user's home folder)."""
import json
import os
from datetime import datetime
from pathlib import Path

class Catalog:
    def __init__(self, path=None):
        self.path = Path(path or Path.home() / ".tape_archiver" / "catalog.json")
        try:
            self.entries = json.loads(self.path.read_text("utf-8"))
        except FileNotFoundError:
            self.entries = []
        except ValueError:      # keep the damaged index instead of overwriting it
            os.replace(self.path, self.path.with_suffix(".damaged.json"))
            self.entries = []

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.entries, indent=1, ensure_ascii=False), "utf-8")
        os.replace(tmp, self.path)

    def add(self, entries):
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        self.entries += [dict(e, written=stamp) for e in entries]
        self.save()

    def verified(self, sha, name):
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        for e in self.entries:
            if e.get("sha256") == sha and e.get("name") == name:
                e["verified"] = stamp
        self.save()
