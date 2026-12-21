"""Render Valve records as searchable, UTF-8 text."""

import re
import unicodedata
from collections import defaultdict
from datetime import UTC, datetime
from html.parser import HTMLParser

from .upgrades import UPGRADE_TYPES, UpgradeStatus, classify_upgrade, description, related_values
from .values import PLACEHOLDER, resolve_effect

BLOCK_TAGS = {"br", "p", "div", "li", "ul", "ol", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6"}
HIDDEN_TAGS = {"script", "style"}
RESERVED_NAMES = {"con", "prn", "aux", "nul"} | {
    f"{prefix}{number}" for prefix in ("com", "lpt") for number in range(1, 10)
}
LABELS = {
    "id": "Valve ID", "name": "Valve internal name", "name_loc": "Name",
    "bio_loc": "Biography", "hype_loc": "Overview", "npe_desc_loc": "Play style",
    "desc_loc": "Description", "lore_loc": "Lore", "notes_loc": "Notes",
    "shard_loc": "Aghanim's Shard", "scepter_loc": "Aghanim's Scepter",
    "facets_loc": "Facet descriptions", "primary_attr": "Primary attribute (Valve code)",
    "attack_capability": "Attack capability (Valve code)", "role_levels": "Role levels (Valve order)",
    "str_base": "Base strength", "str_gain": "Strength gain",
    "agi_base": "Base agility", "agi_gain": "Agility gain",
    "int_base": "Base intelligence", "int_gain": "Intelligence gain",
    "attack_rate": "Base attack time", "item_neutral_tier": "Neutral item tier (detail feed code)",
    "neutral_item_tier": "Neutral item tier (catalog code)",
    "values_float": "Base values", "values_shard": "Shard values",
    "values_scepter": "Scepter values", "operation": "Operation (Valve code)",
    "info": "Details", "aghanims": "Aghanim's upgrade",
}


class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.fragments = []
        self.hidden = None

    def handle_starttag(self, tag, attrs):
        if tag in HIDDEN_TAGS:
            self.hidden = tag
        if self.hidden:
            return
        if tag in BLOCK_TAGS:
            self.fragments.append("\n")
        if tag == "li":
            self.fragments.append("- ")
        if tag in {"td", "th"}:
            self.fragments.append(" | ")
        if tag == "img":
            alt = dict(attrs).get("alt")
            if alt:
                self.fragments.append(alt)

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None
        if not self.hidden and tag in BLOCK_TAGS - {"br"}:
            self.fragments.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.fragments.append(data)


def plain_text(value):
    parser = PlainHTML()
    parser.feed(value)
    parser.close()
    return "\n".join(
        line for raw in "".join(parser.fragments).splitlines() if (line := " ".join(raw.split()))
    )


def scalar(value):
    if type(value) is bool:
        return "yes" if value else "no"
    if type(value) is float and value.is_integer():
        return str(int(value))
    return str(value)


def substitute(text, values, variant=None):
    def replace(match):
        key = (match["percent"] or match["localized"]).casefold()
        options = values.get(key, {})
        base = options.get("values_float", ())
        upgrade = options.get(variant, ())
        percent = "%" if match["suffix"] else ""
        if not base and not upgrade:
            original = match[0][:-2] if match["suffix"] else match[0]
            return f"{original}{percent} [value not published by Valve]"
        if upgrade and upgrade != base:
            label = LABELS[variant]
            shown = ", ".join(scalar(n) + percent for n in upgrade)
            if base:
                original = ", ".join(scalar(n) + percent for n in base)
                return f"[base: {original}; {label}: {shown}]"
            return f"[{label}: {shown}]"
        return " / ".join(scalar(n) + percent for n in (base or upgrade))

    return PLACEHOLDER.sub(replace, plain_text(text))


def value_map(record):
    return {row["name"].casefold(): row for row in record.get("special_values", [])}


def talent_maps(abilities):
    by_talent = defaultdict(lambda: defaultdict(set))
    for ability in abilities:
        for value in ability["special_values"]:
            for bonus in value.get("bonuses", []):
                name, amount = bonus.get("name"), bonus.get("value")
                if isinstance(name, str) and type(amount) in (int, float):
                    by_talent[name]["bonus_" + value["name"].casefold()].add(amount)
    return {
        talent: {key: {"values_float": tuple(amounts)} for key, amounts in keys.items()
                 if len(amounts) == 1}
        for talent, keys in by_talent.items()
    }


def label(key):
    return LABELS.get(key, key.removesuffix("_loc").replace("_", " ").capitalize())


def add_field(lines, name, value, *, indent="", values=None, variant=None):
    """Render populated fields without losing zero, false, or nested metadata."""
    if value is None or value == "" or value == [] or value == {}:
        return
    if isinstance(value, dict):
        lines.append(f"{indent}{name}:")
        for key, member in value.items():
            add_field(lines, label(key), member, indent=indent + "  ")
    elif isinstance(value, list) and any(isinstance(member, (dict, list)) for member in value):
        lines.append(f"{indent}{name}:")
        for i, member in enumerate(value, 1):
            add_field(lines, str(i), member, indent=indent + "  ")
    else:
        if isinstance(value, list):
            options = [
                substitute(member, values, variant) if values is not None and isinstance(member, str)
                else plain_text(member) if isinstance(member, str) else scalar(member)
                for member in value
            ]
            # Keep the order of arrays, including explicitly empty positions.
            text = " / ".join(option if option else '""' for option in options)
        elif isinstance(value, str):
            text = substitute(value, values, variant) if values is not None else plain_text(value)
        else:
            text = scalar(value)
        if text:
            lines.extend([f"{indent}{name}: {text.splitlines()[0]}",
                          *(f"{indent}  {part}" for part in text.splitlines()[1:])])


def display_name(record):
    return plain_text(record["name_loc"]) or record["name"]


def header(title, patch, sources):
    return [title, "=" * len(title), f"Snapshot patch: {patch}",
            *(f"Source: {url}" for url in sources), ""]


def upgrade_effect(record, key, status):
    return resolve_effect(record, key, plain_text(description(record, key, status)))


def record_lines(lines, record, extra_values=None, *, item=False):
    values = {**(extra_values or {}), **value_map(record)}
    lines.append(f"### {substitute(record['name_loc'], values) or record['name']}")
    hidden = {"name_loc", "special_values"}
    unconfirmed = {}
    effects = {}
    if not item:
        for kind in UPGRADE_TYPES:
            status = classify_upgrade(record, kind)
            if status.confirmed:
                field = f"{kind}_loc"
                if status is UpgradeStatus.GRANTED and not (record.get(field) or "").strip():
                    field = "desc_loc"
                effects[field] = upgrade_effect(record, kind, status)
            else:
                hidden.add(f"{kind}_loc")
                unconfirmed[f"values_{kind}"] = f"Related {kind.title()} values (unconfirmed direct upgrade)"
        hidden.update(key for key in record if key.startswith("item_"))
    for key, value in record.items():
        if key in effects:
            parts = effects[key].lines()
            if parts:
                lines.append(f"{label(key)}: {parts[0]}")
                lines.extend(f"  {part}" for part in parts[1:])
        elif key not in hidden:
            variant = {"shard_loc": "values_shard", "scepter_loc": "values_scepter"}.get(key)
            add_field(lines, label(key), value, values=values, variant=variant)
    if record.get("special_values"):
        lines.append("Special values (level order as published):")
        for row in record["special_values"]:
            heading = plain_text(row.get("heading_loc") or "").rstrip(":")
            title = f"{heading} [{row['name']}]" if heading else row["name"]
            lines.append(f"  {title}")
            for key, value in row.items():
                if key not in {"name", "heading_loc"}:
                    add_field(lines, unconfirmed.get(key, label(key)), value, indent="    ")
    lines.append("")


NO_UPGRADE = "No confirmed upgrade was identified in the Valve feed."


def upgrade_name(ability):
    return " ".join(display_name(ability).splitlines())


def upgrade_summary(lines, abilities):
    lines.extend(["## Verified Aghanim's upgrades", ""])
    warnings = []
    for key in UPGRADE_TYPES:
        title = key.title()
        lines.extend([f"### Aghanim's {title}", ""])
        confirmed = []
        for ability in abilities:
            status = classify_upgrade(ability, key)
            name = upgrade_name(ability)
            text = description(ability, key, status)
            if status.confirmed:
                confirmed.append((ability, name, status))
            elif status is UpgradeStatus.CONFLICT:
                warnings.append(f"- {name}: Unconfirmed {title} description excluded. "
                                "Both Valve upgrade flags are false.")
            elif status is UpgradeStatus.RELATED_VALUES:
                warnings.append(f"- {name}: Related {title} values may refer to another ability.")
            elif status is UpgradeStatus.UNKNOWN and (text or related_values(ability, key)):
                warnings.append(f"- {name}: Missing or invalid {title} flags. Direct upgrade unconfirmed.")

        if not confirmed:
            lines.extend([NO_UPGRADE, ""])
            continue
        for group in (UpgradeStatus.UPGRADED, UpgradeStatus.GRANTED):
            lines.append(f"{group.value.title()} abilities:")
            names = [f"- {name}" for _, name, status in confirmed if status is group]
            lines.extend(names or ["- None"])
            lines.append("")
        for ability, name, status in confirmed:
            lines.append(f"Effect — {name}:")
            effect = upgrade_effect(ability, key, status)
            if effect.text:
                lines.extend(effect.lines())
            else:
                lines.extend(["Upgrade confirmed by Valve flags.", "Description unavailable in the source."])
            lines.append("")
    if warnings:
        lines.extend(["## Data quality warnings", "", *warnings, ""])


def hero_lines(record, patch, sources):
    lines = header(display_name(record), patch, sources)
    abilities = record["abilities"]
    facet_abilities = record.get("facet_abilities", [])
    linked_values = talent_maps(abilities + facet_abilities)
    upgrade_summary(lines, abilities + facet_abilities)
    lines.append("## Hero attributes")
    for key, value in record.items():
        if key not in {"name_loc", "abilities", "talents", "facet_abilities"}:
            add_field(lines, label(key), value)
    lines.append("")
    innate = [a for a in abilities if a.get("ability_is_innate")]
    ordinary = [a for a in abilities if not a.get("ability_is_innate")]
    sections = [
        ("Abilities", ordinary), ("Innate", innate), ("Talents (Valve order)", record["talents"]),
        ("Facet abilities", facet_abilities),
    ]
    for title, entries in sections:
        lines.append(f"## {title}")
        if not entries:
            lines.extend(["Valve did not list entries for this section.", ""])
        for ability in entries:
            record_lines(lines, ability, linked_values.get(ability["name"]))
    return lines


def item_lines(entry, record, patch, sources):
    lines = header(display_name(record), patch, sources)
    tier = entry.get("neutral_item_tier")
    if type(tier) is int and tier >= 0:
        lines.append("Catalog category: Neutral item")
    record_lines(lines, record, item=True)
    lines.append("## Catalog details")
    for key, value in entry.items():
        if key not in {"id", "name", "name_loc"}:
            add_field(lines, label(key), value)
    return lines


def patch_note(lines, note, indent):
    if isinstance(note.get("note"), str):
        extra = note.get("indent_level", 1)
        padding = indent + "  " * (min(extra, 12) - 1 if type(extra) is int and extra > 0 else 0)
        message = plain_text(note["note"])
        if message:
            first, *rest = message.splitlines()
            prefix = "" if note.get("hide_dot") else "- "
            lines.extend([padding + prefix + first, *(padding + "  " + line for line in rest)])
        for key, value in note.items():
            if key not in {"note", "indent_level", "hide_dot", "postfix_lines"}:
                add_field(lines, label(key), value, indent=padding + "  ")
        return
    for key, value in note.items():
        if key not in {"indent_level", "hide_dot", "postfix_lines"}:
            add_field(lines, label(key), value, indent=indent)


def patch_group(lines, group, names, indent=""):
    if "note" in group:
        patch_note(lines, group, indent)
        return
    title = group.get("title") or group.get("localized_name")
    ids = {"hero_id": "heroes", "ability_id": "abilities"}
    if isinstance(title, str) and plain_text(title):
        lines.append(f"{indent}{plain_text(title)}")
    for id_key, category in ids.items():
        if id_key in group:
            number = group[id_key]
            name = names[category].get(number) if type(number) is int else None
            lines.append(f"{indent}{name or label(id_key)} [Valve {label(id_key).lower()} {number}]")
    for key, value in group.items():
        if key in {*ids, "title", "localized_name", "postfix_lines", "is_general_note"}:
            continue
        if isinstance(value, list) and value and all(isinstance(row, dict) for row in value):
            if key != "generic":
                lines.append(f"{indent}  {label(key)}:")
            for child in value:
                patch_group(lines, child, names, indent + "  ")
        else:
            add_field(lines, label(key), value, indent=indent + "  ")


def patch_lines(payload, latest, source, names, *, mechanics=False):
    version = payload["patch_number"]
    title = f"{'General mechanics changes' if mechanics else 'Patch notes'} — {version}"
    lines = header(title, latest, [source])
    released = datetime.fromtimestamp(payload["patch_timestamp"], UTC).isoformat()
    lines.extend([f"Valve release timestamp (UTC): {released}", ""])
    if mechanics:
        lines.extend([
            "This file covers Valve's general patch notes. The public feeds do not provide",
            "a complete specification of game mechanics or interactions.",
            "Rules and values omitted by Valve remain unspecified here.", "",
        ])
        sections = {"general_notes": payload.get("general_notes", [])}
    else:
        sections = {key: value for key, value in payload.items()
                    if key not in {"patch_number", "patch_name", "patch_timestamp", "success"}}
    for section, groups in sections.items():
        lines.append(f"## {label(section)}")
        if not groups and mechanics:
            lines.append("Valve did not publish general notes for this patch.")
        elif isinstance(groups, list):
            for group in groups:
                patch_group(lines, group, names)
                lines.append("")
        else:
            add_field(lines, label(section), groups)
        lines.append("")
    return lines


def file_name(record, used):
    name = display_name(record)
    if not record["name_loc"].strip():
        name = name.removeprefix("item_").removeprefix("npc_dota_hero_")
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower().replace("'", "")).strip("-")[:100]
    slug = slug or f"valve-{record['id']}"
    candidate = slug
    while candidate in used or candidate in RESERVED_NAMES:
        candidate = f"{candidate}-{record['id']}"
    used.add(candidate)
    return candidate + ".txt"
