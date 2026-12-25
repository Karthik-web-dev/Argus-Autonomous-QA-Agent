"""Deterministic, balanced test-file sharding for CI (no extra dependencies)."""

from __future__ import annotations

import argparse
from pathlib import Path


def _weight(path: Path) -> int:
    text = path.read_text(encoding="utf-8", errors="ignore")
    return (
        text.count("def test_") * 10
        + text.count("run_pipeline") * 40
        + text.count("playwright") * 20
        + text.count("BrowserSession") * 20
    )


def select_shard(tests_dir: Path, shard: int, total: int) -> list[Path]:
    if not 1 <= shard <= total:
        raise SystemExit(f"--shard must be between 1 and {total}, got {shard}")
    files = sorted(
        tests_dir.glob("test_*.py"),
        key=lambda p: (-_weight(p), p.as_posix()),
    )
    buckets: list[list[Path]] = [[] for _ in range(total)]
    totals = [0] * total
    for path in files:
        idx = totals.index(min(totals))
        buckets[idx].append(path)
        totals[idx] += _weight(path)
    return sorted(buckets[shard - 1], key=lambda p: p.as_posix())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tests-dir", type=Path, default=Path("packages/agent/tests"))
    parser.add_argument("--shard", type=int, required=True)
    parser.add_argument("--total", type=int, required=True)
    parser.add_argument(
        "--extra-browsers",
        action="store_true",
        help="Print 'firefox webkit' if this shard tests non-Chromium browsers.",
    )
    args = parser.parse_args()

    selected = select_shard(args.tests_dir, args.shard, args.total)
    if args.extra_browsers:
        needs_extra = any(
            "firefox" in p.read_text(encoding="utf-8", errors="ignore")
            or "webkit" in p.read_text(encoding="utf-8", errors="ignore")
            for p in selected
        )
        print("firefox webkit" if needs_extra else "")
        return 0

    for path in selected:
        print(path.as_posix())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
