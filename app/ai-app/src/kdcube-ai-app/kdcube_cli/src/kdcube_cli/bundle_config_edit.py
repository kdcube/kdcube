# SPDX-License-Identifier: MIT
"""Plan source-preserving edits to properties in an existing bundle entry."""
from __future__ import annotations

from copy import deepcopy
import difflib
from pathlib import Path

import yaml

from kdcube_cli import installer, secret_records
from kdcube_cli.descriptor_files import write_descriptor_text


def _mapping_entry(node, key):
    if not isinstance(node, yaml.MappingNode):
        raise ValueError("Expected a mapping in the bundle descriptor.")
    matches = [
        (name, value)
        for name, value in node.value
        if isinstance(name, yaml.ScalarNode) and name.value == key
    ]
    if len(matches) > 1:
        raise ValueError("Duplicate key in the bundle descriptor.")
    return matches[0] if matches else (None, None)


def _content_end(node):
    if isinstance(node, yaml.MappingNode) and node.value and not node.flow_style:
        return _content_end(node.value[-1][1])
    if isinstance(node, yaml.SequenceNode) and node.value and not node.flow_style:
        return _content_end(node.value[-1])
    return node.end_mark


def _inline_yaml(value):
    rendered = yaml.safe_dump(
        value, default_flow_style=True, sort_keys=False, allow_unicode=True, width=10**9,
        default_style='"' if isinstance(value, str) and "\n" in value else None,
    )
    return rendered.removesuffix("\n...\n").rstrip("\n")


def _same_yaml(left, right):
    return yaml.safe_dump(left, sort_keys=False) == yaml.safe_dump(right, sort_keys=False)


def _line_end(text, mark):
    if mark.column == 0:
        return mark.index
    newline = text.find("\n", mark.index)
    return newline + 1 if newline >= 0 else len(text)


def _mapping_changes(text, node, before, after, newline):
    """Return non-overlapping splices for a non-flow mapping."""
    edits = []
    for key in before:
        if key in after and _same_yaml(before[key], after[key]):
            continue
        name, value = _mapping_entry(node, key)
        if name is None:
            raise ValueError("An inherited YAML key cannot be edited in place.")
        end = _content_end(value)
        if key not in after:
            start = name.start_mark.index - name.start_mark.column
            if text[start:name.start_mark.index].strip():
                raise ValueError("Cannot remove a YAML key that shares its line with another entry.")
            edits.append((start, _line_end(text, end), ""))
        elif (
            isinstance(value, yaml.MappingNode)
            and not value.flow_style
            and isinstance(before[key], dict)
            and isinstance(after[key], dict)
            and after[key]
        ):
            edits.extend(_mapping_changes(text, value, before[key], after[key], newline))
        else:
            start = value.start_mark.index
            replacement = _inline_yaml(after[key])
            if value.start_mark.line > name.end_mark.line:
                # A block value starts on its own line. Keep any comment on
                # the key's line and indent the replacement below the key.
                start -= value.start_mark.column
                replacement = " " * (name.start_mark.column + 2) + replacement
            if end.column == 0:
                replacement += newline
            edits.append((start, end.index, replacement))

    additions = {key: value for key, value in after.items() if key not in before}
    if additions:
        end = _line_end(text, _content_end(node))
        column = node.value[0][0].start_mark.column
        inserted = "".join(
            " " * column + _inline_yaml(key) + ": " + _inline_yaml(value) + newline
            for key, value in additions.items()
        )
        if end and text[end - 1] != "\n":
            inserted = newline + inserted.rstrip("\r\n")
        edits.append((end, end, inserted))
    return edits


def parse_value(raw, *, structured):
    try:
        value = yaml.safe_load(raw)
    except yaml.YAMLError:
        return raw
    if isinstance(value, (bool, int, float, str)) or value is None:
        return value
    if structured and isinstance(value, (list, dict)):
        return value
    return raw


def plan_property_edit(path: Path, bundle_id, section, sets, deletes):
    """Return original and edited texts after validating every requested change."""
    original = path.read_bytes().decode("utf-8") if path.exists() else ""
    if not original and section != "secrets":
        raise ValueError("The bundle descriptor is empty.")
    data = yaml.safe_load(original) if original else {"bundles": {"version": "1", "items": []}}
    items = data["bundles"]["items"]
    matches = [item for item in items if isinstance(item, dict) and item.get("id") == bundle_id]
    if len(matches) > 1 or (not matches and section != "secrets"):
        raise ValueError(f"Expected one bundle entry for {bundle_id!r}.")
    if not matches and deletes:
        raise ValueError(f"Bundle {bundle_id!r} has no secret entry.")

    root = yaml.compose(original) if original else None
    item = matches[0] if matches else {"id": bundle_id}
    before = item.copy()
    # Reload the properties so in-memory mutations cannot affect the original
    # value used to locate the changed keys.
    properties = deepcopy(item.get(section))
    if not isinstance(properties, dict):
        properties = {}
    for key, raw in sets:
        installer._set_nested(properties, key.split("."), parse_value(raw, structured=section == "config"))
    for key in deletes:
        parts = key.split(".")
        current = properties
        for part in parts:
            if not isinstance(current, dict) or secret_records.is_record(current) or part not in current:
                raise ValueError(f"Key {key!r} not found in bundle {bundle_id!r}.")
            current = current[part]
        installer._delete_nested(properties, parts)
    item[section] = properties
    if matches and _same_yaml(before, item):
        return original, original

    newline = "\r\n" if "\r\n" in original else "\n"
    if root is None:
        items.append(item)
        return original, yaml.safe_dump(data, sort_keys=False)
    _, bundles_node = _mapping_entry(root, "bundles")
    _, items_node = _mapping_entry(bundles_node, "items")
    if not matches:
        items.append(item)
        if items_node.flow_style:
            edits = [(items_node.start_mark.index, items_node.end_mark.index, _inline_yaml(items))]
        else:
            end = _line_end(original, _content_end(items_node))
            prefix = "" if original[:end].endswith("\n") else newline
            edits = [(end, end, prefix + " " * items_node.start_mark.column + "- " + _inline_yaml(item) + newline)]
    else:
        item_node = items_node.value[next(index for index, value in enumerate(items) if value is item)]
        if item_node.flow_style:
            edits = [(item_node.start_mark.index, item_node.end_mark.index, _inline_yaml(item))]
        else:
            edits = _mapping_changes(original, item_node, before, item, newline)
    result = original
    for start, end, replacement in sorted(edits, reverse=True):
        result = result[:start] + replacement + result[end:]
    if not _same_yaml(yaml.safe_load(result), data):
        raise ValueError("This YAML layout cannot be edited without changing unrelated values.")
    return original, result


def apply_property_edits(config_dir, bundle_id, config_sets, config_deletes, secret_sets, secret_deletes, *, dry_run):
    pending = []
    for filename, section, sets, deletes in (
        ("bundles.yaml", "config", config_sets, config_deletes),
        ("bundles.secrets.yaml", "secrets", secret_sets, secret_deletes),
    ):
        if sets or deletes:
            path = config_dir / filename
            original, updated = plan_property_edit(path, bundle_id, section, sets, deletes)
            if original != updated:
                pending.append((path, original, updated))
    for path, original, updated in pending:
        if dry_run:
            print("".join(difflib.unified_diff(
                original.splitlines(keepends=True),
                updated.splitlines(keepends=True),
                fromfile=str(path),
                tofile=str(path),
            )), end="")
        else:
            write_descriptor_text(path, updated)
    return [path for path, _, _ in pending]
