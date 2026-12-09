"""Throwaway CI experiment: sample the runner's CPU use by process kind. Not meant for main.

Every few seconds, write one JSON line with the machine-wide busy, iowait and steal
time (in cores), available memory, and the CPU seconds each kind of process used
since the previous sample. The first line describes the machine.

Usage: exp_cpu_sampler.py <output.jsonl> [interval_seconds]
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from collections import defaultdict
from pathlib import Path

CLOCK_TICKS = os.sysconf("SC_CLK_TCK")


def classify(command: list[str], comm: str) -> str:
    joined = " ".join(command)[:4000]
    executable = os.path.basename(command[0]) if command else comm
    if "chrome" in executable or "chromium" in executable or "headless_shell" in executable:
        for part in command:
            if part.startswith("--type="):
                return "chromium-" + part.removeprefix("--type=")
        return "chromium-browser"
    if "ffmpeg" in executable:
        return "ffmpeg"
    if executable.startswith("node") or comm == "node":
        if "playwright" in joined:
            return "playwright-driver"
        for harness in ("claude", "codex", "agy", "antigravity", "cursor", "kiro"):
            if harness in joined:
                return f"harness-{harness}"
        return "node-other"
    if executable.startswith("python") or comm.startswith("python"):
        return classify_python(command)
    for name in ("claude", "codex", "agy", "git", "rg", "bwrap", "tmux", "codex-parity-sidecar"):
        if executable == name or executable.startswith(name):
            return name if name in ("git", "rg", "bwrap", "tmux") else f"harness-{name}"
    if executable in ("bash", "sh", "dash", "zsh"):
        return "shell"
    return "other:" + comm[:20]


def classify_python(command: list[str]) -> str:
    """Classify by entry module or script, not by substring.

    CI temp paths contain "pytest" and "runner", so a substring match would mislabel processes.
    """
    arguments = command[1:]
    entry, position = "", -1
    for index, argument in enumerate(arguments):
        if argument == "-m" and index + 1 < len(arguments):
            entry, position = arguments[index + 1], index + 1
            break
        if argument == "-c" and index + 1 < len(arguments):
            code = arguments[index + 1]
            if "exec(eval(sys.stdin" in code:
                return "pytest"
            return "python-bootstrap-omnigent" if "omnigent" in code else "python-c"
        if not argument.startswith("-"):
            entry, position = os.path.basename(argument), index
            break
    if not entry:
        return "python-other"
    if entry.startswith("omnigent.runner"):
        return "omnigent-runner"
    if entry.startswith("omnigent.host"):
        return "omnigent-host"
    if entry in ("omnigent", "omnigent.cli"):
        subcommand = arguments[position + 1] if position + 1 < len(arguments) else ""
        if subcommand in ("server", "host", "runner"):
            return f"omnigent-{subcommand}"
        return "omnigent-cli"
    if entry in ("pytest", "py.test") or entry.startswith("pytest"):
        return "pytest"
    return "python:" + entry[:30]


def read_cpu_line() -> list[int]:
    with open("/proc/stat") as stream:
        return [int(value) for value in stream.readline().split()[1:]]


def mem_available_kb() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1])
    return 0


def machine_header() -> dict[str, object]:
    model = ""
    for line in Path("/proc/cpuinfo").read_text().splitlines():
        if line.startswith("model name"):
            model = line.split(":", 1)[1].strip()
            break
    total_kb = 0
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemTotal:"):
            total_kb = int(line.split()[1])
    return {
        "type": "header",
        "cpu_model": model,
        "nproc": os.cpu_count(),
        "mem_total_kb": total_kb,
    }


def scan(kinds_by_process: dict[tuple[int, str], str]) -> dict[tuple[int, str], int]:
    """Return each live process's CPU ticks, keyed by (pid, start time), and classify new ones."""
    current: dict[tuple[int, str], int] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            stat = Path(f"/proc/{entry}/stat").read_text()
        except OSError:
            continue
        close = stat.rfind(")")
        comm = stat[stat.find("(") + 1 : close]
        fields = stat[close + 2 :].split()
        key = (int(entry), fields[19])
        current[key] = int(fields[11]) + int(fields[12])
        if key not in kinds_by_process:
            try:
                raw = Path(f"/proc/{entry}/cmdline").read_bytes()
                command = [part.decode(errors="replace") for part in raw.split(b"\0") if part]
            except OSError:
                command = []
            kinds_by_process[key] = classify(command, comm)
    return current


def main() -> None:
    out = Path(sys.argv[1])
    interval = float(sys.argv[2]) if len(sys.argv) > 2 else 2.0
    out.parent.mkdir(parents=True, exist_ok=True)
    stream = out.open("a")
    stream.write(json.dumps(machine_header()) + "\n")
    stream.flush()
    running = True

    def stop(*_args: object) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    kinds_by_process: dict[tuple[int, str], str] = {}
    previous_ticks = scan(kinds_by_process)
    previous_cpu = read_cpu_line()
    previous_time = time.monotonic()
    while running:
        time.sleep(interval)
        current = scan(kinds_by_process)
        per_kind: dict[str, float] = defaultdict(float)
        for key, ticks in current.items():
            delta = ticks - previous_ticks.get(key, 0)
            if delta > 0:
                per_kind[kinds_by_process[key]] += delta / CLOCK_TICKS
        cpu = read_cpu_line()
        now = time.monotonic()
        elapsed = now - previous_time
        diff = [after - before for after, before in zip(cpu, previous_cpu, strict=False)]
        idle, iowait = diff[3], diff[4]
        steal = diff[7] if len(diff) > 7 else 0
        busy = sum(diff[:8]) - idle - iowait - steal
        record = {
            "t": time.time(),
            "dt": round(elapsed, 3),
            "busy_cores": round(busy / CLOCK_TICKS / elapsed, 3),
            "iowait_cores": round(iowait / CLOCK_TICKS / elapsed, 3),
            "steal_cores": round(steal / CLOCK_TICKS / elapsed, 3),
            "mem_available_kb": mem_available_kb(),
            "kinds": {kind: round(seconds, 3) for kind, seconds in per_kind.items()},
        }
        stream.write(json.dumps(record, sort_keys=True) + "\n")
        stream.flush()
        previous_ticks = current
        kinds_by_process = {key: kind for key, kind in kinds_by_process.items() if key in current}
        previous_cpu = cpu
        previous_time = now


if __name__ == "__main__":
    main()
