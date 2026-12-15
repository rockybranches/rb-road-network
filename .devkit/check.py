#!/usr/bin/env python3
"""Checks this repository's copies of shared devkit files.

`dk sync` copies this file to .devkit/check.py, next to .devkit/lock.json. It
needs nothing but Python 3, so CI can run it without installing devkit:

    python3 .devkit/check.py

It fails if a synced file is missing or was edited by hand. Change the file in
rocapp/devkit instead, then run `dk sync` again here.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

LOCK = Path(".devkit") / "lock.json"
CHECKER = ".devkit/check.py"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def problems(root: Path) -> tuple[dict, list[str]]:
    try:
        lock = json.loads((root / LOCK).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {}, [f"cannot read {LOCK}: {exc}"]
    found = []
    files = dict(lock.get("files", {}))
    if lock.get("checker"):
        files[CHECKER] = lock["checker"]  # this file too: CI relies on it
    for name, expected in sorted(files.items()):
        path = root / name
        if not path.is_file():
            found.append(f"{name} is missing")
        elif sha256(path) != expected:
            found.append(f"{name} was changed after it was synced")
    return lock, found


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    root = Path(args[0]) if args else Path(__file__).resolve().parent.parent
    lock, found = problems(root)
    if found:
        print(f"devkit: {len(found)} problem{'s' if len(found) != 1 else ''} in {root}", file=sys.stderr)
        for line in found:
            print(f"  - {line}", file=sys.stderr)
        print("Don't edit these files here. Change them in rocapp/devkit, then run `dk sync` again.", file=sys.stderr)
        return 1
    print(f"devkit {lock.get('devkit', '?')}: {len(lock.get('files', {}))} synced files match")
    return 0


if __name__ == "__main__":
    sys.exit(main())
