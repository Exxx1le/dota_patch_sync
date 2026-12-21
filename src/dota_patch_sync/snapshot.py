"""Inventory and integrity checks for generated knowledge bases."""

import hashlib
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from .progress import track
from .render import RESERVED_NAMES
from .valve import PATCH_VERSION, SyncError

MANIFEST_TITLE = "Dota 2 knowledge base — dota_patch_sync"
SECTIONS = {"heroes", "items", "mechanics", "patches"}
INVENTORY = "SHA-256 inventory:"
COUNT_LABELS = {"heroes": "Heroes", "items": "Items", "mechanics": "Mechanics files",
                "patches": "Patch notes"}
ENDPOINTS = {"heroes": "/datafeed/herodata", "items": "/datafeed/itemdata",
             "mechanics": "/datafeed/patchnotes", "patches": "/datafeed/patchnotes"}
HASH_ENTRY = re.compile(r"([a-f0-9]{64})  ([a-z0-9/.-]+)")
FILENAME = re.compile(r"[a-z0-9][a-z0-9.-]*\.txt")


@dataclass(frozen=True)
class Snapshot:
    patch: str
    manifest: bytes
    files: dict[str, str]


def linked(path):
    return path.is_symlink() or path.is_junction()


def regular_file(path):
    if linked(path) or not path.is_file():
        raise SyncError(f"Expected an ordinary file: {path}")


def sha256_file(path):
    regular_file(path)
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def manifest_with_inventory(text, files):
    hashes = "\n".join(f"{digest}  {name}" for name, digest in sorted(files.items()))
    return f"{text.rstrip()}\n\n{INVENTORY}\n{hashes}\n"


def field(lines, label):
    matches = [line.removeprefix(f"{label}: ") for line in lines if line.startswith(f"{label}: ")]
    if len(matches) != 1 or not matches[0]:
        raise SyncError(f"Invalid manifest field: {label}")
    return matches[0]


def read_manifest(raw):
    text = raw.decode("utf-8")
    lines = text.splitlines()
    if not lines or lines[0] != MANIFEST_TITLE:
        raise SyncError("Unrecognized dota_patch_sync manifest")
    data, separator, inventory = text.partition(f"\n{INVENTORY}\n")
    lines = data.splitlines()
    patch = field(lines, "Snapshot patch")
    versions = field(lines, "Patch series").split(", ")
    if (not all(PATCH_VERSION.fullmatch(version) for version in versions)
            or len(set(versions)) != len(versions) or patch != versions[-1]):
        raise SyncError("Invalid manifest patch series")
    series = PATCH_VERSION.fullmatch(patch).group(1)
    if series not in versions or any(PATCH_VERSION.fullmatch(v).group(1) != series for v in versions):
        raise SyncError("Manifest mixes different patch series")
    counts = {}
    for folder, label in COUNT_LABELS.items():
        count = field(lines, label)
        if not re.fullmatch(r"[1-9][0-9]{0,7}", count):
            raise SyncError(f"Invalid manifest count for {folder}")
        counts[folder] = int(count)
    if counts["patches"] != len(versions) or counts["mechanics"] != len(versions):
        raise SyncError("Manifest patch counts do not match the patch series")

    files = None
    if separator:
        files = {}
        for line in inventory.splitlines():
            match = HASH_ENTRY.fullmatch(line)
            if not match:
                raise SyncError("Invalid SHA-256 inventory entry")
            digest, name = match.groups()
            folder, filename = split_name(name)
            if name in files:
                raise SyncError(f"Duplicate inventory entry: {name}")
            files[name] = digest
        validate_members(files, counts, versions)
    return data, patch, counts, versions, files


def split_name(name):
    parts = PurePosixPath(name).parts
    if (len(parts) != 2 or parts[0] not in SECTIONS or name != "/".join(parts)
            or not FILENAME.fullmatch(parts[1]) or parts[1].split(".")[0] in RESERVED_NAMES):
        raise SyncError(f"Unsafe inventory path: {name}")
    return parts


def validate_members(files, counts, versions):
    if Counter(split_name(name)[0] for name in files) != counts:
        raise SyncError("Snapshot files do not match the manifest counts")
    expected = {f"{folder}/{version}.txt" for folder in ("mechanics", "patches") for version in versions}
    if {name for name in files if split_name(name)[0] in {"mechanics", "patches"}} != expected:
        raise SyncError("Snapshot patch files do not match the manifest series")


def inventory_for(root, progress=None):
    paths = []
    if progress:
        progress("Listing local snapshot files...")
    for folder in sorted(SECTIONS):
        path = root / folder
        if linked(path) or not path.is_dir():
            raise SyncError(f"Missing or linked snapshot directory: {path}")
        for file in sorted(path.iterdir()):
            relative = f"{folder}/{file.name}"
            split_name(relative)
            paths.append(relative)
    return {name: sha256_file(root / name)
            for name in track(progress, "Hashing local snapshot", paths)}


def read_local_snapshot(root, *, progress=None):
    if progress:
        progress("Reading local manifest...")
    if linked(root) or not root.is_dir():
        raise SyncError(f"Local snapshot directory is missing or linked: {root}")
    manifest = root / "manifest.txt"
    regular_file(manifest)
    raw = manifest.read_bytes()
    data, patch, counts, versions, expected = read_manifest(raw)
    files = inventory_for(root, progress)
    validate_members(files, counts, versions)
    if expected is not None and files != expected:
        raise SyncError("Local snapshot failed SHA-256 verification")
    for name in track(progress, "Checking local snapshot", files):
        digest = files[name]
        file = root / name
        body = file.read_bytes()
        if hashlib.sha256(body).hexdigest() != digest:
            raise SyncError(f"Local snapshot changed during validation: {name}")
        lines = body.decode("utf-8").splitlines()
        divider = next((index for index, line in enumerate(lines) if set(line) == {"="}), 0)
        if not divider or lines[divider + 1:divider + 2] != [f"Snapshot patch: {patch}"]:
            raise SyncError(f"Missing or mismatched snapshot header: {name}")
        folder, _ = split_name(name)
        sources = lines[divider + 2:]
        end = sources.index("") if "" in sources else len(sources)
        try:
            urls = [urlsplit(line.removeprefix("Source: ")) for line in sources[:end]
                    if line.startswith("Source: ")]
        except ValueError as error:
            raise SyncError(f"Invalid source URL in {name}") from error
        if not any(url.scheme == "https" and url.netloc == "www.dota2.com"
                   and url.path == ENDPOINTS[folder] for url in urls):
            raise SyncError(f"Missing Valve source in {name}")
    if manifest.read_bytes() != raw:
        raise SyncError("Local manifest changed during validation")
    checked = raw if expected is not None else manifest_with_inventory(data, files).encode("utf-8")
    return Snapshot(patch, checked, files)
