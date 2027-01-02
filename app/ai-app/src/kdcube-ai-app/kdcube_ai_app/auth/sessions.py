# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# auth/sessions
import hashlib
import json
import time
import logging
import os
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional, Dict, List

from redis import asyncio as aioredis

from kdcube_ai_app.auth.AuthManager import User
from kdcube_ai_app.auth.platform_session_store import PlatformSessionStore
from kdcube_ai_app.auth.session_record import (
    request_context_storage_record,
    user_session_storage_record,
)
from kdcube_ai_app.auth.session_authority_runtime import (
    platform_session_store_for,
)
from kdcube_ai_app.infra.namespaces import REDIS, ns_key
from kdcube_ai_app.infra.redis.client import get_async_redis_client

logger = logging.getLogger(__name__)

def _auth_debug_enabled() -> bool:
    return os.getenv("AUTH_DEBUG", "").lower() in {"1", "true", "yes", "on"}
ATOMIC_SESSION_MERGE_OR_CREATE_AND_GET = r"""
-- Atomic merge-or-create + get
-- Shallow merge (level one) with presence-based semantics for user_data.
--
-- Semantics:
--   session key:  <SESSION_PREFIX>:<kind>:<id>
--   index key:    <SESSION_INDEX_PREFIX>:<session_id> -> session_key
--
-- KEYS[1] = session_key
--
-- ARGV[1] = new_session_json
-- ARGV[2] = ttl_sec
-- ARGV[3] = index_prefix
-- ARGV[4] = refresh_existing_ttl ("1" or "0") -- kept for compatibility
-- ARGV[5] = user_data_json (optional)
-- ARGV[6] = context_json (optional)          -- RequestContext as dict JSON
-- ARGV[7] = user_type_value (optional)      -- e.g. "privileged"

local session_key = KEYS[1]

local new_json = ARGV[1]
local ttl = tonumber(ARGV[2]) or 0
local index_prefix = ARGV[3]
local refresh = ARGV[4] or "0"
local user_data_json = ARGV[5]
local context_json = ARGV[6]
local user_type_value = ARGV[7]

-- Make empty Lua tables encode as JSON arrays [] instead of objects {}
if cjson.encode_empty_table_as_object then
    cjson.encode_empty_table_as_object(false)
end

local function set_with_ttl(key, val)
    if ttl > 0 then
        redis.call("SETEX", key, ttl, val)
    else
        redis.call("SET", key, val)
    end
end

local function expire_if_needed(key)
    if ttl > 0 then
        redis.call("EXPIRE", key, ttl)
    end
end

local function decode_json(s)
    if not s or s == "" then return nil end
    local ok, obj = pcall(cjson.decode, s)
    if ok then return obj end
    return nil
end

local function as_array(val)
    if type(val) ~= "table" then
        return nil
    end

    -- Distinguish array-like vs map-like:
    -- If any string key exists, treat as NOT an array.
    for k, _ in pairs(val) do
        if type(k) ~= "number" then
            return nil
        end
    end

    -- Even empty tables should be encoded as [] for list fields
    setmetatable(val, cjson.array_mt)
    return val
end

local function normalize_list_fields(obj)
    if not obj then return end
    if obj["roles"] ~= nil then
        as_array(obj["roles"])
    end
    if obj["permissions"] ~= nil then
        as_array(obj["permissions"])
    end
end

local function now_epoch()
    local t = redis.call("TIME")
    return tonumber(t[1]) + tonumber(t[2]) / 1000000
end

local function ensure_index_for(json_val)
    local obj = decode_json(json_val)
    if obj then
        local sid = obj["session_id"] or obj["id"]
        if sid and index_prefix then
            local index_key = index_prefix .. ":" .. sid
            -- Always write/refresh index
            set_with_ttl(index_key, session_key)
            return index_key
        end
    end
    return nil
end

local function merge_user_data(existing_obj, user_obj)
    if not existing_obj or not user_obj then return end

    -- A new sign-in (another platform session than the one this app session
    -- was built from) rebuilds the facts: nothing an earlier sign-in left may
    -- stand for a field the new one does not state.
    local incoming_sign_in = user_obj["platform_session_id"]
    if incoming_sign_in ~= nil and incoming_sign_in ~= cjson.null
        and existing_obj["platform_session_id"] ~= incoming_sign_in then
        existing_obj["roles"] = {}
        existing_obj["permissions"] = {}
        existing_obj["user_id"] = nil
        existing_obj["username"] = nil
        existing_obj["email"] = nil
        existing_obj["email_verified"] = nil
        existing_obj["identity_authority"] = nil
        existing_obj["rate_limit_subject"] = nil
        existing_obj["platform_session_id"] = incoming_sign_in
    end

    -- Presence-based semantics
    if user_obj["roles"] ~= nil then
        existing_obj["roles"] = user_obj["roles"]
    end
    if user_obj["permissions"] ~= nil then
        existing_obj["permissions"] = user_obj["permissions"]
    end
    if user_obj["user_id"] ~= nil then
        existing_obj["user_id"] = user_obj["user_id"]
    end
    if user_obj["username"] ~= nil then
        existing_obj["username"] = user_obj["username"]
    end
    if user_obj["email"] ~= nil then
        -- The verdict belongs to the email it verified. A login that brings a
        -- different email and no verdict must not leave the old verdict
        -- standing beside the new address.
        if existing_obj["email"] ~= user_obj["email"] and user_obj["email_verified"] == nil then
            existing_obj["email_verified"] = nil
        end
        existing_obj["email"] = user_obj["email"]
    end
    if user_obj["email_verified"] ~= nil then
        existing_obj["email_verified"] = user_obj["email_verified"]
    end
    if user_obj["identity_authority"] ~= nil then
        existing_obj["identity_authority"] = user_obj["identity_authority"]
    end
    if user_obj["rate_limit_subject"] ~= nil then
        existing_obj["rate_limit_subject"] = user_obj["rate_limit_subject"]
    end
end

local function apply_context(existing_obj, ctx_obj)
    if not existing_obj or not ctx_obj then return end

    -- Replace request_context at root (level-one update)
    existing_obj["request_context"] = ctx_obj

    -- Update root timezone only if provided and not null/empty
    local tz = ctx_obj["user_timezone"]
    if tz ~= nil and tz ~= cjson.null and tz ~= "" then
        existing_obj["timezone"] = tz
    end
end

-- EXISTING SESSION PATH
if redis.call("EXISTS", session_key) == 1 then
    local existing = redis.call("GET", session_key)
    local existing_obj = decode_json(existing)

    if not existing_obj then
        -- Can't safely merge; best-effort index repair + TTL refresh
        local idx0 = ensure_index_for(existing)
        if refresh == "1" and ttl > 0 then
            redis.call("EXPIRE", session_key, ttl)
            if idx0 then redis.call("EXPIRE", idx0, ttl) end
        end
        return {0, existing}
    end

    local user_obj = decode_json(user_data_json)
    local ctx_obj = decode_json(context_json)

    -- Update "touch" fields
    existing_obj["last_seen"] = now_epoch()

    if user_type_value and user_type_value ~= "" then
        existing_obj["user_type"] = user_type_value
    end

    -- Shallow merge selected user fields
    merge_user_data(existing_obj, user_obj)

    -- Shallow update context + derived timezone
    apply_context(existing_obj, ctx_obj)

    -- IMPORTANT: prevent [] -> {} regression on encode
    normalize_list_fields(existing_obj)

    local merged_json = cjson.encode(existing_obj)
    
    -- Persist merged session with TTL (this also refreshes TTL like your old _save_session)
    set_with_ttl(session_key, merged_json)

    -- Ensure/refresh index from merged JSON
    local idx = ensure_index_for(merged_json)
    if refresh == "1" and ttl > 0 then
        redis.call("EXPIRE", session_key, ttl)
        if idx then redis.call("EXPIRE", idx, ttl) end
    end

    return {0, merged_json}
end

-- CREATE SESSION PATH
local new_obj = decode_json(new_json)
if new_obj then
    local now = now_epoch()

    if not new_obj["created_at"] or new_obj["created_at"] == 0 then
        new_obj["created_at"] = now
    end
    new_obj["last_seen"] = now

    if user_type_value and user_type_value ~= "" then
        new_obj["user_type"] = user_type_value
    end

    local user_obj = decode_json(user_data_json)
    local ctx_obj = decode_json(context_json)

    -- apply the same merge semantics on create
    merge_user_data(new_obj, user_obj)

    apply_context(new_obj, ctx_obj)

    -- ensure empty lists stay JSON arrays
    normalize_list_fields(new_obj)

    new_json = cjson.encode(new_obj)
end

set_with_ttl(session_key, new_json)
ensure_index_for(new_json)

return {1, new_json}
"""

