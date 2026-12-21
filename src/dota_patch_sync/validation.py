"""Check staged hero text against Valve records and keep diagnostics local."""

import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from .config import drive_directory
from .render import NO_UPGRADE, display_name, plain_text, upgrade_name
from .snapshot import MANIFEST_TITLE, linked
from .upgrades import (
    UPGRADE_TYPES, UpgradeStatus, classify_upgrade, description, flag_names, related_values,
)
from .valve import SyncError


def report_path(output, destination=None):
    folder = Path.cwd().resolve() / "reports"
    path = folder / "validation.json"
    if linked(folder) or linked(path):
        raise SyncError(f"Linked validation report path: {path}")
    if destination is None and Path(".env").is_file():
        # A local-only build still needs to keep diagnostics out of a configured destination.
        try:
            destination = drive_directory().expanduser().resolve()
        except SyncError:
            pass  # No valid publication target configured.
    for root in (output, destination):
        if root is not None and (path.is_relative_to(root) or root.is_relative_to(path)):
            raise SyncError(f"Validation report must be outside the snapshot and DOTA_KB_DIR: {path}")
    # A custom output may be requested from inside another managed snapshot.
    for parent in (folder, *folder.parents):
        manifest = parent / "manifest.txt"
        if manifest.is_file():
            with manifest.open(encoding="utf-8", errors="replace") as stream:
                if stream.readline().rstrip() == MANIFEST_TITLE:
                    raise SyncError(f"Validation report would be inside an existing snapshot: {parent}")
    return path


def summary_matches(lines, key, expected):
    """Read back the two lists and effect headings independently of the formatter."""
    title = f"### Aghanim's {key.title()}"
    if lines.count(title) != 1 or f"## Aghanim's {key.title()}" in lines:
        return False
    start = lines.index(title) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("##")), len(lines))
    section = [line for line in lines[start:end] if line]
    if not expected:
        return section == [NO_UPGRADE]
    prefix = []
    for status, heading in ((UpgradeStatus.UPGRADED, "Upgraded abilities:"),
                            (UpgradeStatus.GRANTED, "Granted abilities:")):
        prefix.append(heading)
        prefix.extend([f"- {name}" for name, kind in expected if kind is status] or ["- None"])
    if section[:len(prefix)] != prefix or NO_UPGRADE in section:
        return False
    body = section[len(prefix):]
    effects = [line for line in body if line.startswith("Effect — ")]
    return (body[:1] == effects[:1] and effects == [f"Effect — {name}:" for name, _ in expected]
            and "Upgraded abilities:" not in body and "Granted abilities:" not in body)


