"""Update only tracked files in an existing local synchronization folder."""

import hashlib
import os
import shutil
import tempfile
from pathlib import Path

from .progress import recovery_progress, track
from .snapshot import SECTIONS, Snapshot, linked, read_local_snapshot, read_manifest, regular_file, sha256_file
from .valve import SyncError

MANIFEST = "manifest.txt"


def publication_target(source, destination):
    destination = destination.expanduser()
    if not destination.is_absolute() or linked(destination) or not destination.is_dir():
        raise SyncError("DOTA_KB_DIR must name an existing absolute directory, not a link or junction")
    destination = destination.resolve(strict=True)
    source = source.resolve()
    if destination.is_relative_to(source) or source.is_relative_to(destination):
        raise SyncError("The local snapshot and DOTA_KB_DIR must be separate, non-overlapping directories")
    temporary = Path(tempfile.gettempdir()).resolve()
    if temporary.is_relative_to(destination):
        raise SyncError("The system temporary directory must be outside DOTA_KB_DIR")
    return destination


def verify_files(root, hashes, progress=None, stage=None):
    for name in track(progress, stage, hashes):
        if sha256_file(root / name) != hashes[name]:
            raise SyncError(f"SHA-256 verification failed: {root / name}")


def previous_snapshot(target, local, progress=None):
    if progress:
        progress("Reading destination manifest...")
    marker = target / MANIFEST
    if not marker.exists() and not linked(marker):
        if progress:
            progress("Verifying existing destination files: skipped (first publication).")
        return None
    regular_file(marker)
    raw = marker.read_bytes()
    data, version, _, _, files = read_manifest(raw)
    if files is None:
        local_data, *_ = read_manifest(local.manifest)
        if data.rstrip() != local_data.rstrip():
            raise SyncError("Destination has a legacy manifest. Use --publish-only with the matching local snapshot")
        # A manual copy of a legacy snapshot is adoptable only if every known file matches.
        files = local.files
    verify_files(target, files, progress, "Verifying existing destination files")
    return Snapshot(version, raw, files)


def install_file(source, destination, created):
    with source.open("rb") as reader, destination.open("xb") as writer:
        created.append(destination)
        shutil.copyfileobj(reader, writer)


def remove_file(path, removed):
    path.unlink()
    removed.append(path)


def restore(target, backup, previous, removed, created, folders, progress):
    marker = target / MANIFEST
    if marker in created:
        marker.unlink()
    new = [path for path in reversed(created) if path != marker]
    old = [path for path in removed if path != marker]

    def relative(path):
        return path.relative_to(target).as_posix()

    for path in track(progress, "Removing incomplete files", new, name=relative):
        path.unlink()
    for path in track(progress, "Restoring previous files", old, name=relative):
        install_file(backup / path.relative_to(target), path, [])
    for folder in reversed(folders):
        if not any(folder.iterdir()):
            folder.rmdir()
    if previous:
        verify_files(target, previous.files, progress, "Verifying restored files")
        if (target / MANIFEST) in removed:
            progress("Restoring and verifying manifest.txt...")
            restored_marker = []
            try:
                install_file(backup / MANIFEST, target / MANIFEST, restored_marker)
                if (target / MANIFEST).read_bytes() != previous.manifest:
                    raise SyncError("Restored manifest failed byte verification")
            except BaseException:
                for path in restored_marker:
                    path.unlink()
                raise


