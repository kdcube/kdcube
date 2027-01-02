# SPDX-License-Identifier: MIT

"""The admission and administration contracts on isolated PostgreSQL schemas."""

from __future__ import annotations

import asyncio
import time

import pytest
import pytest_asyncio

from connection_hub.delegated_credentials.authority_cutover import (
    AuthorityCutoverReceipt,
    PostgresAuthorityCutoverStore,
)
from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.bundle import first_sign_in_admin as admin
from kdcube_ai_app.auth.bundle.first_sign_in import FirstSignIn
from kdcube_ai_app.auth.bundle.first_sign_in_store import FirstSignInStore
from kdcube_ai_app.auth.bundle.login_lane import (
    PlatformSessionBackend,
    bundle_login_config,
    platform_principal_resolver,
)
from kdcube_ai_app.auth.bundle.session_schema import TABLE_SESSIONS
from kdcube_ai_app.auth.bundle.sessions import BundleSessionAuthority, BundleSessionError
from kdcube_ai_app.auth.session_authority_runtime import (
    KDCUBE_BUNDLE_SESSION_AUTHORITY_FAMILIES,
    prepare_configured_session_authority,
    reset_session_authority_runtime_for_tests,
)
from kdcube_ai_app.auth.tests.test_bound_session_issuance_store import store
from kdcube_ai_app.auth.tests.test_bundle_sessions import FakeRedis
from kdcube_ai_app.auth.tests.test_login_lane import _platform_auth
from kdcube_ai_app.auth.tests.test_mixed_session_authority import _settings
from kdcube_ai_app.auth.tests.test_platform_principal import _identity


ACTOR = "administrator@example.test"


@pytest_asyncio.fixture
async def signup_list(store):
    result = FirstSignInStore(pool=store._pool, tenant=store.tenant, project=store.project)
    await result.ensure_schema()
    return result


async def admit(signup_list, subject, email, *, verified=True):
    return await signup_list.admit(
        subject=subject, email=email, email_verified=verified, known_here=False,
    )


@pytest.mark.asyncio
async def test_second_verified_account_shares_an_occupied_place_at_capacity(signup_list):
    await signup_list.seed(FirstSignIn(known_only=True, places=50))
    for index in range(50):
        decision = await admit(signup_list, f"provider:visitor-{index}", f"visitor-{index}@example.test")
        assert decision.admitted_by == "place"

    assert (await signup_list.read_state())["taken"] == 50
    same_address = "visitor-0@example.test"
    assert (await admit(signup_list, "second:verified", same_address.upper())).admitted
    assert (await signup_list.read_state())["taken"] == 50
    assert (await admit(signup_list, "third:unverified", same_address, verified=False)).reason == "email_not_confirmed"
    assert (await admit(signup_list, "second:other", "other@example.test")).reason == "no_place_left"


@pytest.mark.asyncio
async def test_seed_keeps_an_earlier_removal_and_admin_capacity_needs_the_seed(signup_list):
    assert await admin.set_places(signup_list, ACTOR, places=99) == {"error": "unavailable"}
    unseeded = await signup_list.read_state()
    assert unseeded["places"] is None and unseeded["log"] == []

    removed = "removed@example.test"
    await signup_list.take_off(address=removed, subject=None, subjects=[], actor=ACTOR)
    await signup_list.seed(FirstSignIn(
        known_only=True, places=4, addresses=frozenset({removed, "invited@example.test"}),
    ))
    snapshot = await signup_list.read_state()
    assert snapshot["places"] == 4
    assert {row["address"]: row["state"] for row in snapshot["addresses"]} == {
        "invited@example.test": "listed",
        removed: "kept_out",
    }
    assert (await admit(signup_list, "provider:removed", removed)).reason == "taken_off"


