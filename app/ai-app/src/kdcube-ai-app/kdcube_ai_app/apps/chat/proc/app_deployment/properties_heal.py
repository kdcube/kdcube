# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A served page whose app's properties changed asks, once, for the app to be prepared again.

A deployed widget is served only while the properties it was deployed with are still the live
ones (``application_properties_mismatch`` otherwise), because the served page's visibility (the
app's enabled flag, its roles, each widget's sign-in policy) is computed from them. A properties
write through the SDK or the bundle store publishes ``bundles.props.update``, and every processor
then prepares the app again and writes a new manifest. A write that tells nobody (a descriptor
file edited in place, without ``kdcube bundle config apply`` or a reload) left the page refused
until someone reloaded the app.

Here the page publishes that update itself. One request claims the properties it saw, in the
shared Redis, so that any number of page loads on any number of processes and machines start one
preparation per app and set of properties, and again at most once per ``CLAIM_SECONDS`` while
that preparation has not yet written its manifest. Until then the version that serves answers the
page, by the live properties; an app that loads from a folder keeps answering the retryable 503.
"""

from __future__ import annotations

import logging
from typing import Any

import kdcube_ai_app.infra.namespaces as namespaces
from kdcube_ai_app.infra.plugin.bundle_store import publish_props_update

LOGGER = logging.getLogger(__name__)

CLAIM_SECONDS = 60
SOURCE = "widget_serving.application_properties_mismatch"


def properties_heal_key(*, tenant: str, project: str, bundle_id: str, props_fingerprint: str) -> str:
    return namespaces.CONFIG.BUNDLES.PROPS_HEAL_CLAIM_FMT.format(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        props_fingerprint=props_fingerprint,
    )


async def request_properties_reprepare(
    redis: Any,
    *,
    tenant: str,
    project: str,
    bundle_id: str,
    props_fingerprint: str,
) -> bool:
    """Publish one properties update for these live properties; True when this call published it.

    Never raises: the caller's answer (a retryable 503) does not depend on it.
    """
    key = properties_heal_key(
        tenant=tenant,
        project=project,
        bundle_id=bundle_id,
        props_fingerprint=props_fingerprint,
    )
    try:
        claimed = await redis.set(key, "1", nx=True, ex=CLAIM_SECONDS)
    except Exception:  # noqa: BLE001 - no shared state, no heal; the page stays refused as before
        LOGGER.warning("Widget properties heal: claim failed: bundle=%s", bundle_id, exc_info=True)
        return False
    if not claimed:
        return False
    try:
        await publish_props_update(
            redis,
            bundle_id=bundle_id,
            tenant=tenant,
            project=project,
            source=SOURCE,
        )
    except Exception:  # noqa: BLE001 - the claim expires, and a later page load tries again
        LOGGER.warning("Widget properties heal: publish failed: bundle=%s", bundle_id, exc_info=True)
        return False
    LOGGER.info(
        "Widget properties heal: asked for a new preparation: tenant=%s project=%s bundle=%s props=%s",
        tenant,
        project,
        bundle_id,
        props_fingerprint[:12],
    )
    return True
