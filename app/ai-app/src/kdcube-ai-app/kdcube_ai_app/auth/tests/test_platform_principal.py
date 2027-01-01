from __future__ import annotations

import asyncio
import json

import pytest

from connection_hub.hub.edges import ConnectionEdgeStore
from connection_hub.server_side_login.model import VerifiedIdentity

from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.bundle.platform_principal import PlatformPrincipalResolver
from kdcube_ai_app.auth.bundle.first_sign_in import FirstSignInFull, FirstSignInRefused
from kdcube_ai_app.auth.bundle.first_sign_in_store import (
    REASON_NOT_INVITED,
    REASON_NO_PLACE_LEFT,
    Admission,
    FirstSignInStoreError,
)
from kdcube_ai_app.auth.bundle.sessions import BundleSessionAuthority
from kdcube_ai_app.auth.implementations.cognito import CognitoUser
from kdcube_ai_app.auth.tests.test_bundle_sessions import FakeRedis


ISSUER = "https://issuer.example"


def _identity(**overrides) -> VerifiedIdentity:
    values = {
        "provider": "cognito",
        "subject": "subject-1",
        "email": "person@example.test",
        "email_verified": True,
        "name": "Person",
        "claims": {"iss": ISSUER},
    }
    values.update(overrides)
    return VerifiedIdentity(**values)


