"""Fetch and validate public Valve feeds."""

import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from http.client import IncompleteRead
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE_URL = "https://www.dota2.com/datafeed/"
PATCH_VERSION = re.compile(r"(\d+(?:\.\d+)+)([a-z]*)", re.ASCII)
ABILITY_NUMBERS = ("cast_ranges", "cast_points", "channel_times", "cooldowns", "durations",
                   "damages", "mana_costs", "gold_costs", "health_costs")


class SyncError(Exception):
    """A failed synchronization that can be shown in the CLI."""


def object_at(value, context):
    if not isinstance(value, dict):
        raise SyncError(f"{context}: expected a JSON object")
    return value


def objects_at(value, context, *, nonempty=False):
    if not isinstance(value, list) or (nonempty and not value):
        raise SyncError(f"{context}: expected {'a nonempty' if nonempty else 'an'} array")
    return [object_at(entry, context) for entry in value]


def entity_id(record, context):
    value = record.get("id")
    if type(value) is not int or value <= 0:
        raise SyncError(f"{context}: expected a positive integer ID")
    return value


def validate_entity(record, context):
    entity_id(record, context)
    if not isinstance(record.get("name"), str) or not record["name"].strip():
        raise SyncError(f"{context}: missing internal name")
    if not isinstance(record.get("name_loc"), str):
        raise SyncError(f"{context}: invalid localized name")


def validate_numbers(numbers, context):
    if not isinstance(numbers, list) or any(type(n) not in (int, float) for n in numbers):
        raise SyncError(f"{context}: expected a numeric array")


def validate_ability(record, context):
    validate_entity(record, context)
    if not isinstance(record.get("desc_loc"), str):
        raise SyncError(f"{context}: missing description")
    for key in ABILITY_NUMBERS:
        if key in record:
            validate_numbers(record[key], f"{context}: {key}")
    values = objects_at(record.get("special_values"), f"{context}: special_values")
    for value in values:
        if not isinstance(value.get("name"), str) or not value["name"]:
            raise SyncError(f"{context}: invalid special value name")
        if "heading_loc" in value and not isinstance(value["heading_loc"], str):
            raise SyncError(f"{context}: invalid special value heading")
        validate_numbers(value.get("values_float"), f"{context}: {value['name']}")
        for key in ("values_shard", "values_scepter"):
            if key in value:
                validate_numbers(value[key], f"{context}: {value['name']} {key}")
        for bonus in objects_at(value.get("bonuses", []), f"{context}: talent bonuses"):
            if not isinstance(bonus.get("name"), str) or type(bonus.get("value")) not in (int, float):
                raise SyncError(f"{context}: invalid talent bonus")


def validate_note_rows(rows, context):
    for row in rows:
        for key, value in row.items():
            if key in {"note", "title", "info", "localized_name"} and not isinstance(value, str):
                raise SyncError(f"{context}: invalid note {key}")
            if key in {"hero_id", "ability_id"} and type(value) is not int:
                raise SyncError(f"{context}: invalid note {key}")
            if key in {"generic", "abilities", "facets", "hero_notes", "ability_notes",
                       "talent_notes", "neutral_creep_notes"}:
                validate_note_rows(objects_at(value, f"{context}: {key}"), context)


@dataclass(frozen=True)
class Patch:
    version: str
    timestamp: int

    @property
    def series(self):
        return PATCH_VERSION.fullmatch(self.version).group(1)


def patch_series(payload):
    if payload.get("success") is not True:
        raise SyncError("patchnoteslist: Valve did not report success")
    patches = {}
    for row in objects_at(payload.get("patches"), "patchnoteslist", nonempty=True):
        version, stamp = row.get("patch_number"), row.get("patch_timestamp")
        if not isinstance(version, str) or not PATCH_VERSION.fullmatch(version):
            raise SyncError(f"patchnoteslist: invalid version {version!r}")
        if type(stamp) is not int or stamp <= 0:
            raise SyncError(f"patchnoteslist: invalid timestamp for {version}")
        try:
            datetime.fromtimestamp(stamp, UTC)
        except (ValueError, OverflowError, OSError) as error:
            raise SyncError(f"patchnoteslist: invalid timestamp for {version}") from error
        if version in patches:
            raise SyncError(f"patchnoteslist: duplicate version {version}")
        patches[version] = Patch(version, stamp)

    def order(patch):
        return (patch.timestamp, tuple(map(int, patch.series.split("."))),
                PATCH_VERSION.fullmatch(patch.version).group(2))

    latest = max(patches.values(), key=order)
    if latest.series not in patches:
        raise SyncError(f"patchnoteslist: missing base patch {latest.series}")
    return tuple(sorted((p for p in patches.values() if p.series == latest.series), key=order))


