"""Manual entry point for the Valve knowledge base sync."""

import argparse
import sys
from pathlib import Path

from .sync import sync
from .valve import SyncError


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build a local Dota 2 knowledge base from Valve.")
    parser.add_argument("--output-dir", required=True, type=Path, help="Dedicated output folder")
    args = parser.parse_args(argv)
    try:
        result = sync(args.output_dir, progress=lambda message: print(message, flush=True))
    except (SyncError, OSError, UnicodeError) as error:
        print(f"Sync failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Sync interrupted.", file=sys.stderr)
        return 130
    print(f"Published patch {result.patch}: {result.counts()}.")
    print(f"Output: {result.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
