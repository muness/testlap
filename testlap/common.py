"""Shared by the user part and the boot part."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

LAP_ID = re.compile(r"(pr[0-9]{1,7}|rev)(?:-dist)?-[0-9a-f]{8}")


class Refuse(Exception):
    """Testlap will not go on. The message is shown to the user as it is."""


def require(condition, reason):
    if not condition:
        raise Refuse(reason)


def state_dir():
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share"
    return Path(base) / "testlap"


def lap_dir(lap_id):
    require(LAP_ID.fullmatch(lap_id), f"not a lap name: {lap_id}")
    return state_dir() / "laps" / lap_id


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def run(*argv, **kwargs):
    """Run a command and return its output; a failure is a Refuse with the command's own last words."""
    done = subprocess.run([str(a) for a in argv], capture_output=True, text=True, **kwargs)
    if done.returncode:
        words = (done.stderr or done.stdout).strip().splitlines()
        raise Refuse(f"{argv[0]} failed: {words[-1] if words else 'exit ' + str(done.returncode)}")
    return done.stdout


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path, data):
    """Replace path in one step, so a reader never sees half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