ATOMIC_SESSION_GET_OR_CREATE = r"""
-- Atomic get-or-create for any session key.
-- Semantics:
--   session key:  <SESSION_PREFIX>:<kind>:<id>
--   index key:    <SESSION_INDEX_PREFIX>:<session_id> -> session_key

-- KEYS[1] = session_key

-- ARGV[1] = new_session_json
-- ARGV[2] = ttl_sec (number)
-- ARGV[3] = index_prefix (string)
-- ARGV[4] = refresh_existing_ttl ("1" or "0")  -- optional

local session_key = KEYS[1]

local new_json = ARGV[1]
local ttl = tonumber(ARGV[2]) or 0
local index_prefix = ARGV[3]
local refresh = ARGV[4] or "0"

local function set_with_ttl(key, val)
    if ttl > 0 then
        redis.call("SETEX", key, ttl, val)
    else
        redis.call("SET", key, val)
    end
end

local function expire_if_needed(key)
    if ttl > 0 then
        redis.call("EXPIRE", key, ttl)
    end
end

local function ensure_index_for(json_val)
    local ok, obj = pcall(cjson.decode, json_val)
    if ok and obj then
        local sid = obj["session_id"] or obj["id"]
        if sid and index_prefix then
            local index_key = index_prefix .. ":" .. sid

            if redis.call("EXISTS", index_key) == 0 then
                set_with_ttl(index_key, session_key)
            elseif refresh == "1" then
                expire_if_needed(index_key)
            end

            return index_key
        end
    end
    return nil
end

-- If session exists: return it (and best-effort repair index)
if redis.call("EXISTS", session_key) == 1 then
    local existing = redis.call("GET", session_key)

    local idx = ensure_index_for(existing)

    if refresh == "1" and ttl > 0 then
        redis.call("EXPIRE", session_key, ttl)
        if idx then redis.call("EXPIRE", idx, ttl) end
    end

    return {0, existing}
end

-- Create new session
set_with_ttl(session_key, new_json)

-- Create corresponding session_id -> session_key index
ensure_index_for(new_json)

return {1, new_json}
"""

