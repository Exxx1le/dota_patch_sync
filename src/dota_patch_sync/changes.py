"""Compare consecutive successful builds of one local output, independently of Drive."""

import hashlib
import json
import os

from .snapshot import SECTIONS, inventory_for, read_manifest
from .upgrades import UPGRADE_TYPES, classify_upgrade, description_field, flag_names
from .validation import write_json
from .valve import SyncError

# Older indexes lack granted descriptions and unit flags. Compare files only on upgrade.
SCHEMA = 2


def digest(data):
    return hashlib.sha256(data).hexdigest()


def index_name(output):
    return f"facts-{digest(os.fsencode(os.path.normcase(str(output))))}.json"


def facts_for(heroes):
    facts = {}
    for hero in heroes:
        for group in ("abilities", "facet_abilities"):
            for ability in hero.get(group, []):
                identity = f"{hero['id']}/{ability['id']}"
                common = {"hero": hero["name"], "ability": ability["name"]}
                facts[identity] = common
                for key in UPGRADE_TYPES:
                    status = classify_upgrade(ability, key)
                    fields = [*flag_names(key), f"{key}_loc"]
                    if description_field(ability, key, status) == "desc_loc":
                        fields.append("desc_loc")
                    facts[f"{identity}/{key}"] = {
                        "status": status.value,
                        **{field: ability[field] for field in fields if field in ability},
                    }
                for row in ability["special_values"]:
                    name = f"{identity}/values/{row['name']}"
                    # Keep duplicate rows and distinguish absent fields from empty arrays.
                    facts.setdefault(name, []).append({
                        field: row[field] for field in ("values_float", "values_scepter", "values_shard", "is_percentage")
                        if field in row
                    })
    for value in facts.values():
        if isinstance(value, list):
            value.sort(key=lambda row: json.dumps(row, sort_keys=True))
    return facts


def delta(old, new, include_unchanged=False):
    result = {"added": [], "removed": [], "modified": []}
    if include_unchanged:
        result["unchanged"] = []
    for key in sorted(old.keys() | new.keys()):
        if key not in old:
            result["added"].append({"key": key, "new": new[key]})
        elif key not in new:
            result["removed"].append({"key": key, "old": old[key]})
        elif old[key] != new[key]:
            result["modified"].append({"key": key, "old": old[key], "new": new[key]})
        elif include_unchanged:
            result["unchanged"].append(key)
    return result


def baseline(output, index):
    marker = output / "manifest.txt"
    if not marker.is_file():
        return None, None, None
    files = inventory_for(output)
    raw = marker.read_bytes()
    try:
        _, patch, _, _, expected = read_manifest(raw)
    except (SyncError, UnicodeError):
        return None, files, None
    if files != expected or not index.is_file():
        return patch, files, None
    try:
        data = json.loads(index.read_text(encoding="utf-8"))
        if (isinstance(data, dict) and data.get("schema") == SCHEMA
                and data.get("manifest_sha256") == digest(raw) and isinstance(data.get("facts"), dict)):
            return patch, files, data["facts"]
    except (ValueError, OSError):
        pass
    return patch, files, None


def compare(output, stage, heroes, index):
    old_patch, old_files, old_facts = baseline(output, index)
    manifest = (stage / "manifest.txt").read_bytes()
    _, patch, _, _, files = read_manifest(manifest)
    current = facts_for(heroes)
    fingerprint = digest(manifest)
    report = {
        "old_patch": old_patch, "new_patch": patch, "manifest_sha256": fingerprint,
        "status": {kind: "available" if prior is not None else "baseline unavailable"
                   for kind, prior in (("files", old_files), ("facts", old_facts))},
        "summary": {}, "files": {}, "facts": {},
    }
    if old_files is not None:
        for section in sorted(SECTIONS):
            before, after = ({k: v for k, v in mapping.items() if k.startswith(section + "/")}
                             for mapping in (old_files, files))
            report["files"][section] = delta(before, after, True)
        report["summary"]["files"] = {
            kind: sum(len(group[kind]) for group in report["files"].values())
            for kind in ("added", "modified", "removed", "unchanged")
        }
    if old_facts is not None:
        report["facts"] = delta(old_facts, current)
        report["summary"]["facts"] = {kind: len(rows) for kind, rows in report["facts"].items()}
    return report, {"schema": SCHEMA, "manifest_sha256": fingerprint, "facts": current}


def save_comparison(report, data, index, changes, progress):
    for kind, status in report["status"].items():
        counts = report["summary"].get(kind, {})
        summary = ", ".join(f"{n} {label}" for label, n in counts.items())
        progress(f"Local snapshot {kind}: {summary or status}.")
    for path, payload in ((index, data), (changes, report)):
        try:
            write_json(path, payload)
        except OSError as error:
            progress(f"Warning: local snapshot replaced, but {path.name} was not updated: {error}")
        else:
            progress(f"Saved {path.name}.")
