"""Read upgrade sections from staged TXT independently of the hero formatter."""

from .render import NO_UPGRADE, substitute, upgrade_name, value_map
from .upgrades import UpgradeStatus


def section(lines, title):
    if lines.count(title) != 1:
        return []
    start = lines.index(title) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
    return lines[start:end]


def cards(lines, hero):
    for title, abilities in (
        ("Abilities", [a for a in hero["abilities"] if not a.get("ability_is_innate")]),
        ("Innate", [a for a in hero["abilities"] if a.get("ability_is_innate")]),
        ("Facet abilities", hero.get("facet_abilities", [])),
    ):
        blocks = []
        for line in section(lines, f"## {title}"):
            if line.startswith("### "):
                blocks.append([line])
            elif blocks:
                blocks[-1].append(line)
        for index, ability in enumerate(abilities):
            block = blocks[index] if len(blocks) == len(abilities) else []
            yield ability, block


def field_values(block, label):
    result = []
    for index, line in enumerate(block):
        if line.startswith(label + ":"):
            value = [line.removeprefix(label + ":").lstrip()]
            for extra in block[index + 1:]:
                if not extra.startswith("  "):
                    break
                value.append(extra[2:])
            result.append(value)
    return result


def mismatch(lines, hero, key, effects):
    """Return the first fault in this variant, retaining order even for equal names."""
    entries = list(effects.values())
    verified = [(a, status, effect) for a, status, effect in entries if status.confirmed]
    first = (verified or entries)[0][0]
    headings = ["## Verified Aghanim's upgrades", "### Aghanim's Scepter",
                "### Aghanim's Shard", "## Hero attributes"]
    if ([line for line in lines if line in headings] != headings
            or f"## Aghanim's {key.title()}" in lines):
        return first, "Missing, duplicate or out-of-order upgrade section"
    summary = section(lines, "## Verified Aghanim's upgrades")
    if headings[1] not in summary or headings[2] not in summary:
        return first, "Upgrade headings outside the verified section"
    start = summary.index(f"### Aghanim's {key.title()}") + 1
    end = summary.index(headings[2]) if key == "scepter" else len(summary)
    body = [line for line in summary[start:end] if line]
    if not verified:
        if body != [NO_UPGRADE]:
            return first, "Unexpected direct upgrade"
    else:
        for status in (UpgradeStatus.UPGRADED, UpgradeStatus.GRANTED):
            group = [a for a, kind, _ in verified if kind is status]
            if not body or body.pop(0) != f"{status.value.title()} abilities:":
                return first, "Missing ability list"
            for ability in group or [None]:
                name = upgrade_name(ability) if ability else "None"
                if not body or body.pop(0) != f"- {name}":
                    return ability or first, "Incorrect ability list"
        for ability, _, effect in verified:
            expected = effect.lines() if effect.text else [
                "Upgrade confirmed by Valve flags.", "Description unavailable in the source.",
            ]
            if not body or body.pop(0) != f"Effect — {upgrade_name(ability)}:":
                return ability, "Missing or incorrect effect heading"
            if body[:len(expected)] != expected:
                return ability, "Missing or incorrect effect text or numerical result"
            del body[:len(expected)]
        if body:
            return verified[-1][0], "Unexpected effect content"

    for ability, block in cards(lines, hero):
        title = substitute(ability["name_loc"], value_map(ability)) or ability["name"]
        if (not block or block[0] != "### " + title.splitlines()[0]
                or f"Valve internal name: {ability['name']}" not in block):
            return ability, "Missing or misplaced ability card"
        _, status, effect = effects[id(ability)]
        actual = field_values(block, f"Aghanim's {key.title()}")
        fallback = status is UpgradeStatus.GRANTED and not (ability.get(f"{key}_loc") or "").strip()
        expected = [effect.lines()] if effect and effect.lines() else []
        if actual != ([] if fallback else expected):
            return ability, "Unexpected, missing or incorrect card upgrade"
        if fallback and field_values(block, "Description") != expected:
            return ability, "Incorrect granted ability description"
    return None
