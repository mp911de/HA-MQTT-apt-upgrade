#!/usr/bin/env python3
"""Stand-in for apt-get that keeps its package state in a directory."""

import json
import os
from pathlib import Path
import sys

STATE = Path(os.environ["FAKE_APT_STATE"])
PENDING = STATE / "pending.json"
CALLS = STATE / "calls.log"
EXIT_CODE = STATE / "exit_code"
AUTOREMOVE = STATE / "autoremove.json"


def main() -> int:
    arguments = sys.argv[1:]
    with CALLS.open("a") as calls:
        calls.write(" ".join(arguments) + "\n")
    pending = json.loads(PENDING.read_text())
    if "update" in arguments:
        available = STATE / "available.json"
        if available.exists():
            PENDING.write_text(available.read_text())
        return exit_code()
    unused = json.loads(AUTOREMOVE.read_text()) if AUTOREMOVE.exists() else []
    if "-s" in arguments and "autoremove" in arguments:
        for name in unused:
            print(f"Remv {name} [1.0]")
        return exit_code()
    if "-s" in arguments:
        for name, (old, new) in pending.items():
            print(f"Inst {name} [{old}] ({new} Debian:13.8/stable [arm64])")
        return exit_code()
    status_fd = next(
        int(argument.partition("=")[2])
        for argument in arguments
        if argument.startswith("APT::Status-Fd=")
    )
    names = arguments[arguments.index("--only-upgrade") + 1 :] if "install" in arguments else []
    if "full-upgrade" in arguments:
        held = STATE / "held.json"
        if held.exists():
            pending |= json.loads(held.read_text())
            held.unlink()
    if "autoremove" in arguments:
        with os.fdopen(status_fd, "w") as status:
            for index, name in enumerate(unused):
                percent = 100 * index / len(unused)
                status.write(f"pmstatus:{name}:{percent:.4f}:Removing {name} (arm64)\n")
        AUTOREMOVE.write_text("[]")
        return exit_code()
    selected = [name for name in pending if not names or name in names]
    code = exit_code()
    with os.fdopen(status_fd, "w") as status:
        status.write("dlstatus:1:50.0000:Retrieving file 1 of 2\n")
        status.write("dlstatus:2:100.0000:Retrieving file 2 of 2\n")
        for index, name in enumerate(selected):
            percent = 100 * index / len(selected)
            status.write(f"pmstatus:{name}:arm64:{percent:.4f}:Unpacking {name} (arm64)\n")
            if code:
                status.write(f"pmerror:{name}:{percent:.4f}:failed\n")
                return code
            del pending[name]
        status.write("pmstatus:dpkg-exec:100.0000:Running dpkg\n")
    PENDING.write_text(json.dumps(pending))
    return 0


def exit_code() -> int:
    return int(EXIT_CODE.read_text()) if EXIT_CODE.exists() else 0


if __name__ == "__main__":
    sys.exit(main())
