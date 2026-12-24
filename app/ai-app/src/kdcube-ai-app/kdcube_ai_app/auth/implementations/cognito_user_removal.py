# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Delete one user of a Cognito user pool: block, sign out everywhere, delete.

The process's own AWS role makes the calls. It needs ``ListUsers``,
``AdminGetUser``, ``AdminDisableUser``, ``AdminUserGlobalSignOut`` and
``AdminDeleteUser`` on the pool, and nothing else.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

_SUBJECT = re.compile(r"[A-Za-z0-9-]{1,128}")


class CognitoUserRemover:
    def __init__(self, *, region: str, user_pool_id: str, client: Any | None = None) -> None:
        if not region or not user_pool_id:
            raise ValueError("the Cognito region and user pool are required")
        self._region = region
        self._pool = user_pool_id
        self._client = client

    def _cognito(self) -> Any:
        if self._client is None:
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "cognito-idp",
                region_name=self._region,
                config=Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 3}),
            )
        return self._client

    async def remove(self, subject: str) -> bool:
        """``True`` when the user was there, ``False`` when it was already gone.

        Safe to repeat after any failure.
        """
        if not _SUBJECT.fullmatch(str(subject or "")):
            raise ValueError("not a Cognito subject")
        return await asyncio.to_thread(self._remove, str(subject))

    def _remove(self, subject: str) -> bool:
        client = self._cognito()
        try:
            username = self._username(client, subject)
            client.admin_disable_user(UserPoolId=self._pool, Username=username)
            client.admin_user_global_sign_out(UserPoolId=self._pool, Username=username)
            client.admin_delete_user(UserPoolId=self._pool, Username=username)
        except client.exceptions.UserNotFoundException:
            return False
        return True

    def _username(self, client: Any, subject: str) -> str:
        # The username of somebody who came through Google or another provider
        # is not their subject, so it is looked up.
        found = client.list_users(
            UserPoolId=self._pool, Filter=f'sub = "{subject}"', Limit=1
        ).get("Users") or []
        if found:
            return str(found[0]["Username"])
        # The list may lag behind; for a pool's own user the subject answers too.
        return str(client.admin_get_user(UserPoolId=self._pool, Username=subject)["Username"])


__all__ = ["CognitoUserRemover"]
