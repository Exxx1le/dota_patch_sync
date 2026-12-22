"""Resolve one confirmed upgrade against its own Valve special values."""

import re
from dataclasses import dataclass
from decimal import Decimal

PLACEHOLDER = re.compile(
    r"%(?P<percent>[a-z0-9_]+)%(?P<suffix>%%)?|\{s:(?P<localized>[a-z0-9_]+)\}",
    re.IGNORECASE | re.ASCII,
)
# No inference from talent operation codes or the sign of a value.
CHANGE = re.compile(
    r"\b(?:lowers?|reduces?|decreases?|increases?|raises?|boosts?|extends?|shortens?|sets?|changes?)\b"
    r"(?P<target>[^.!?;]*?)\s+(?:by|to)\s*[+−-]?\s*$", re.I,
)
PASSIVE_CHANGE = re.compile(
    r"(?P<target>[^.!?;]+?)\s+(?:is\s+)?(?:lowered|reduced|decreased|increased|raised|set)"
    r"\s+(?:by|to)\s*[+−-]?\s*$", re.I,
)
CONDITIONAL = re.compile(
    r"\b(?:per|(?:for|with)\s+(?:each|every)|each time|if|when(?:ever)?|while|unless|upon|"
    r"only|after|before|on (?:hit|kill)|as long as|depending on|based on|scales? with|"
    r"multiplied by|up to|provided that)\b", re.I,
)
STATEMENT_END = re.compile(r"[!?;]|\.(?!\d)")
SECONDS_UNIT = re.compile(r"\s*(?:s|seconds?)\b(?!\s*%)", re.I)
SECONDS = re.compile(
    r"\b(lowers|reduces|decreases|increases|raises|sets)\s+(?:the\s+)?"
    r"(cooldown|duration)\s+(by|to)\s*$", re.I,
)


