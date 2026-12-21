"""Manual entry points for local sync and filesystem publication."""

import argparse
import sys
from pathlib import Path

from .config import drive_directory
from .progress import Watch
from .publish import publication_target, publish_local
from .sync import sync
from .valve import SyncError


def progress(message):
    print(message, flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build and publish a local Dota 2 knowledge base from Valve.")
    parser.add_argument("--output-dir", type=Path,
                        help="Local-only output folder, or the source folder with --publish-only")
    parser.add_argument("--publish-only", action="store_true",
                        help="Publish an existing local snapshot without requesting Valve")
    args = parser.parse_args(argv)
    local = args.output_dir if args.output_dir is not None else Path("data")
    wants_publication = args.publish_only or args.output_dir is None
    try:
        target = drive_directory() if wants_publication else None
        if target is not None and not args.publish_only:
            target = publication_target(local, target)
        if not args.publish_only:
            result = sync(local, progress=progress, destination=target)
            print(f"Published patch {result.patch}: {result.counts()}.")
            print(f"Output: {result.output}")
        if target is not None:
            progress("Validating and publishing the local snapshot to DOTA_KB_DIR...")
            with Watch(progress) as watch:
                snapshot = publish_local(local, target, progress=watch)
            print(f"Local publication complete: patch {snapshot.patch}, {len(snapshot.files)} files.")
            print(f"Destination: {target}")
    except (SyncError, OSError, UnicodeError) as error:
        print(f"Sync failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Sync interrupted.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
