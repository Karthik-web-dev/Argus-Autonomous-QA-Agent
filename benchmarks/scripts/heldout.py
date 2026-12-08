"""Apply and revert the private held-out patch (see docs/benchmark.md, "Held-out procedure").

    python benchmarks/scripts/heldout.py check  <argus-heldout dir>
    python benchmarks/scripts/heldout.py apply  <argus-heldout dir>
    python benchmarks/scripts/heldout.py revert <argus-heldout dir>

Never prints the patch: only whether it applied.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PATCH_NAME = "heldout.patch"
MANIFEST_NAME = "manifest.json"


class HeldoutError(RuntimeError):
    pass


def patch_path(heldout_dir: Path) -> Path:
    path = Path(heldout_dir) / PATCH_NAME
    if not path.is_file():
        raise HeldoutError(f"no {PATCH_NAME} in {heldout_dir}")
    if ROOT in path.resolve().parents:
        raise HeldoutError("the held-out patch must live outside this repository")
    return path


def _git_apply(patch: Path, *flags: str) -> bool:
    result = subprocess.run(["git", "apply", *flags, str(patch)], cwd=ROOT,
                            capture_output=True, text=True)
    return result.returncode == 0


def is_applied(patch: Path) -> bool:
    return _git_apply(patch, "--reverse", "--check")


def check(heldout_dir: Path) -> str:
    patch = patch_path(heldout_dir)
    if is_applied(patch):
        return "applied"
    if _git_apply(patch, "--check"):
        return "applies cleanly"
    raise HeldoutError("the patch does not apply onto this checkout; rebase it onto the clean apps")


def apply(heldout_dir: Path) -> None:
    patch = patch_path(heldout_dir)
    if is_applied(patch):
        return
    if not _git_apply(patch):
        raise HeldoutError("the patch does not apply onto this checkout")


def revert(heldout_dir: Path) -> None:
    patch = patch_path(heldout_dir)
    if is_applied(patch) and not _git_apply(patch, "--reverse"):
        raise HeldoutError("could not revert the patch; restore the apps with git checkout")


@contextmanager
def applied(heldout_dir: Path) -> Iterator[Path]:
    """Apply for the duration of a run; always revert, even on failure."""
    apply(heldout_dir)
    try:
        yield Path(heldout_dir) / MANIFEST_NAME
    finally:
        revert(heldout_dir)


def main() -> None:
    parser = argparse.ArgumentParser(description="Apply or revert the private held-out patch")
    parser.add_argument("command", choices=("check", "apply", "revert"))
    parser.add_argument("heldout_dir", type=Path, help="private argus-heldout directory")
    args = parser.parse_args()
    try:
        if args.command == "check":
            print(check(args.heldout_dir))
        else:
            {"apply": apply, "revert": revert}[args.command](args.heldout_dir)
            print(f"{args.command}: done")
    except HeldoutError as error:
        sys.exit(f"heldout: {error}")


if __name__ == "__main__":
    main()
