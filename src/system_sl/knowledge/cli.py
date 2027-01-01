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
    parser.add_argument(
        "--all",
        action="store_true",
        help="Consider all links still present in ActivityWatch/browser history (no look-back window).",
    )
    parser.add_argument("--hours", type=float, default=24.0, help="Look back this many hours (default 24).")
    parser.add_argument("--since", type=float, default=None, help="Unix timestamp lower bound.")
    parser.add_argument("--until", type=float, default=None, help="Unix timestamp upper bound.")
    parser.add_argument("--out", default=None, help="Knowledge directory (default ~/Documents/System-SL/knowledge).")
    parser.add_argument("--include-exploring", action="store_true", help="Also write notes for exploring links.")
    parser.add_argument("--allow-remote", action="store_true", help="Allow the configured remote LLM for notes.")
    parser.add_argument(
        "--max-links",
        type=int,
        default=None,
        help="Maximum links to process (default 50; 0 means no limit; --all defaults to no limit).",
    )
    parser.add_argument("--min-duration", type=float, default=0.0)
    parser.add_argument("--day", default=None, help="Day to summarize (YYYY-MM-DD; chats mode only).")
    parser.add_argument("--force", action="store_true", help="Rewrite the summary even if unchanged (chats mode).")
    # entry.py dispatches on --process-links / --summarize-chats but passes the
    # full argv through; strip the dispatch flags so argparse rejects neither.
    chat_mode = "--summarize-chats" in argv
    forwarded = [a for a in argv[1:] if a not in ("--process-links", "--summarize-chats")]
    args = parser.parse_args(forwarded)

    import time

    if chat_mode:
        from system_sl.knowledge.pipeline import process_chats

        result = process_chats(
            day=args.day,
            knowledge_dir=args.out,
            allow_remote=args.allow_remote,
            force=args.force,
        )
        print(json.dumps(result, indent=2))
        return 0

    from system_sl.knowledge.pipeline import process_links

    end = args.until if args.until is not None else time.time()
    if args.since is not None:
        start = args.since
    elif args.all:
        start = 0.0
    else:
        start = end - args.hours * 3600
    if args.max_links is None:
        max_links = 0 if args.all else 50
    else:
        max_links = args.max_links
    result = process_links(
        start_ts=start,
        end_ts=end,
        knowledge_dir=args.out,
        include_exploring=args.include_exploring,
        allow_remote=args.allow_remote,
        max_links=max_links,
        min_duration=args.min_duration,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
