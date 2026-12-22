"""Evidence for direct Aghanim upgrades in Valve ability records."""

from enum import Enum

UPGRADE_TYPES = ("scepter", "shard")


class UpgradeStatus(Enum):
    GRANTED = "granted"
    UPGRADED = "upgraded"
    CONFLICT = "conflict"
    RELATED_VALUES = "related_values"
    NONE = "none"
    UNKNOWN = "unknown"

    @property
    def confirmed(self):
        return self in (UpgradeStatus.GRANTED, UpgradeStatus.UPGRADED)


def flag_names(key):
    return f"ability_has_{key}", f"ability_is_granted_by_{key}"


def description_field(ability, key, status):
    field = f"{key}_loc"
    text = ability.get(field)
    if status is UpgradeStatus.GRANTED and not (isinstance(text, str) and text.strip()):
        return "desc_loc"
    return field


def description(ability, key, status):
    text = ability.get(description_field(ability, key, status))
    return text if isinstance(text, str) and text.strip() else ""


def related_values(ability, key):
    field = f"values_{key}"
    return [row for row in ability.get("special_values", [])
            if isinstance(row.get(field), list) and row[field]
            and all(type(n) in (int, float) for n in row[field])]


def classify_upgrade(ability: dict, upgrade_type: str) -> UpgradeStatus:
    if upgrade_type not in UPGRADE_TYPES:
        raise ValueError(f"Unsupported upgrade type: {upgrade_type}")
    has, granted = flag_names(upgrade_type)
    # Valve publishes JSON booleans. Equality would also accept 1 and 0.
    if ability.get(granted) is True:
        return UpgradeStatus.GRANTED
    if ability.get(has) is True:
        return UpgradeStatus.UPGRADED
    if ability.get(has) is not False or ability.get(granted) is not False:
        return UpgradeStatus.UNKNOWN
    text = ability.get(f"{upgrade_type}_loc")
    if isinstance(text, str) and text.strip():
        return UpgradeStatus.CONFLICT
    if related_values(ability, upgrade_type):
        return UpgradeStatus.RELATED_VALUES
    return UpgradeStatus.NONE
