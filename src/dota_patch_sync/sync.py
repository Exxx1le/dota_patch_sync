"""Build a complete snapshot and publish it as a local directory."""

import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .changes import compare, index_name, save_comparison
from .render import display_name, file_name, header, hero_lines, item_lines, patch_lines
from .snapshot import MANIFEST_TITLE, SECTIONS, inventory_for, manifest_with_inventory, validate_members
from .validation import Validation, report_paths
from .valve import SyncError, ValveClient


@dataclass(frozen=True)
class Summary:
    patch: str
    heroes: int
    items: int
    neutral_items: int
    patches: int
    output: Path

    def counts(self):
        return (f"{self.heroes} heroes, {self.items} items "
                f"({self.neutral_items} neutral), {self.patches} patch notes")


def download_details(client, kind, entries, progress):
    total = len(entries)
    progress(f"Downloading {total} {kind} records from Valve...")
    results = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(client.detail, kind, row): row["id"] for row in entries}
        try:
            for count, future in enumerate(as_completed(futures), 1):
                results[futures[future]] = future.result()
                if count % 25 == 0 or count == total:
                    progress(f"  {kind}: {count}/{total}")
        except BaseException:
            for future in futures:
                future.cancel()
            raise
    return [results[row["id"]] for row in entries]


def note_names(heroes, items):
    abilities = {row["id"]: display_name(row) for row in items}
    for hero in heroes:
        for key in ("abilities", "talents", "facet_abilities"):
            for ability in hero.get(key, []):
                abilities.setdefault(ability["id"], display_name(ability))
    return {"heroes": {row["id"]: display_name(row) for row in heroes}, "abilities": abilities}


def write_text(path, lines):
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8", newline="\n")


def build_snapshot(stage, client, summary, heroes, catalog, items, notes):
    for section in SECTIONS:
        (stage / section).mkdir()
    patch = summary.patch
    hero_list = client.url("herolist")
    item_list = client.url("itemlist")
    validation = Validation(patch)
    used = set()
    for hero in heroes:
        sources = [client.url("herodata", hero_id=hero["id"]), hero_list]
        path = stage / "heroes" / file_name(hero, used)
        write_text(path, hero_lines(hero, patch, sources))
        validation.check_hero(hero, path.read_text(encoding="utf-8"))
    used.clear()
    for entry, item in zip(catalog, items, strict=True):
        sources = [client.url("itemdata", item_id=item["id"]), item_list]
        write_text(stage / "items" / file_name(item, used), item_lines(entry, item, patch, sources))
    names = note_names(heroes, items)
    patch_urls = []
    for payload in notes:
        version = payload["patch_number"]
        url = client.url("patchnotes", version=version)
        patch_urls.append(url)
        write_text(stage / "patches" / f"{version}.txt", patch_lines(payload, patch, url, names))
        write_text(stage / "mechanics" / f"{version}.txt",
                   patch_lines(payload, patch, url, names, mechanics=True))
    lines = header(MANIFEST_TITLE, patch, [client.url("patchnoteslist"), *patch_urls, hero_list,
                                         client.url("herodata", hero_id="{id}").replace("%7Bid%7D", "{id}"),
                                         item_list,
                                         client.url("itemdata", item_id="{id}").replace("%7Bid%7D", "{id}")])
    lines.extend([
        f"Download completed (UTC): {datetime.now(UTC).isoformat(timespec='seconds')}",
        f"Heroes: {summary.heroes}",
        f"Items: {summary.items}",
        f"Neutral items (Valve catalog): {summary.neutral_items}",
        f"Patch notes: {summary.patches}",
        f"Mechanics files: {summary.patches}",
        "Patch series: " + ", ".join(payload["patch_number"] for payload in notes),
        "",
        "Data is published in English by Valve. Unresolved placeholders indicate values",
        "that the public feeds do not supply unambiguously. Mechanics files describe",
        "published changes and do not constitute a complete specification of the game.",
    ])
    lines.extend(validation.manifest_lines())
    expected = {"heroes": summary.heroes, "items": summary.items,
                "mechanics": summary.patches, "patches": summary.patches}
    versions = [payload["patch_number"] for payload in notes]
    files = inventory_for(stage)
    validate_members(files, expected, versions)
    if any((stage / name).stat().st_size == 0 for name in files):
        raise SyncError("The staged snapshot contains an empty file")
    manifest = manifest_with_inventory("\n".join(lines), files)
    (stage / "manifest.txt").write_text(manifest, encoding="utf-8", newline="\n")
    return validation


