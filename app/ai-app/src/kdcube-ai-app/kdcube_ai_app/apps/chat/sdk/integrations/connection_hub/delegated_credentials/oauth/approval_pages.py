# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Which application shows a person the requests for its own resource, on a page of its own.

The entries stand in Connection Hub's own settings (``connections.delegated_credentials.oauth.approval_pages``), never in
an application's ``delegated_catalog``, which that application can write itself. Such a page only shows and asks: it
reads the waiting request and hands over the person's answer by the same two calls as Connection Hub's page, in the
person's browser, and Connection Hub decides what is granted. It is for one resource; a request or a Card with more
belongs on Connection Hub's page. Everything here is pure, and an entry that can't be read is no entry.
"""

from __future__ import annotations

from typing import Any, Mapping
from urllib.parse import urlsplit

APPROVAL_PAGES_KEY = "approval_pages"
# In a waiting request: the one resource whose application's page the person was sent to.
APPROVAL_PAGE_FOR = "approval_page_for"
_MAX_PAGE = 512


def is_page_path(value: Any) -> bool:
    """A plain path on this deployment's own address: nothing in it can lead to another host or be read two ways."""
    return (isinstance(value, str) and 1 < len(value) <= _MAX_PAGE and value[0] == "/" and value.isascii()
            and value.isprintable() and "//" not in value and not set(value) & set("\\?#% ")
            and not {".", ".."} & set(value.split("/")))


def approval_page(settings: Any, *, resource: str) -> str:
    """The path of the page for this resource. Empty: there is none, there are two, or it can't be read.

    ``settings`` is the ``oauth`` part of Connection Hub's own settings as they are now."""
    rows = settings.get(APPROVAL_PAGES_KEY) if isinstance(settings, Mapping) else None
    if not isinstance(rows, (list, tuple)) or not resource or any(not isinstance(row, Mapping) for row in rows):
        return ""
    found = [row for row in rows if row.get("resource") == resource]
    if len(found) != 1 or set(found[0]) != {"resource", "page"} or not is_page_path(found[0]["page"]):
        return ""
    return found[0]["page"]


def page_address(public_base: str, page: str) -> str:
    """The page on the deployment's public address, which comes from the settings and never from the request."""
    base = urlsplit(public_base or "")
    if base.scheme not in {"https", "http"} or not base.netloc or not is_page_path(page):
        return ""
    return f"{base.scheme}://{base.netloc}{page}"


def only_resource(*, resource_grants: Any = None, resource_operations: Any = None, named_service_operations: Any = None,
                  account_scope: Any = None) -> str:
    """The one resource a selection is about. Empty when it is about none, about several, or can't be read."""
    parts = [part for part in (resource_grants, resource_operations, named_service_operations) if part]
    if account_scope or any(not isinstance(part, Mapping) for part in parts):
        return ""
    names = {str(name) for part in parts for name, held in part.items() if held}
    return names.pop() if len(names) == 1 and "*" not in names else ""


def beyond(
    resource: str, *, resource_grants: Any = None, resource_operations: Any = None, invocation_policies: Any = None,
    named_service_operations: Any = None, account_scope: Any = None,
) -> bool:
    """Whether a selection holds anything outside this one resource. What can't be read counts as more."""
    for part in (resource_grants, resource_operations, invocation_policies, named_service_operations):
        if part and (not isinstance(part, Mapping) or any(name != resource and held for name, held in part.items())):
            return True
    return bool(account_scope)


__all__ = ["APPROVAL_PAGES_KEY", "APPROVAL_PAGE_FOR", "approval_page", "beyond", "is_page_path", "only_resource", "page_address"]
