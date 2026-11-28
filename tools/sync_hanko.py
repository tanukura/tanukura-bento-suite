"""Keep every tanukura-bento-shield.svg in lockstep with the canonical shield."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

WORKSPACES = Path(__file__).resolve().parents[2]
CANONICAL = WORKSPACES / "tanukura-bento-suite" / "docs" / "assets" / "tanukura-bento-shield.svg"


def find_shields() -> list[Path]:
    return sorted(WORKSPACES.rglob("docs/assets/tanukura-bento-shield.svg"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="report drift only")
    args = parser.parse_args()

    if not CANONICAL.is_file():
        print(f"canonical shield missing: {CANONICAL}", file=sys.stderr)
        return 1

    canonical_bytes = CANONICAL.read_bytes().replace(b"\r\n", b"\n")
    shields = find_shields()
    print(f"found {len(shields)} shield files")

    changed = 0
    for path in shields:
        rel = path.relative_to(WORKSPACES).as_posix()
        current = path.read_bytes().replace(b"\r\n", b"\n")
        if current == canonical_bytes:
            print(f"  ok: {rel}")
            continue
        if args.check:
            print(f"  DRIFT: {rel}")
        else:
            path.write_bytes(canonical_bytes)
            print(f"  synced: {rel}")
        changed += 1

    print(f"{'drift' if args.check else 'synced'}: {changed}")
    return 1 if (args.check and changed > 0) else 0


if __name__ == "__main__":
    sys.exit(main())
