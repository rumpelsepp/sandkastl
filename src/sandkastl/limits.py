"""CPU and memory limits of all sandboxes together, by a systemd user slice."""

import argparse
import math
import os
import re
import subprocess
from collections.abc import Mapping, Sequence

from sandkastl.term import fail

# one cgroup for all sandboxes; no dash in the name: systemd would nest it (a-b.slice is in a.slice)
SLICE = "sandkastl.slice"
CPU_WEIGHT = 20  # the desktop's slices have 100
MEMORY = "60%"  # of the physical RAM
SWAP = "2G"  # swap is often zram, so it takes RAM as well


def default_cpus() -> int:
    """All CPUs but two, which stay free for the host."""
    return max(1, (os.cpu_count() or 1) - 2)


def memory_size(value: str) -> str:
    """A size as systemd reads it; a bare number would be bytes."""
    if not re.fullmatch(r"[1-9]\d*[KMGT%]", value.upper()):
        raise argparse.ArgumentTypeError(f"{value!r} is not a size like 16G or 50%")
    return value.upper()


def cpu_count(value: str) -> float:
    cpus = float(value)
    if not 0.1 <= cpus < math.inf:
        raise argparse.ArgumentTypeError("must be at least 0.1")
    return cpus


def current_limits() -> dict[str, str]:
    """The slice's limits by property; empty if systemd cannot be asked (setting them then fails)."""
    show = ["systemctl", "--user", "show", "--property=CPUQuotaPerSecUSec,MemoryMax", SLICE]
    result = subprocess.run(show, check=False, capture_output=True, text=True)
    return dict(line.split("=", 1) for line in result.stdout.splitlines())


def limit_command(cpus: float | None, memory: str | None, current: Mapping[str, str]) -> list[str]:
    """Set the limits of the slice, until the next boot; systemd makes the slice when needed.
    None: the current limit stays, or the default if there is none, so that a start without
    flags does not take memory from the running sandboxes."""
    if cpus is None and current.get("CPUQuotaPerSecUSec", "infinity") == "infinity":
        cpus = default_cpus()
    if memory is None and current.get("MemoryMax", "infinity") == "infinity":
        memory = MEMORY
    return [
        "systemctl",
        "--user",
        "set-property",
        "--runtime",
        SLICE,
        f"CPUWeight={CPU_WEIGHT}",
        *([f"CPUQuota={cpus * 100:.0f}%"] if cpus is not None else []),
        *([f"MemoryMax={memory}"] if memory is not None else []),
        f"MemorySwapMax={SWAP}",
    ]


def set_limits(command: Sequence[str] | None) -> None:
    """Run limit_command's command (None: no limits)."""
    if command and subprocess.run(command, check=False).returncode != 0:
        fail("setting the limits failed (--no-limit starts without them)")