class _ListStub:
    """Stands for the PostgreSQL list: records each decision asked of it; answers ``answer`` (an Admission or an error)."""

    def __init__(self, answer=None):
        self.answer = answer if answer is not None else Admission(True, "", "place")
        self.calls = []
        self.taken = False
        self.taken_calls = 0

    async def taken_off(self, **kwargs):
        self.taken_calls += 1
        if isinstance(self.taken, Exception):
            raise self.taken
        return self.taken

    async def admit(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _resolver(tmp_path, *, redis=None, sign_in_list=None, open_sign_in=False):
    shared = redis or FakeRedis()
    authority = BundleSessionAuthority(
        tenant="tenant",
        project="project",
        redis=shared,
        secret="secret",
    )
    store = ConnectionEdgeStore(tmp_path)
    resolver = PlatformPrincipalResolver(
        authority=authority,
        edge_store=store,
        tenant="tenant",
        project="project",
        configured_authority_id=ISSUER,
        sign_in_list=sign_in_list if sign_in_list is not None else _ListStub(),
        open_sign_in=open_sign_in,
    )
    return resolver, authority, store, shared


@pytest.mark.asyncio
async def test_first_verified_identity_gets_prefixed_principal_and_edge(tmp_path):
    resolver, _authority, store, _redis = _resolver(tmp_path)

    resolved = await resolver.resolve(_identity())

    assert resolved.user_id == "cognito:subject-1"
    assert resolved.source == "first_verified_sign_in"
    edge = store.resolve_edge(
        from_authority_id=ISSUER,
        from_provider="cognito",
        from_subject="subject-1",
    )
    assert edge["to"]["user_id"] == "cognito:subject-1"
    assert edge["proof"]["type"] == "verified_first_sign_in"


@pytest.mark.asyncio
async def test_explicit_edge_maps_another_sign_in_to_the_original_principal(tmp_path):
    resolver, _authority, store, _redis = _resolver(tmp_path)
    store.upsert_edge(
        from_authority_id=ISSUER,
        from_provider="cognito",
        from_subject="subject-1",
        to_user_id="google:first-subject",
        proof={"type": "verified_link"},
    )

    resolved = await resolver.resolve(_identity())

    assert resolved.user_id == "google:first-subject"
    assert resolved.source == "connection_edge"


@pytest.mark.asyncio
async def test_provider_scoped_legacy_edge_moves_to_the_verified_issuer(tmp_path):
    resolver, _authority, store, redis = _resolver(tmp_path)
    legacy = store.upsert_edge(
        from_authority_id="cognito",
        from_provider="cognito",
        from_subject="subject-1",
        to_user_id="cognito:original",
    )
    from connection_hub.hub.edge_cache import ConnectionEdgeRuntimeCache

    cache = ConnectionEdgeRuntimeCache(redis, tenant="tenant", project="project")
    await cache.publish_edge(legacy)

    resolved = await resolver.resolve(_identity())

    assert resolved.user_id == "cognito:original"
    assert store.resolve_edge(
        from_authority_id="cognito",
        from_provider="cognito",
        from_subject="subject-1",
    ) is None
    assert store.resolve_edge(
        from_authority_id=ISSUER,
        from_provider="cognito",
        from_subject="subject-1",
    )["to"]["user_id"] == "cognito:original"
    assert await cache.read(authority_id="cognito", subject="subject-1") is None


@pytest.mark.asyncio
async def test_proven_raw_legacy_user_is_preserved_and_linked(tmp_path):
    resolver, authority, store, _redis = _resolver(tmp_path)
    await authority.register_user(
        sub="subject-1",
        username="legacy",
        email="person@example.test",
        provider="cognito",
        provider_subject="subject-1",
    )
    await authority.register_user(
        sub="cognito:subject-1",
        username="duplicate",
        email="person@example.test",
        provider="cognito",
        provider_subject="subject-1",
    )

    resolved = await resolver.resolve(_identity())

    assert resolved.user_id == "subject-1"
    assert resolved.source == "legacy_platform_user"
    edge = store.resolve_edge(
        from_authority_id=ISSUER,
        from_provider="cognito",
        from_subject="subject-1",
    )
    assert edge["to"]["user_id"] == "subject-1"
    assert edge["proof"]["type"] == "verified_sign_in_legacy_transition"


@pytest.mark.asyncio
async def test_email_match_does_not_link_an_identity(tmp_path):
    resolver, authority, _store, _redis = _resolver(tmp_path)
    await authority.register_user(
        sub="someone-else",
        username="legacy",
        email="person@example.test",
        provider="cognito",
        provider_subject="someone-else",
    )

    resolved = await resolver.resolve(_identity())

    assert resolved.user_id == "cognito:subject-1"


@pytest.mark.asyncio
async def test_second_worker_reads_the_shared_redis_projection(tmp_path, monkeypatch):
    first, _authority, _store, redis = _resolver(tmp_path)
    assert (await first.resolve(_identity())).user_id == "cognito:subject-1"
    second, _authority2, second_store, _redis2 = _resolver(tmp_path, redis=redis)

    def unexpected_read(**_kwargs):
        raise AssertionError("durable storage should not be read on a Redis hit")

    monkeypatch.setattr(second_store, "list_edges", unexpected_read)
    resolved = await second.resolve(_identity())

    assert resolved.user_id == "cognito:subject-1"
    assert resolved.source == "connection_edge_cache"


@pytest.mark.asyncio
async def test_restored_edge_projection_from_an_older_redis_run_is_not_used(tmp_path):
    resolver, _authority, store, redis = _resolver(tmp_path)
    store.upsert_edge(
        from_authority_id=ISSUER,
        from_provider="cognito",
        from_subject="subject-1",
        to_user_id="google:previous-target",
    )
    first = await resolver.resolve(_identity())
    assert first.user_id == "google:previous-target"

    store.remove_edge(
        from_authority_id=ISSUER,
        from_provider="cognito",
        from_subject="subject-1",
    )
    redis.run_id = "run-after-restore"

    resolved = await resolver.resolve(_identity())

    assert resolved.user_id == "cognito:subject-1"
    assert resolved.source == "first_verified_sign_in"


@pytest.mark.asyncio
async def test_different_workers_serialize_durable_edge_creation(tmp_path):
    first, _authority, _store, redis = _resolver(tmp_path)
    second, _authority2, second_store, _redis2 = _resolver(tmp_path, redis=redis)

    resolved = await asyncio.gather(
        first.resolve(_identity(subject="subject-1")),
        second.resolve(_identity(subject="subject-2")),
    )

    assert {item.user_id for item in resolved} == {
        "cognito:subject-1",
        "cognito:subject-2",
    }
    assert len(second_store.list_edges(source_provider="cognito")) == 2


@pytest.mark.asyncio
async def test_corrupt_durable_edges_fail_closed(tmp_path):
    path = tmp_path / "connections" / "connection-edges.json"
    path.parent.mkdir(parents=True)
    path.write_text("{broken", encoding="utf-8")
    resolver, _authority, _store, _redis = _resolver(tmp_path)

    with pytest.raises(AuthenticationError, match="mapping is unavailable"):
        await resolver.resolve(_identity())


@pytest.mark.asyncio
async def test_invalid_cached_projection_reads_through_to_durable_edge(tmp_path):
    resolver, _authority, store, redis = _resolver(tmp_path)
    edge = store.upsert_edge(
        from_authority_id=ISSUER,
        from_provider="cognito",
        from_subject="subject-1",
        to_user_id="cognito:subject-1",
    )
    from connection_hub.hub.edge_cache import ConnectionEdgeRuntimeCache

    cache = ConnectionEdgeRuntimeCache(redis, tenant="tenant", project="project")
    redis.values[cache.key(authority_id=ISSUER, subject="subject-1")] = json.dumps(
        {"schema": "invalid"}
    )

    resolved = await resolver.resolve(_identity())

    assert resolved.user_id == edge["to"]["user_id"]


@pytest.mark.asyncio
async def test_direct_token_user_is_copied_and_mapped_through_the_same_edge(tmp_path):
    resolver, _authority, store, _redis = _resolver(tmp_path)
    store.upsert_edge(
        from_authority_id=ISSUER,
        from_provider="cognito",
        from_subject="subject-1",
        to_user_id="google:original",
    )
    upstream = CognitoUser(
        sub="subject-1",
        username="person",
        email="person@example.test",
        roles=["member"],
        permissions=[],
        issuer=ISSUER,
    )

    mapped = await resolver.map_token_user(upstream, provider="cognito")

    assert mapped.sub == "google:original"
    assert upstream.sub == "subject-1"
    assert mapped.roles == ["member"]


@pytest.mark.asyncio
async def test_new_person_asks_the_list_with_the_canonical_subject_and_verified_mail(tmp_path):
    stub = _ListStub()
    resolver, _authority, _store, _redis = _resolver(tmp_path, sign_in_list=stub)

    await resolver.resolve(_identity(email="Person@Example.Test", email_verified=True))

    assert stub.calls == [{
        "subject": "cognito:subject-1",
        "email": "Person@Example.Test",
        "email_verified": True,
        "known_here": False,
    }]


@pytest.mark.asyncio
async def test_unverified_mail_is_passed_as_unverified(tmp_path):
    stub = _ListStub(Admission(False, "email_not_confirmed"))
    resolver, _authority, store, _redis = _resolver(tmp_path, sign_in_list=stub)

    with pytest.raises(FirstSignInRefused) as refused:
        await resolver.resolve(_identity(email_verified=False))

    assert refused.value.reason == "email_not_confirmed"
    assert stub.calls[0]["email_verified"] is False
    assert store.resolve_edge(from_authority_id=ISSUER, from_provider="cognito", from_subject="subject-1") is None


@pytest.mark.asyncio
async def test_refusal_writes_no_edge(tmp_path):
    stub = _ListStub(Admission(False, REASON_NOT_INVITED))
    resolver, _authority, store, _redis = _resolver(tmp_path, sign_in_list=stub)

    with pytest.raises(FirstSignInRefused) as refused:
        await resolver.resolve(_identity())

    assert refused.value.reason == REASON_NOT_INVITED
    assert store.resolve_edge(from_authority_id=ISSUER, from_provider="cognito", from_subject="subject-1") is None


@pytest.mark.asyncio
async def test_full_list_raises_the_full_refusal_and_writes_nothing(tmp_path):
    stub = _ListStub(Admission(False, REASON_NO_PLACE_LEFT))
    resolver, _authority, store, _redis = _resolver(tmp_path, sign_in_list=stub)

    with pytest.raises(FirstSignInFull):
        await resolver.resolve(_identity())

    assert store.resolve_edge(from_authority_id=ISSUER, from_provider="cognito", from_subject="subject-1") is None


@pytest.mark.asyncio
async def test_list_that_cannot_answer_refuses_as_unavailable_and_writes_nothing(tmp_path):
    stub = _ListStub(FirstSignInStoreError("unavailable"))
    resolver, _authority, store, _redis = _resolver(tmp_path, sign_in_list=stub)

    with pytest.raises(AuthenticationError, match="unavailable"):
        await resolver.resolve(_identity())

    assert store.resolve_edge(from_authority_id=ISSUER, from_provider="cognito", from_subject="subject-1") is None


@pytest.mark.asyncio
async def test_deployment_without_a_list_refuses_new_people(tmp_path):
    resolver, _authority, store, _redis = _resolver(tmp_path, sign_in_list=None)
    resolver._sign_in_list = None

    with pytest.raises(AuthenticationError, match="unavailable"):
        await resolver.resolve(_identity())

    assert store.resolve_edge(from_authority_id=ISSUER, from_provider="cognito", from_subject="subject-1") is None


@pytest.mark.asyncio
async def test_a_token_user_carries_the_verified_mail_flag_to_the_list(tmp_path):
    stub = _ListStub()
    resolver, _authority, _store, _redis = _resolver(tmp_path, sign_in_list=stub)
    upstream = CognitoUser(
        sub="subject-1",
        username="person",
        email="person@example.test",
        email_verified=True,
        roles=["member"],
    )

    await resolver.map_token_user(upstream, provider="cognito")

    assert stub.calls[0]["email_verified"] is True


@pytest.mark.asyncio
async def test_a_token_user_without_the_claim_stays_unverified(tmp_path):
    stub = _ListStub(Admission(False, "email_not_confirmed"))
    resolver, _authority, _store, _redis = _resolver(tmp_path, sign_in_list=stub)
    upstream = CognitoUser(sub="subject-1", username="person", email="person@example.test", roles=["member"])

    with pytest.raises(FirstSignInRefused):
        await resolver.map_token_user(upstream, provider="cognito")

    assert stub.calls[0]["email_verified"] is False


@pytest.mark.asyncio
async def test_taken_off_person_with_a_cached_edge_is_refused_before_the_quick_return(tmp_path):
    stub = _ListStub()
    resolver, _authority, _store, _redis = _resolver(tmp_path, sign_in_list=stub)
    await resolver.resolve(_identity())            # admitted once: an edge and a cache entry exist
    stub.taken = True

    with pytest.raises(FirstSignInRefused) as refused:
        await resolver.resolve(_identity())

    assert refused.value.reason == "taken_off"
    assert stub.taken_calls == 2


@pytest.mark.asyncio
async def test_taken_off_read_that_fails_refuses_as_unavailable(tmp_path):
    stub = _ListStub()
    stub.taken = FirstSignInStoreError("unavailable")
    resolver, _authority, _store, _redis = _resolver(tmp_path, sign_in_list=stub)

    with pytest.raises(AuthenticationError, match="unavailable"):
        await resolver.resolve(_identity())


@pytest.mark.asyncio
async def test_open_deployment_admits_a_new_person_with_no_list_as_before(tmp_path):
    resolver, _authority, store, _redis = _resolver(tmp_path, sign_in_list=None, open_sign_in=True)
    resolver._sign_in_list = None

    resolution = await resolver.resolve(_identity())

    assert resolution.user_id
    assert store.resolve_edge(from_authority_id=ISSUER, from_provider="cognito", from_subject="subject-1") is not None