def apply_update(target, stage, backup, snapshot, previous, changes, progress):
    old_files = previous.files if previous else {}
    created, removed, folders = [], [], []
    marker = target / MANIFEST
    try:
        # While documents are changing, there is no manifest claiming a complete snapshot.
        if previous:
            if marker.read_bytes() != previous.manifest:
                raise SyncError("The destination manifest changed during preparation")
            remove_file(marker, removed)
        for section in sorted(SECTIONS):
            folder = target / section
            if not folder.exists():
                folder.mkdir()
                folders.append(folder)
        for name in track(progress, "Applying changes", sorted(changes)):
            file = target / name
            if name in old_files:
                verify_files(target, {name: old_files[name]})
                remove_file(file, removed)
            if name in snapshot.files:
                install_file(stage / name, file, created)
        verify_files(target, snapshot.files, progress, "Verifying published files")
        progress("Writing and verifying manifest.txt...")
        install_file(stage / MANIFEST, marker, created)
        if marker.read_bytes() != snapshot.manifest:
            raise SyncError("Published manifest failed byte verification")
    except BaseException:
        try:
            progress = recovery_progress(progress)
            progress("Starting rollback of local publication...")
            restore(target, backup, previous, removed, created, folders, progress)
        except BaseException as error:
            raise RecoveryError(f"Could not restore all files; recovery files are at {backup}") from error
        progress("Local publication failed. Previous files were restored.")
        raise


class RecoveryError(SyncError):
    """The external transaction directory must be retained for manual recovery."""


def prepare_files(source, target, stage, backup, snapshot, previous, changes, progress=None):
    previous_files = previous.files if previous else {}
    for name in track(progress, "Preparing changes and backups", sorted(changes)):
        if name in snapshot.files:
            file = stage / name
            file.parent.mkdir(parents=True, exist_ok=True)
            regular_file(source / name)
            shutil.copyfile(source / name, file)
            verify_files(stage, {name: snapshot.files[name]})
        if name in previous_files:
            file = backup / name
            file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(target / name, file)
            verify_files(backup, {name: previous_files[name]})
    if progress:
        progress("Preparing manifest.txt...")
    (stage / MANIFEST).write_bytes(snapshot.manifest)
    if previous:
        (backup / MANIFEST).write_bytes(previous.manifest)


def publish_local(source, destination, *, progress=print):
    progress("Checking publication directories...")
    target = publication_target(source, destination)
    snapshot = read_local_snapshot(source, progress=progress)
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(target)))).hexdigest()[:24]
    transaction = Path(tempfile.gettempdir()).resolve() / f"dota-patch-sync-{key}.lock"
    try:
        transaction.mkdir(mode=0o700)
    except FileExistsError as error:
        raise SyncError(f"Publication is already running or needs recovery: {transaction}") from error

    retain_transaction = False
    try:
        progress("Checking destination folders...")
        for section in SECTIONS:
            folder = target / section
            if linked(folder) or (folder.exists() and not folder.is_dir()):
                raise SyncError(f"Destination section is occupied by a file or link: {folder}")
        previous = previous_snapshot(target, snapshot, progress)
        old_files = previous.files if previous else {}
        added = snapshot.files.keys() - old_files.keys()
        removed = old_files.keys() - snapshot.files.keys()
        for name in track(progress, "Checking new destination paths", sorted(added)):
            file = target / name
            if file.exists() or linked(file):
                raise SyncError(f"Refusing to overwrite an unmanaged document: {file}")
        changes = {name for name in snapshot.files.keys() | old_files.keys()
                   if snapshot.files.get(name) != old_files.get(name)}
        modified = len(changes) - len(added) - len(removed)
        unchanged = len(snapshot.files) - len(added) - modified
        progress(f"Plan: {len(added)} added, {modified} modified, {len(removed)} removed, {unchanged} unchanged.")
        if not changes and previous and snapshot.manifest == previous.manifest:
            progress("Destination already has this verified local snapshot.")
            return snapshot
        if not changes:
            progress("Only manifest.txt changed.")
        stage, backup = transaction / "stage", transaction / "previous"
        stage.mkdir()
        backup.mkdir()
        prepare_files(source, target, stage, backup, snapshot, previous, changes, progress)
        apply_update(target, stage, backup, snapshot, previous, changes, progress)
        return snapshot
    except RecoveryError:
        retain_transaction = True
        raise
    finally:
        if not retain_transaction:
            try:
                shutil.rmtree(transaction)
            except OSError as error:
                progress(f"Could not remove the external transaction directory {transaction}: {error}")