class Validation:
    def __init__(self, patch):
        self.patch = patch
        self.counts = Counter()
        self.issues = []

    def issue(self, code, hero, ability, key, status, action, severity="warning"):
        flags = {name: ability[name] for name in flag_names(key) if name in ability}
        self.issues.append({
            "severity": severity, "code": f"UPGRADE_{code}",
            "hero_id": hero["id"], "hero_name": display_name(hero),
            "ability_name": display_name(ability), "ability_internal_name": ability["name"],
            "upgrade_type": key, "status": status.value, "flags": flags,
            "excluded_description": None if status.confirmed else ability.get(f"{key}_loc"),
            "special_values": related_values(ability, key), "action": action,
        })

    def check_hero(self, hero, text):
        self.counts["heroes_checked"] += 1
        lines = text.splitlines()
        abilities = hero["abilities"] + hero.get("facet_abilities", [])
        headings = ["## Verified Aghanim's upgrades", "### Aghanim's Scepter",
                    "### Aghanim's Shard", "## Hero attributes"]
        layout = [line for line in lines if line in headings] == headings
        for key in UPGRADE_TYPES:
            expected = []
            for ability in abilities:
                status = classify_upgrade(ability, key)
                if status.confirmed:
                    self.counts[f"confirmed_{key}"] += 1
                    if status is UpgradeStatus.GRANTED:
                        self.counts["granted_abilities"] += 1
                    expected.append((upgrade_name(ability), status))
                    if not plain_text(description(ability, key, status)):
                        self.issue("DESCRIPTION_MISSING", hero, ability, key, status, "kept_confirmed_upgrade")
                elif status is UpgradeStatus.CONFLICT:
                    self.issue("DESCRIPTION_CONFLICT", hero, ability, key, status,
                               "excluded_from_active_upgrades")
                elif status is UpgradeStatus.RELATED_VALUES:
                    self.issue("RELATED_VALUES", hero, ability, key, status, "kept_as_related_values", "info")
                elif status is UpgradeStatus.UNKNOWN:
                    self.counts["unknown_statuses"] += 1
                    if any(name not in ability for name in flag_names(key)):
                        self.issue("FLAGS_MISSING", hero, ability, key, status, "excluded_from_active_upgrades")
                if any(name in ability and type(ability[name]) is not bool for name in flag_names(key)):
                    action = "kept_confirmed_upgrade" if status.confirmed else "excluded_from_active_upgrades"
                    self.issue("FLAGS_INVALID", hero, ability, key, status, action)

            if not layout or not summary_matches(lines, key, expected):
                # The inconsistency concerns the whole list, not any one ability.
                self.issues.append({
                    "severity": "error", "code": "UPGRADE_RENDER_MISMATCH",
                    "hero_id": hero["id"], "hero_name": display_name(hero), "upgrade_type": key,
                    "expected": [{"ability_name": name, "status": status.value} for name, status in expected],
                    "action": "blocked_snapshot",
                })

    def summary(self):
        codes = Counter(issue["code"] for issue in self.issues)
        return {
            **{key: self.counts[key] for key in ("heroes_checked", "confirmed_scepter", "confirmed_shard",
                                                "granted_abilities", "unknown_statuses")},
            "affected_heroes": len({issue["hero_id"] for issue in self.issues}),
            "description_conflicts": codes["UPGRADE_DESCRIPTION_CONFLICT"],
            "related_values": codes["UPGRADE_RELATED_VALUES"],
            "missing_descriptions": codes["UPGRADE_DESCRIPTION_MISSING"],
            "warnings": sum(issue["severity"] == "warning" for issue in self.issues),
            "errors": codes["UPGRADE_RENDER_MISMATCH"],
        }

    def manifest_lines(self):
        return [
            "", "Upgrade validation policy:",
            "Direct upgrades are confirmed by Valve ability flags.",
            "Descriptions and numeric values alone do not confirm an active ability upgrade.",
            "", "Upgrade validation summary:", *self.summary_lines(),
        ]

    def summary_lines(self):
        counts = self.summary()
        return [
            f"Description conflicts: {counts['description_conflicts']}",
            f"Related numeric values: {counts['related_values']}",
            f"Missing descriptions: {counts['missing_descriptions']}",
            f"Unknown upgrade statuses: {counts['unknown_statuses']}",
        ]

    def finish(self, path, progress):
        counts = self.summary()
        report = {"patch": self.patch, "generated_at_utc": datetime.now(UTC).isoformat(),
                  "summary": counts, "issues": self.issues}
        path.parent.mkdir(exist_ok=True)
        with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete_on_close=False) as temp:
            json.dump(report, temp, ensure_ascii=False, indent=2)
            temp.write("\n")
            temp.close()
            Path(temp.name).replace(path)

        result = "Validation completed with warnings." if counts["warnings"] else "Validation completed."
        progress("\n".join([
            "Knowledge base validation", "=========================",
            f"Patch: {self.patch}", f"Heroes checked: {counts['heroes_checked']}",
            f"Confirmed Scepter upgrades: {counts['confirmed_scepter']}",
            f"Confirmed Shard upgrades: {counts['confirmed_shard']}",
            f"Granted abilities: {counts['granted_abilities']}",
            *self.summary_lines(),
            f"Affected heroes: {counts['affected_heroes']}", f"Errors: {counts['errors']}",
            "Validation failed." if counts["errors"] else result, f"Report: {path}",
        ]))
        if counts["errors"]:
            raise SyncError(f"UPGRADE_RENDER_MISMATCH: inconsistent hero summary. See {path}")