def validate_output(output):
    if output.is_symlink() or output.is_junction():
        raise SyncError(f"Output directory cannot be a symbolic link or junction: {output}")
    if not output.exists():
        return
    if not output.is_dir():
        raise SyncError(f"Output path is not a directory: {output}")
    children = {path.name for path in output.iterdir()}
    if not children:
        return
    manifest = output / "manifest.txt"
    if children != SECTIONS | {"manifest.txt"} or not manifest.is_file():
        raise SyncError(f"Output must be empty or a dedicated dota_patch_sync directory: {output}")
    paths = [manifest, *(output / section for section in SECTIONS)]
    if any(path.is_symlink() or path.is_junction() for path in paths):
        raise SyncError(f"Output contains linked files or directories: {output}")
    for folder in paths[1:]:
        if not folder.is_dir() or any(
            path.suffix != ".txt" or not path.is_file() or path.is_symlink()
            for path in folder.iterdir()
        ):
            raise SyncError(f"Output contains files outside the generated layout: {folder}")
    with manifest.open(encoding="utf-8") as file:
        if file.readline().rstrip("\r\n") != MANIFEST_TITLE:
            raise SyncError(f"Output has no recognized dota_patch_sync manifest: {output}")


def publish(stage, output, backup, progress):
    validate_output(output)
    had_previous = output.exists()
    try:
        if had_previous:
            output.rename(backup)
        stage.rename(output)
    except BaseException:
        if had_previous and backup.exists() and not output.exists():
            try:
                backup.rename(output)
            except OSError as error:
                raise SyncError(f"Could not restore the previous snapshot; it remains at {backup}") from error
        raise
    if had_previous:
        try:
            shutil.rmtree(backup)
        except OSError as error:
            progress(f"Warning: published successfully, but could not remove backup {backup}: {error}")


def sync(output, *, client=None, progress=print, destination=None):
    client = client if client is not None else ValveClient()
    supplied = Path(output).expanduser().absolute()
    output = supplied.parent.resolve() / supplied.name
    if output == output.parent:
        raise SyncError("Select a dedicated output directory, not a filesystem root")
    validate_output(output)
    report, changes, index = report_paths(
        output, destination, "validation.json", "changes.json", index_name(output),
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    lock = output.with_name(f".{output.name}.dota-patch-sync.lock")
    backup = output.with_name(f".{output.name}.dota-patch-sync.backup")
    try:
        lock.mkdir()
    except FileExistsError as error:
        raise SyncError(f"Another sync may be running. Lock directory: {lock}") from error
    try:
        if backup.exists() or backup.is_symlink() or backup.is_junction():
            raise SyncError(f"A previous backup needs attention before syncing: {backup}")
        patches = client.patches()
        latest = patches[-1].version
        progress(f"Valve patch: {latest} ({len(patches)} releases in series {patches[-1].series})")
        notes = []
        for patch in patches:
            progress(f"Downloading patch notes {patch.version}...")
            notes.append(client.notes(patch))
        heroes = download_details(client, "hero", client.catalog("hero"), progress)
        item_catalog = client.catalog("item")
        items = download_details(client, "item", item_catalog, progress)
        neutral = sum(type(row.get("neutral_item_tier")) is int and row["neutral_item_tier"] >= 0
                      for row in item_catalog)
        summary = Summary(latest, len(heroes), len(items), neutral, len(patches), output)
        with tempfile.TemporaryDirectory(prefix=f".{output.name}.stage-", dir=output.parent) as directory:
            stage = Path(directory)
            progress("Writing and validating the staged knowledge base...")
            validation = build_snapshot(stage, client, summary, heroes, item_catalog, items, notes)
            validation.finish(report, progress)
            comparison, facts = compare(output, stage, heroes, index)
            progress("Checking the patch again before publication...")
            current = client.patches()
            if current != patches:
                raise SyncError(f"Valve's patch series changed while downloading "
                                f"({latest} → {current[-1].version}); rerun the sync")
            publish(stage, output, backup, progress)
            save_comparison(comparison, facts, index, changes, progress)
        return summary
    finally:
        lock.rmdir()