class ValveClient:
    def __init__(self, *, timeout=15, attempts=3):
        self.timeout = timeout
        self.attempts = attempts

    @staticmethod
    def url(endpoint, **params):
        return BASE_URL + endpoint + "?" + urlencode({"language": "english", **params})

    def get(self, endpoint, **params):
        url = self.url(endpoint, **params)
        request = Request(url, headers={
            "Accept": "application/json",
            "Cache-Control": "no-cache",
            "User-Agent": "dota-patch-sync/0.1",
        })
        for attempt in range(self.attempts):
            delay = 2 ** attempt
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    return object_at(json.load(response, parse_constant=invalid_constant), url)
            except HTTPError as error:
                with error:
                    if error.code not in (408, 429, 500, 502, 503, 504):
                        raise SyncError(f"{url}: HTTP {error.code}") from error
                    reason = f"HTTP {error.code}"
                    retry_after = error.headers.get("Retry-After", "") if error.headers else ""
                    if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) < 7:
                        delay = max(delay, min(30, int(retry_after)))
            except (OSError, IncompleteRead, ValueError) as error:
                reason = str(error)
            if attempt + 1 < self.attempts:
                time.sleep(delay)
        raise SyncError(f"{url}: failed after {self.attempts} attempts ({reason})")

    def patches(self):
        return patch_series(self.get("patchnoteslist"))

    def result_rows(self, endpoint, key, **params):
        url = self.url(endpoint, **params)
        payload = self.get(endpoint, **params)
        result = object_at(payload.get("result"), url)
        # itemlist omits status; the detail feeds currently include it.
        if "status" in result and (type(result["status"]) is not int or result["status"] != 1):
            raise SyncError(f"{url}: failed result status {result['status']!r}")
        data = object_at(result.get("data"), url)
        return objects_at(data.get(key), f"{url}: {key}", nonempty=True)

    def catalog(self, kind):
        key = {"hero": "heroes", "item": "itemabilities"}[kind]
        rows = self.result_rows(kind + "list", key)
        seen = set()
        for row in rows:
            validate_entity(row, key)
            value = row["id"]
            if value in seen:
                raise SyncError(f"{key}: duplicate ID {value}")
            seen.add(value)
        return rows

    def detail(self, kind, entry):
        number = entry["id"]
        key = {"hero": "heroes", "item": "items"}[kind]
        rows = self.result_rows(kind + "data", key, **{kind + "_id": number})
        context = f"{kind} {number}"
        if len(rows) != 1 or entity_id(rows[0], context) != number:
            raise SyncError(f"{context}: Valve returned unexpected records")
        record = rows[0]
        validate_entity(record, context)
        if record["name"] != entry["name"]:
            raise SyncError(f"{context}: internal name differs from the catalog")
        if kind == "item":
            validate_ability(record, context)
            if record.get("is_item") is not True or type(record.get("item_cost")) is not int:
                raise SyncError(f"{context}: missing item type or cost")
        else:
            for field in ("str_base", "agi_base", "int_base", "max_health", "max_mana"):
                if type(record.get(field)) not in (int, float):
                    raise SyncError(f"{context}: invalid {field}")
            for field in ("abilities", "talents", "facet_abilities"):
                if field == "facet_abilities" and field not in record:
                    continue
                rows = objects_at(record.get(field), f"{context}: {field}", nonempty=field == "abilities")
                for ability in rows:
                    validate_ability(ability, context)
        return record

    def notes(self, patch):
        payload = self.get("patchnotes", version=patch.version)
        if (payload.get("success") is not True
                or payload.get("patch_number") != patch.version
                or payload.get("patch_timestamp") != patch.timestamp):
            raise SyncError(f"{patch.version}: invalid patch notes or mismatched timestamp")
        sections = {
            key: objects_at(value, f"{patch.version}: {key}")
            for key, value in payload.items()
            if isinstance(value, list)
        }
        for key in ("general_notes", "items", "neutral_items", "heroes", "neutral_creeps"):
            if key in payload and key not in sections:
                raise SyncError(f"{patch.version}: invalid section {key}")
        if not any(sections.values()):
            raise SyncError(f"{patch.version}: Valve returned no patch notes")
        for rows in sections.values():
            validate_note_rows(rows, patch.version)
        return payload


def invalid_constant(value):
    raise ValueError(f"invalid JSON number {value}")
