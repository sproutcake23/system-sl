"""CLI entry for ``system-sl --process-links``."""

from __future__ import annotations

import argparse
import json
import sys


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="system-sl --process-links",
        description="Process ActivityWatch/browser-history links into notes and an index.",
    )
    parser.add_argument("--hours", type=float, default=24.0, help="Look back this many hours (default 24).")
    parser.add_argument("--since", type=float, default=None, help="Unix timestamp lower bound.")
    parser.add_argument("--until", type=float, default=None, help="Unix timestamp upper bound.")
    parser.add_argument("--out", default=None, help="Knowledge directory (default ~/Documents/System-SL/knowledge).")
    parser.add_argument("--include-exploring", action="store_true", help="Also write notes for exploring links.")
    parser.add_argument("--allow-remote", action="store_true", help="Allow the configured remote LLM for notes.")
    parser.add_argument("--max-links", type=int, default=50)
    parser.add_argument("--min-duration", type=float, default=0.0)
    args = parser.parse_args(argv[1:])

    import time

    from system_sl.knowledge.pipeline import process_links

    end = args.until if args.until is not None else time.time()
    start = args.since if args.since is not None else end - args.hours * 3600
    result = process_links(
        start_ts=start,
        end_ts=end,
        knowledge_dir=args.out,
        include_exploring=args.include_exploring,
        allow_remote=args.allow_remote,
        max_links=args.max_links,
        min_duration=args.min_duration,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