@pytest.mark.asyncio
@pytest.mark.parametrize("old_address", [None, "old@example.test"], ids=["no-list-row", "different-list-address"])
async def test_removal_of_an_existing_account_ends_sessions_and_relisting_restores_it(store, signup_list, old_address):
    await signup_list.seed(FirstSignIn(known_only=True, places=1))
    address = "current@example.test"
    subject = "provider:existing"
    authority = BundleSessionAuthority(
        tenant=store.tenant, project=store.project, authority_store=store, redis=FakeRedis(),
        secret="test-session-secret",
    )
    await authority.register_user(
        sub=subject, username="existing", email=address, provider="provider", provider_subject="existing",
    )
    if old_address is not None:
        assert (await admit(signup_list, subject, old_address)).admitted_by == "place"
    session = await authority.login(sub=subject, ttl_seconds=300)

    async def end_sessions(accounts, **_more):
        return sum([await store.invalidate_user(account) for account in accounts])

    removed = await admin.take_off(signup_list, ACTOR, address=address, end_sessions=end_sessions)
    assert removed["person"] == {"was_in": True, "count": 1}
    assert removed["sessions_ended"] == 1
    assert removed["failed_step"] is None
    row, = (await signup_list.read_state())["people"]
    assert row["person"] == subject and row["kept_out"] and row["email"] == address
    with pytest.raises(BundleSessionError):
        await authority.validate_token(session.token)

    restored = await admin.add_address(signup_list, ACTOR, address=address)
    assert "error" not in restored
    assert (await admit(signup_list, subject, address)).admitted


@pytest.mark.asyncio
async def test_simultaneous_accounts_of_one_verified_address_take_only_one_place(signup_list):
    await signup_list.seed(FirstSignIn(known_only=True, places=1))
    first, second = await asyncio.gather(
        admit(signup_list, "first:person", "shared@example.test"),
        admit(signup_list, "second:person", "SHARED@example.test"),
    )
    assert first.admitted and second.admitted
    assert {first.admitted_by, second.admitted_by} == {"place", "known"}
    assert (await signup_list.read_state())["taken"] == 1


@pytest.mark.asyncio
async def test_zero_new_places_does_not_remove_an_addresses_existing_place(signup_list):
    await signup_list.seed(FirstSignIn(known_only=True, places=1))
    address = "existing@example.test"
    assert (await admit(signup_list, "first:person", address)).admitted_by == "place"
    assert (await admin.set_places(signup_list, ACTOR, places=0))["places"] == 0
    assert (await admit(signup_list, "second:person", address)).admitted
    assert not (await admit(signup_list, "second:other", "other@example.test")).admitted
    assert (await signup_list.read_state())["taken"] == 1


@pytest.mark.asyncio
async def test_settings_unreadable_at_start_leave_new_sign_ins_closed_after_config_recovers(
    store, signup_list, monkeypatch, tmp_path, caplog,
):
    monkeypatch.setenv("BUNDLE_STORAGE_ROOT", str(tmp_path))
    settings = _settings(store)
    platform_auth = _platform_auth(first_sign_in={"known_only": True, "places": 1})

    def unreadable():
        raise OSError("test descriptor unavailable")

    settings.connection_hub_platform_auth_config = unreadable
    redis = FakeRedis()
    receipts = PostgresAuthorityCutoverStore(pg_pool=store._pool, tenant=store.tenant, project=store.project)
    await receipts.ensure_schema()
    counts = dict.fromkeys(KDCUBE_BUNDLE_SESSION_AUTHORITY_FAMILIES, 0)
    await receipts.activate(AuthorityCutoverReceipt(
        generation_id=settings.AUTH.SESSIONS.AUTHORITY.GENERATION_ID,
        source_generation="a" * 64, target_generation="b" * 64,
        source_counts=counts, target_counts=counts, preview_sha256="c" * 64,
    ))

    reset_session_authority_runtime_for_tests()
    try:
        caplog.set_level("ERROR")
        await prepare_configured_session_authority(pg_pool=store._pool, settings=settings, redis=redis)
        assert sum("first sign-in list isn't bound" in row.message for row in caplog.records) == 1

        settings.connection_hub_platform_auth_config = lambda: platform_auth
        config = bundle_login_config(settings)
        assert config is not None and config.first_sign_in.known_only
        authority = BundleSessionAuthority(
            tenant=store.tenant, project=store.project, redis=redis, secret="test-session-secret",
        )
        resolver = platform_principal_resolver(config, settings=settings, authority=authority)
        backend = PlatformSessionBackend(
            authority, grants=lambda identity, subject: (["member"], [], "test-default"),
            principal_resolver=resolver.resolve, policy=config.policy,
        )
        new_person = _identity(subject="new", email="new@example.test", claims={"iss": config.issuer_url})
        with pytest.raises(AuthenticationError, match="unavailable"):
            await backend.login_or_register(new_person, expires_at=int(time.time()) + 300)
        assert await authority.get_user("cognito:new") is None
        assert await store._pool.fetchval(f"SELECT count(*) FROM {store.schema}.{TABLE_SESSIONS}") == 0
    finally:
        reset_session_authority_runtime_for_tests()
