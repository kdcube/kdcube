# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Which application may approve a waiting device for a person, and what of the device has to match.

The entries stand in Connection Hub's own settings (``connections.delegated_credentials.oauth.device_approvals``), never
in an application's ``delegated_catalog``, which that application can write itself. Everything here is pure: it reads
settings and compares, and an entry that can't be read is no entry.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping

DEVICE_APPROVALS_KEY = "device_approvals"
_COMPARE = ("", "sha256")


@dataclass(frozen=True)
class MatchedFact:
    """One thing the device says about itself. With ``equals`` the settings name the value, else the application does."""

    field: str
    compare: str = ""
    equals: str | None = None


@dataclass(frozen=True)
class DeviceApproval:
    application: str
    resource: str
    profile: str
    match: Mapping[str, MatchedFact]

    def asked(self) -> dict[str, MatchedFact]:
        """The facts an application has to name."""
        return {name: fact for name, fact in self.match.items() if fact.equals is None}


def _text(value: Any) -> str:
    return value if isinstance(value, str) and value and value == value.strip() else ""


def _fact(value: Any) -> MatchedFact | None:
    if not isinstance(value, Mapping) or set(value) - {"field", "compare", "equals"} or not _text(value.get("field")):
        return None
    if value.get("compare", "") not in _COMPARE or ("equals" in value and not _text(value["equals"])):
        return None
    return MatchedFact(field=value["field"], compare=value.get("compare", ""), equals=value.get("equals"))


def _entry(row: Mapping[str, Any]) -> DeviceApproval | None:
    match = row.get("match")
    if set(row) != {"application", "resource", "profile", "match"} or not isinstance(match, Mapping):
        return None
    facts = {name: _fact(value) for name, value in match.items() if _text(name)}
    if len(facts) != len(match) or None in facts.values() or not _text(row["profile"]):
        return None
    entry = DeviceApproval(application=row["application"], resource=row["resource"], profile=row["profile"], match=facts)
    return entry if entry.asked() else None   # something has to tell this device from another


def device_approval(settings: Any, *, application: str, resource: str) -> DeviceApproval | None:
    """The one entry for this application and resource. None: there is none, there are two, or it can't be read.

    ``settings`` is the ``oauth`` part of Connection Hub's own settings as they are now."""
    rows = settings.get(DEVICE_APPROVALS_KEY) if isinstance(settings, Mapping) else None
    if not isinstance(rows, (list, tuple)) or not application or not resource:
        return None
    if any(not isinstance(row, Mapping) for row in rows):
        return None
    found = [row for row in rows if row.get("application") == application and row.get("resource") == resource]
    return _entry(found[0]) if len(found) == 1 else None


def facts_named(entry: DeviceApproval, facts: Any) -> dict[str, str] | None:
    """The application's facts, when they are exactly those the entry asks for and none is empty."""
    if not isinstance(facts, Mapping) or set(facts) != set(entry.asked()) or any(not _text(one) for one in facts.values()):
        return None
    return dict(facts)


def _said(metadata: Mapping[str, Any], fact: MatchedFact) -> str:
    value: Any = metadata
    for part in fact.field.split("."):
        value = value.get(part) if isinstance(value, Mapping) else None
    if not isinstance(value, str):
        return ""
    if fact.compare == "sha256":
        value = value.strip().lower()
        return hashlib.sha256(value.encode("utf-8")).hexdigest() if value else ""
    return value


def device_matches(
    entry: DeviceApproval, *, facts: Mapping[str, str], limited_to: Any, metadata: Mapping[str, Any],
) -> bool:
    """Whether the device says of itself what the settings, the application and the person's permission expect.

    ``limited_to`` holds the facts the person's yes counts for, each with the ``field`` and ``compare`` it was asked
    with: they are compared also when the settings no longer name them. One that can't be read matches no device."""
    if not isinstance(limited_to, Mapping):
        return False
    for name, fact in entry.match.items():
        said = _said(metadata, fact)
        if not said or said != (facts.get(name) if fact.equals is None else fact.equals):
            return False
    for value in limited_to.values():
        fact = _fact({key: item for key, item in value.items() if key != "value"}) if isinstance(value, Mapping) else None
        if fact is None or fact.equals is not None or not _text(value.get("value")) or _said(metadata, fact) != value["value"]:
            return False
    return True


def approval_receipt_key(
    *, application: str, person: str, resource: str, profile: str, receipt_facts: Any, facts: Mapping[str, str],
    user_code: str, succession: Mapping[str, str] | None = None,
) -> str:
    """One digest for one decision. Each part is a list of its own, so two decisions never give the same one."""
    parts = [
        ["device_approval", application, person, resource, profile, user_code], [str(one) for one in receipt_facts],
        [[name, facts[name]] for name in sorted(facts)],
        [[name, succession[name]] for name in sorted(succession)] if succession else [],
    ]
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode("utf-8")).hexdigest()


__all__ = [
    "DEVICE_APPROVALS_KEY", "DeviceApproval", "MatchedFact", "approval_receipt_key", "device_approval",
    "device_matches", "facts_named",
]