def number(value):
    text = format(Decimal(str(value)), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def series(numbers, suffix="", separator=" / "):
    return separator.join(number(n) + suffix for n in numbers)


@dataclass
class Parameter:
    name: str
    source: str
    base: list
    modifier: list
    operation: str = "unknown"
    evidence: str = ""
    final: list | None = None
    reason: str = "No explicit operation with matching units"

    def calculate(self, evidence):
        if not evidence:
            return
        if len({op for op, _ in evidence}) != 1:
            self.reason = "Conflicting operation evidence"
            return
        operation, self.evidence = min(evidence)
        if not self.base or len(self.modifier) not in (1, len(self.base)):
            self.reason = "Missing base or incompatible level counts"
            return
        if any(n < 0 for n in self.modifier):
            self.reason = "Unclear sign"
            return
        changes = self.modifier * len(self.base) if len(self.modifier) == 1 else self.modifier
        self.operation = operation
        self.reason = ""
        self.final = []
        for original, change in zip(self.base, changes, strict=True):
            base, delta = Decimal(str(original)), Decimal(str(change))
            result = {"add": base + delta, "subtract": base - delta, "replace": delta}[operation]
            self.final.append(number(result))

    def line(self):
        if self.final is None:
            base = series(self.base) or "unavailable"
            return (f"{self.name} | Base: {base} | {self.source}: {series(self.modifier)}"
                    f" | Final value: unknown ({self.reason})")
        sign = {"add": "+", "subtract": "-", "replace": "to "}[self.operation]
        change = " / ".join(sign + number(n) for n in self.modifier)
        label = "Cooldown" if self.name.casefold() == "abilitycooldown" else "Duration"
        return (f"{label} | Base: {series(self.base)} s | Change: {change} s"
                f" | Final: {' / '.join(self.final)} s")


@dataclass
class Effect:
    text: str
    tokens: list
    parameters: list

    def lines(self):
        if not self.text:
            return []
        return self.text.splitlines() + [param.line() for param in self.parameters]


def needs_modifier(prefix, name):
    """An exact reference to the affected stat is not an independent bonus tooltip."""
    phrase = CHANGE.search(prefix) or PASSIVE_CHANGE.search(prefix)
    if not phrase:
        return False
    # Match whole words, allowing e.g. "cast range" for AbilityCastRange.
    words = re.findall(r"[a-z0-9]+", phrase["target"].casefold())
    metric = name.replace("_", "").removeprefix("ability")
    return any("".join(words[i:]) == metric for i in range(len(words)))


def conditional(text, match):
    # Restrict the check to this statement. A later "If ..." may describe a different effect.
    before = STATEMENT_END.split(text[:match.start()])[-1]
    after = STATEMENT_END.split(text[match.end():], maxsplit=1)[0]
    return CONDITIONAL.search(before) or CONDITIONAL.search(after)


def seconds_rule(text, match, name, units):
    phrase = SECONDS.search(text[:match.start()])
    if not phrase or not units:
        return None
    verb, metric, preposition = (part.casefold() for part in phrase.groups())
    if name != {"cooldown": "abilitycooldown", "duration": "duration"}[metric]:
        return None
    if preposition == "to":
        operation = "replace"
    elif verb == "sets":
        return None
    else:
        operation = "add" if verb in {"increases", "raises"} else "subtract"
    return operation, text[phrase.start():match.end() + units.end()]


def resolve_effect(ability, key, text):
    variant = f"values_{key}"
    rows = {}
    parameters = []
    evidence = {}
    blocked = {}
    for row in ability["special_values"]:
        name = row["name"].casefold()
        rows.setdefault(name, []).append(row)
        if row.get(variant):
            parameters.append(Parameter(row["name"], variant, row["values_float"], row[variant]))
            evidence[name] = set()

    tokens = []

    def replace(match):
        field = (match["percent"] or match["localized"]).casefold()
        fallback = field not in rows and field.startswith("bonus_")
        name = field.removeprefix("bonus_") if fallback else field
        candidates = rows.get(name, [])
        token = {"token": match[0], "parameter": name, "method": "bonus_fallback" if fallback else "exact",
                 "status": "resolved", "reason": ""}
        tokens.append(token)

        def unknown(reason, status="unresolved"):
            token.update(status=status, reason=reason)
            return f"{match[0]} [{status}]"

        if not candidates:
            return unknown("No matching parameter in this ability")
        if len(candidates) > 1:
            return unknown("Multiple matching parameters", "ambiguous")
        row = candidates[0]
        token["parameter"] = row["name"]
        base, upgrade = row["values_float"], row.get(variant, [])
        percent = "%" if match["suffix"] else ""
        suffix = text[match.end():]
        seconds = None if percent else SECONDS_UNIT.match(suffix)
        rule = seconds_rule(text, match, name, seconds)
        modifier = needs_modifier(text[:match.start()], name)
        # Detect a requested change independently of whether we know its units.
        if not upgrade and (fallback or not base or modifier or rule):
            return unknown(f"Missing {variant} for the requested change")
        if seconds and row.get("is_percentage") is True:
            blocked[name] = "Unit conflict: is_percentage is true but the description specifies seconds"
            return unknown(blocked[name], "ambiguous")
        if modifier and row.get("is_percentage") is False and (percent or re.match(r"\s*%", suffix)):
            blocked[name] = "Unit conflict: is_percentage is false but the description specifies percent"
            return unknown(blocked[name], "ambiguous")
        if rule and conditional(text, match):
            blocked[name] = "Conditional modifier or unknown multiplier"
        if rule and upgrade and any(n < 0 for n in upgrade):
            return unknown("Negative modifier with direction already specified", "ambiguous")
        if upgrade and rule:
            evidence[name].add(rule)
        if upgrade and base == upgrade and not fallback and not rule:
            return unknown("Identical base and upgrade do not establish a final value", "ambiguous")
        if text[:match.start()].rstrip().endswith(("-", "−")) and any(n < 0 for n in (upgrade or base)):
            return unknown("Unclear sign", "ambiguous")
        token["source"] = variant if upgrade else "values_float"
        if upgrade and base and not fallback and not rule:
            return (f"[base: {series(base, percent, ', ')}; {key.title()} values: "
                    f"{series(upgrade, percent)}]")
        return series(upgrade or base, percent)

    effect = PLACEHOLDER.sub(replace, text)
    for param in parameters:
        name = param.name.casefold()
        if name in blocked:
            param.reason = blocked[name]
        else:
            param.calculate(evidence[name])
    return Effect(effect, tokens, parameters)
