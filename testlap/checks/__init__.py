"""The checks a lap can run, and the code that picks them and runs them one at a time.

Each check is a module in this package; docs/design.md says what it defines. A module may also define
`baseline(ctx) -> dict`, read-only and without root, for facts worth having from the normal kernel.
"""
from dataclasses import asdict, dataclass, field
from fnmatch import fnmatchcase
import importlib
import json
import os
from pathlib import Path
import pkgutil
import select as polling
import signal
import subprocess
import time

GRACE = 10    # seconds a check that ran out of time gets to put things back


@dataclass
class Result:
    status: str    # pass, fail, skip or inconclusive
    summary: str
    facts: dict = field(default_factory=dict)


class Ctx:
    def __init__(self, machine, lap, out, root, baseline, log):
        self.machine, self.lap, self.baseline, self.log = machine, lap, baseline, log
        self.out = Path(out) if out else None
        self.root = Path(root)

    def path(self, name):
        return self.root / name

    def sh(self, argv, timeout=20):
        """Run a command. A missing one exits 127 and a stuck one 124, as in a shell."""
        argv = [str(a) for a in argv]
        try:
            return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                                  timeout=timeout, env={**os.environ, "LC_ALL": "C"})
        except FileNotFoundError:
            return subprocess.CompletedProcess(argv, 127, "", f"{argv[0]} is not installed")
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(argv, 124, "", f"{argv[0]} did not finish in {timeout} s")


def modules():
    names = [m.name for m in pkgutil.iter_modules(__path__) if not m.name.startswith("_")]
    return {m.NAME: m for m in (importlib.import_module(f"{__name__}.{n}") for n in names)}


def select(files):
    """An empty tuple means general; None requires explicit consent, regardless of PR paths."""
    found = [m for m in modules().values() if m.PATHS is not None
             and (not m.PATHS or any(fnmatchcase(f, p) for f in files for p in m.PATHS))]
    return [m.NAME for m in sorted(found, key=lambda m: (bool(m.PATHS), m.NAME))]


def available(name, ctx):
    """A plain reason the check cannot run here, or None."""
    return modules()[name].available(ctx)


def baseline(names, machine, root):
    """Facts from the normal kernel, per check. A check that has none is left out."""
    found, facts = modules(), {}
    for name in names:
        module = found.get(name)
        if not hasattr(module, "baseline"):
            continue
        ctx = Ctx(machine, None, None, root, None, print)
        answer, _ = _in_child(lambda log: module.baseline(ctx), module.SECONDS, print)
        if answer and "value" in answer:
            facts[name] = answer["value"]
    return facts


def run_all(names, machine, lap, out, root, baseline, deadline, log):
    """Run the checks and return the "checks" entries of result.json. `deadline` is a time.monotonic() value.

    General checks run last, with their time set aside, so that they also see what the others left behind.
    """
    found, done = modules(), {}
    general = [n for n in names if n in found and found[n].PATHS == ()]
    order = [n for n in names if n not in general] + general
    for i, name in enumerate(order):
        module, start = found.get(name), time.monotonic()
        if module is None:
            result = Result("inconclusive", "This copy of Testlap does not have this check.", {"check_error": True})
        else:
            later = sum(found[n].SECONDS + GRACE for n in order[i + 1:] if n in general)
            left = deadline - start - later
            if left < module.SECONDS + GRACE:
                result = Result("skip", f"Not enough time: it needs {module.SECONDS + GRACE} s and {max(0, int(left))} s "
                                        "were left. Prepare the lap again with a larger --limit.")
            else:
                log(f"{name}: starting")
                result = _run_one(module, Ctx(machine, lap, out, root, (baseline or {}).get(name), log))
        log(f"{name}: {result.status}: {result.summary}")
        done[name] = {"name": name, "title": module.TITLE if module else name, **asdict(result),
                      "seconds": round(time.monotonic() - start, 1)}
    return [done[n] for n in names]


def _run_one(module, ctx):
    def job(log):
        ctx.log = log
        reason = available(module.NAME, ctx)
        return asdict(Result("skip", reason) if reason else module.run(ctx))

    answer, overran = _in_child(job, module.SECONDS, ctx.log)
    # A broken check cannot hand off to a desktop. A check that ran to
    # completion can, even if its hardware observations were inconclusive.
    if overran:
        return Result("inconclusive", f"The check was stopped because it did not finish in {module.SECONDS} s.",
                      {"check_error": True})
    if answer is None:
        return Result("inconclusive", "The check stopped without giving a result.", {"check_error": True})
    if "error" in answer:
        # The details can hold paths or names, and summaries are published: they stay in the facts.
        return Result("inconclusive", f"The check itself broke ({answer['error']}), so it says nothing about the kernel.",
                      {"check_error": True, "error": answer["detail"]})
    return Result(**answer["value"])


class _Stopped(BaseException):
    """Out of time. Not an Exception, so a check's own error handling cannot swallow it."""


def _in_child(job, seconds, log):
    """Run job(log) in its own process group. Returns ({"value": …} or {"error": …} or None, whether it overran)."""
    reader, writer = os.pipe()
    pid = os.fork()
    if pid == 0:
        _child(job, writer)
    os.close(writer)
    answer, overran, rest, end = None, False, b"", time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        if left <= 0:
            if overran:
                break
            overran, end = True, time.monotonic() + GRACE
            _signal_group(pid, signal.SIGTERM)
        elif polling.select([reader], [], [], left)[0]:
            chunk = os.read(reader, 65536)
            if not chunk:
                break
            *lines, rest = (rest + chunk).split(b"\n")
            for message in map(json.loads, lines):
                if "log" in message:
                    log(message["log"])
                else:
                    answer = message
    os.close(reader)
    _signal_group(pid, signal.SIGKILL)    # also ends anything the check left running
    for _ in range(20):    # a process stuck inside the kernel cannot be waited for
        if os.waitpid(pid, os.WNOHANG)[0]:
            break
        time.sleep(0.1)
    return answer, overran


def _child(job, writer):
    def send(message):
        data = json.dumps(message, default=str).encode() + b"\n"
        while data:
            data = data[os.write(writer, data):]

    def stop(*_):
        raise _Stopped

    try:
        os.setsid()
        signal.signal(signal.SIGTERM, stop)
        send({"value": job(lambda text: send({"log": str(text)}))})
    except _Stopped:
        pass
    except BaseException as e:
        send({"error": type(e).__name__, "detail": str(e)})
    finally:
        os._exit(0)    # never return into the caller's code


def _signal_group(pid, number):
    for kill in (os.killpg, os.kill):    # the group does not exist yet if the child has only just started
        try:
            return kill(pid, number)
        except ProcessLookupError:
            pass