@dataclass
class RequestContext:
    """Framework-agnostic request context"""
    client_ip: str
    user_agent: str
    authorization_header: Optional[str] = None
    id_token: Optional[str] = None

    user_timezone: Optional[str] = None
    user_utc_offset_min: Optional[int] = None
    # A verdict about this request only. The session storage record leaves it out.
    sign_in_check_unavailable: bool = False

    def get_fingerprint(self) -> str:
        """Generate user fingerprint"""
        fingerprint_data = f"{self.client_ip}:{self.user_agent}"
        return hashlib.sha256(fingerprint_data.encode()).hexdigest()[:16]

class UserType(Enum):
    ANONYMOUS = "anonymous"
    EXTERNAL = "external"
    REGISTERED = "registered"
    PRIVILEGED = "privileged"
    PAID = "paid"

@dataclass
class UserSession:
    """Simple user session data"""
    session_id: str
    user_type: UserType
    fingerprint: Optional[str] = None
    user_id: Optional[str] = None
    username: Optional[str] = None
    roles: List[str] = None
    permissions: List[str] = None
    created_at: float = 0
    last_seen: float = 0
    email: Optional[str] = None
    # Whether the sign-in provider verified `email`, as the login recorded it.
    # None for a session stored before this field existed or issued by a path
    # that carries no such claim: unknown, not "unverified". An application
    # redeeming an emailed invitation reads this from the session it is handed.
    email_verified: Optional[bool] = None
    timezone: Optional[str] = None
    request_context: Optional[RequestContext] = None
    identity_authority: Optional[Dict[str, Any]] = None
    rate_limit_subject: Optional[str] = None
    # The platform sign-in (bundle session id) this app session's facts come
    # from. A request from another sign-in rebuilds them.
    platform_session_id: Optional[str] = None

    def __post_init__(self):
        if isinstance(self.user_type, str):
            # in case someone passed "REGISTERED" or "UserType.REGISTERED"
            token = self.user_type.split(".")[-1]
            try:
                self.user_type = UserType[token]      # by NAME
            except KeyError:
                self.user_type = UserType(token.lower())
        if isinstance(self.request_context, dict):
            try:
                self.request_context = RequestContext(**self.request_context)
            except Exception:
                self.request_context = None
        if self.identity_authority is not None and not isinstance(self.identity_authority, dict):
            self.identity_authority = None
        if self.email_verified is not None:
            self.email_verified = bool(self.email_verified)
        if self.rate_limit_subject is not None:
            self.rate_limit_subject = str(self.rate_limit_subject).strip() or None

        if self.roles is None:
            self.roles = []
        if self.permissions is None:
            self.permissions = []
        if self.roles is None or not isinstance(self.roles, list):
            self.roles = []
        if self.permissions is None or not isinstance(self.permissions, list):
            self.permissions = []
        if self.created_at == 0:
            self.created_at = time.time()
        if self.last_seen == 0:
            self.last_seen = time.time()

    def to_user(self) -> User:
        """Convert session to User object for auth validation"""
        user_type_val = None
        if self.user_type is not None:
            user_type_val = self.user_type.value if isinstance(self.user_type, UserType) else str(self.user_type)
        return User(
            username=self.username or self.fingerprint,
            email=self.email,
            email_verified=self.email_verified,
            name=self.username,
            roles=self.roles,
            permissions=self.permissions,
            user_type=user_type_val,
        )

    def serialize_to_dict(self):
        return user_session_storage_record(self)


