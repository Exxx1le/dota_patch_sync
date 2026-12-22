"""Check staged hero text against Valve records and keep diagnostics local."""

import json
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from .checks import mismatch
from .config import drive_directory
from .render import display_name, upgrade_effect
from .snapshot import MANIFEST_TITLE, linked
from .upgrades import (
    UPGRADE_TYPES, UpgradeStatus, classify_upgrade, flag_names, related_values,
)
from .valve import SyncError


def report_paths(output, destination, *names):
    folder = Path.cwd().resolve() / "reports"
    paths = tuple(folder / name for name in names)
    for path in (folder, *paths):
        if linked(path):
            raise SyncError(f"Linked validation report path: {path}")
    if destination is None and Path(".env").is_file():
        # A local-only build still needs to keep diagnostics out of a configured destination.
        try:
            destination = drive_directory().expanduser().resolve()
        except SyncError:
            pass  # No valid publication target configured.
    for root in (output, destination):
        if root is not None and (folder.is_relative_to(root) or root.is_relative_to(folder)):
            raise SyncError(f"Validation report must be outside the snapshot and DOTA_KB_DIR: {folder}")
    # A custom output may be requested from inside another managed snapshot.
    for parent in (folder, *folder.parents):
        manifest = parent / "manifest.txt"
        if manifest.is_file():
            with manifest.open(encoding="utf-8", errors="replace") as stream:
                if stream.readline().rstrip() == MANIFEST_TITLE:
                    raise SyncError(f"Validation report would be inside an existing snapshot: {parent}")
    return paths


def report_path(output, destination=None):
    return report_paths(output, destination, "validation.json")[0]


def write_json(path, report):
    path.parent.mkdir(exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete_on_close=False) as temp:
        json.dump(report, temp, ensure_ascii=False, indent=2)
        temp.write("\n")
        temp.close()
        Path(temp.name).replace(path)


class Validation:
    def __init__(self, patch):
        self.patch = patch
        self.counts = Counter()
        self.issues = []
        self.details = []

    def record_values(self, hero, ability, key, status, effect):
        self.counts["tokens_found"] += len(effect.tokens)
        for token in effect.tokens:
            self.counts["tokens_" + token["status"]] += 1
            if token["status"] != "resolved":
                token["severity"] = "warning"
                self.issue("VALUE_" + token["status"].upper(), hero, ability, key,
                           status, "kept_original_token")
                self.issues[-1].update(token=token["token"], reason=token["reason"])
            if token["method"] == "bonus_fallback" and token["status"] == "resolved":
                self.counts["bonus_fallbacks"] += 1
        for parameter in effect.parameters:
            self.counts["parameters"] += 1
            self.counts["calculated_finals" if parameter.final else "unknown_operations"] += 1
        self.details.append({
            "hero_id": hero["id"], "hero_name": display_name(hero), "ability_id": ability["id"],
            "ability_name": display_name(ability), "upgrade_type": key, "tokens": effect.tokens,
            "parameters": [asdict(param) for param in effect.parameters],
        })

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
        for key in UPGRADE_TYPES:
            effects = {}
            for ability in abilities:
                status = classify_upgrade(ability, key)
                effect = upgrade_effect(ability, key, status) if status.confirmed else None
                effects[id(ability)] = (ability, status, effect)
                if status.confirmed:
                    self.counts[f"confirmed_{key}"] += 1
                    if status is UpgradeStatus.GRANTED:
                        self.counts["granted_abilities"] += 1
                    self.record_values(hero, ability, key, status, effect)
                    if not effect.text:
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

            fault = mismatch(lines, hero, key, effects)
            if fault:
                ability, reason = fault
                self.issue("RENDER_MISMATCH", hero, ability, key, effects[id(ability)][1],
                           "blocked_snapshot", "error")
                self.issues[-1]["reason"] = reason

    def summary(self):
        codes = Counter(issue["code"] for issue in self.issues)
        return {
            **{key: self.counts[key] for key in ("heroes_checked", "confirmed_scepter", "confirmed_shard",
                                                "granted_abilities", "unknown_statuses")},
            **{key: self.counts[key] for key in (
                "tokens_found", "tokens_resolved", "tokens_unresolved", "tokens_ambiguous",
                "bonus_fallbacks", "parameters", "calculated_finals", "unknown_operations",
            )},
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
            f"Upgrade tokens: {counts['tokens_found']} found, {counts['tokens_resolved']} resolved "
            f"({counts['bonus_fallbacks']} via bonus_), {counts['tokens_unresolved']} unresolved, "
            f"{counts['tokens_ambiguous']} ambiguous",
            f"Upgrade parameters: {counts['parameters']}, calculated finals: {counts['calculated_finals']}, "
            f"unknown operations: {counts['unknown_operations']}",
            f"Unknown upgrade statuses: {counts['unknown_statuses']}",
        ]

    def finish(self, path, progress):
        counts = self.summary()
        report = {"patch": self.patch, "generated_at_utc": datetime.now(UTC).isoformat(),
                  "summary": counts, "issues": self.issues, "values": self.details}
        write_json(path, report)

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