def can_report_sign_in_required(caller: UserSession | None) -> bool:
    context = getattr(caller, "request_context", None)
    if getattr(context, "sign_in_check_unavailable", False):
        return False
    user_type = getattr(caller, "user_type", None)
    return caller is None or str(getattr(user_type, "value", user_type)).lower() == UserType.ANONYMOUS.value


def session_user_data(
        user: Any,
        *,
        user_id: Optional[str] = None,
        roles: Optional[List[str]] = None,
        permissions: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """The user fields a login hands to `get_or_create_session`.

    Every entry path (REST middleware, socket accounting, the ingress
    connect, the gateway) builds this same dict, so the session carries the
    same identity facts whichever door the request came through. The merge on
    an existing session is presence-based: a key that is present replaces the
    stored value. `email_verified` is therefore included only when the login
    actually knows it, so a path without the claim never turns a verified
    session back into an unknown one.
    """

    data: Dict[str, Any] = {
        "user_id": user_id or getattr(user, "sub", None) or getattr(user, "username", None),
        "username": getattr(user, "username", None),
        "email": getattr(user, "email", None),
        "roles": list(roles if roles is not None else (getattr(user, "roles", None) or [])),
        "permissions": list(permissions if permissions is not None else (getattr(user, "permissions", None) or [])),
    }
    verified = getattr(user, "email_verified", None)
    if isinstance(verified, bool):
        data["email_verified"] = verified
    # The sign-in this login belongs to, when the authenticator knows it: a
    # different one rebuilds the session's facts instead of merging.
    platform_session_id = getattr(user, "session_id", None)
    if isinstance(platform_session_id, str) and platform_session_id.strip():
        data["platform_session_id"] = platform_session_id.strip()
    return data


#: How long a session without a signed-in person lasts after its last use, unless ``session_ttl`` is shorter.
ANONYMOUS_SESSION_TTL = 3600


class SessionManager:
    """Simple session management"""

    def __init__(self,
                 redis_url: str,
                 tenant: str,
                 project: str,
                 session_ttl: int = 86400,
                 authority_store: PlatformSessionStore | None = None):
        self.redis_url = redis_url
        self.redis = None
        self.tenant = tenant
        self.project = project
        self.SESSION_PREFIX = self.ns(REDIS.SESSION)
        self.SESSION_TTL = session_ttl
        self.SESSION_INDEX_PREFIX = f"{self.SESSION_PREFIX}:index"
        self._authority_store = authority_store

    @property
    def authority_store(self) -> PlatformSessionStore | None:
        if self._authority_store is not None:
            return self._authority_store
        return platform_session_store_for(
            tenant=self.tenant,
            project=self.project,
        )

    @authority_store.setter
    def authority_store(self, value: PlatformSessionStore | None) -> None:
        self._authority_store = value

    def ns(self, base: str) -> str:
        return ns_key(base, tenant=self.tenant, project=self.project)

    def _ttl_for(self, session: UserSession) -> int:
        if session.user_type == UserType.ANONYMOUS and not session.user_id:
            return min(self.SESSION_TTL, ANONYMOUS_SESSION_TTL)
        return self.SESSION_TTL

    async def init_redis(self):
        if not self.redis:
            self.redis = get_async_redis_client(self.redis_url)

    async def get_or_create_session(
            self,
            context: RequestContext,
            user_type: UserType,
            user_data: Optional[Dict] = None
    ) -> UserSession:
        """Get existing session or create new one (atomic for all types)."""
        fingerprint = context.get_fingerprint()

        # One authority key identifies the active session for this principal.
        if user_type == UserType.PAID and user_data:
            authority_key = f"paid:{user_data['user_id']}"
        elif user_type in [UserType.REGISTERED, UserType.PRIVILEGED] and user_data:
            authority_key = f"registered:{user_data['user_id']}"
        elif user_type in [UserType.EXTERNAL, UserType.ANONYMOUS] and user_data and user_data.get("user_id"):
            authority_key = f"external:{user_data['user_id']}"
        else:
            authority_key = f"anonymous:{fingerprint}"
        session_key = f"{self.SESSION_PREFIX}:{authority_key}"

        # Build candidate (GUID session_id) exactly as your semantics
        session = UserSession(
            session_id=str(uuid.uuid4()),
            user_type=user_type,
            fingerprint=fingerprint,
            user_id=user_data.get("user_id") if user_data else None,
            username=user_data.get("username") if user_data else None,
            roles=user_data.get("roles", []) if user_data else [],
            permissions=user_data.get("permissions", []) if user_data else [],
            email=user_data.get("email") if user_data else None,
            email_verified=user_data.get("email_verified") if user_data else None,
            request_context=context,
            timezone=context.user_timezone,
            identity_authority=user_data.get("identity_authority") if user_data else None,
            rate_limit_subject=user_data.get("rate_limit_subject") if user_data else None,
            platform_session_id=user_data.get("platform_session_id") if user_data else None,
        )
        if _auth_debug_enabled():
            logger.info(
                "Session merge: type=%s user_id=%s roles=%s perms=%s",
                user_type.value if isinstance(user_type, UserType) else user_type,
                user_data.get("user_id") if user_data else None,
                len(user_data.get("roles") or []) if user_data else 0,
                len(user_data.get("permissions") or []) if user_data else 0,
            )

        if self.authority_store is not None:
            result = await self.authority_store.get_or_create(
                authority_key=authority_key,
                candidate=session.serialize_to_dict(),
                user_data=dict(user_data or {}),
                request_context=request_context_storage_record(context) or {},
                user_type=user_type.value,
                ttl_seconds=self._ttl_for(session),
                now=time.time(),
            )
            stored = UserSession(**result.record)
            stored.request_context = context
            stored.is_new_session = result.created
            return stored

        await self.init_redis()
        payload = json.dumps(session.serialize_to_dict(), ensure_ascii=False)
        user_data_json = json.dumps(user_data, ensure_ascii=False) if user_data else ""
        context_json = json.dumps(
            request_context_storage_record(context),
            ensure_ascii=False,
        )

        # Atomic get-or-create + index repair/create
        result = await self.redis.eval(
            ATOMIC_SESSION_MERGE_OR_CREATE_AND_GET,
            1,
            session_key,
            payload,
            str(self._ttl_for(session)),
            self.SESSION_INDEX_PREFIX,
            "1",
            user_data_json,
            context_json,
            user_type.value,
        )

        created_flag = result[0]
        session_json = result[1]

        if isinstance(created_flag, (bytes, bytearray)):
            created_flag = int(created_flag.decode("utf-8"))
        else:
            created_flag = int(created_flag)

        if isinstance(session_json, (bytes, bytearray)):
            session_json = session_json.decode("utf-8")

        stored = UserSession(**json.loads(session_json))
        # Optional: keep runtime object aligned with current request instance
        # (does not persist, but helpful for the caller)
        stored.request_context = context
        stored.is_new_session = bool(created_flag)

        return stored

    async def _save_session(self, session_key: str, session: UserSession, *, write_index: bool = True):

        await self.init_redis()
        session_data = json.dumps(session.serialize_to_dict(), ensure_ascii=False)
        # Store session JSON with TTL
        await self.redis.setex(session_key, self._ttl_for(session), session_data)

        if write_index:
            # Store index: session_id -> session_key
            index_key = f"{self.SESSION_INDEX_PREFIX}:{session.session_id}"
            await self.redis.setex(index_key, self._ttl_for(session), session_key)

    async def update_session(self, session: UserSession) -> None:
        """
        Persist updates for an existing session by session_id.
        Safe no-op if session key cannot be found.
        """
        if self.authority_store is not None:
            await self.authority_store.update_session(
                session.serialize_to_dict(),
                ttl_seconds=self._ttl_for(session),
                now=time.time(),
            )
            return
        await self.init_redis()
        index_key = f"{self.SESSION_INDEX_PREFIX}:{session.session_id}"
        session_key_raw = await self.redis.get(index_key)
        session_key = self._as_str(session_key_raw)
        if not session_key:
            if session.user_type == UserType.PAID and session.user_id:
                session_key = f"{self.SESSION_PREFIX}:paid:{session.user_id}"
            elif session.user_type in [UserType.EXTERNAL, UserType.ANONYMOUS] and session.user_id:
                session_key = f"{self.SESSION_PREFIX}:external:{session.user_id}"
            elif session.user_id:
                session_key = f"{self.SESSION_PREFIX}:registered:{session.user_id}"
            elif session.fingerprint:
                session_key = f"{self.SESSION_PREFIX}:anonymous:{session.fingerprint}"
            else:
                return
        await self._save_session(session_key, session, write_index=True)

    async def get_session_by_id(self, session_id: str) -> Optional[UserSession]:
        """Retrieve a session by its session_id"""
        if self.authority_store is not None:
            session_dict = await self.authority_store.get_session_by_id(
                session_id
            )
            if not session_dict:
                return None
            try:
                return UserSession(**session_dict)
            except Exception:
                return None
        await self.init_redis()
        index_key = f"{self.SESSION_INDEX_PREFIX}:{session_id}"
        session_key_raw = await self.redis.get(index_key)
        session_key = self._as_str(session_key_raw)
        if not session_key:
            return None

        session_data_raw = await self.redis.get(session_key)
        session_dict = self._loads_json(session_data_raw)
        if not session_dict:
            return None

        try:
            return UserSession(**session_dict)
        except Exception:
            # If schema changed or stored data is partial/corrupt
            return None

    async def erase_user(self, user_id: str) -> int:
        """End and empty the platform sessions of a removed person."""
        user_id_value = str(user_id or "").strip()
        if not user_id_value:
            return 0
        if self.authority_store is not None:
            return len(await self.authority_store.erase_user(user_id_value))
        await self.init_redis()
        erased = 0
        for kind in ("registered", "paid", "external"):
            session_key = f"{self.SESSION_PREFIX}:{kind}:{user_id_value}"
            record = self._loads_json(await self.redis.get(session_key))
            session_id = str((record or {}).get("session_id") or "")
            if session_id:
                await self.redis.delete(f"{self.SESSION_INDEX_PREFIX}:{session_id}")
            erased += int(await self.redis.delete(session_key) or 0)
        return erased

    async def get_session_by_user_id(self, user_id: str) -> Optional[UserSession]:
        """Retrieve the active platform session currently stored for a user id.

        This is intentionally session-store based: it answers "what active
        platform session authority do we currently know for this platform user?"
        Detached work that needs durable identity/role truth should use a
        higher-level identity authority when one is available.
        """
        user_id_value = str(user_id or "").strip()
        if not user_id_value:
            return None
        if self.authority_store is not None:
            session_dict = await self.authority_store.get_session_by_user_id(
                user_id_value
            )
            if not session_dict:
                return None
            try:
                return UserSession(**session_dict)
            except Exception:
                return None
        await self.init_redis()
        # Privileged sessions are stored under the registered user key by
        # get_or_create_session(); paid users may use the paid key.
        candidates = (
            f"{self.SESSION_PREFIX}:registered:{user_id_value}",
            f"{self.SESSION_PREFIX}:paid:{user_id_value}",
        )
        best: Optional[UserSession] = None
        for session_key in candidates:
            session_dict = self._loads_json(await self.redis.get(session_key))
            if not session_dict:
                continue
            try:
                session = UserSession(**session_dict)
            except Exception:
                continue
            if best is None or float(session.last_seen or 0) >= float(best.last_seen or 0):
                best = session
        return best

    def _as_str(self, v: Optional[object]) -> Optional[str]:
        if v is None:
            return None
        if isinstance(v, (bytes, bytearray)):
            try:
                return v.decode("utf-8")
            except Exception:
                # last-resort decode; should be rare
                return v.decode("utf-8", errors="replace")
        return str(v)

    def _loads_json(self, s: Optional[object]) -> Optional[Dict]:
        text = self._as_str(s)
        if not text:
            return None
        try:
            return json.loads(text)
        except Exception:
            return None
