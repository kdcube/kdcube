# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# storage/storage.py
"""
Knowledge Base storage backends for different storage systems.
"""
import os
import asyncio
import logging
import mimetypes
import shutil
import sys
from abc import ABC, abstractmethod
from contextlib import contextmanager
from datetime import datetime, UTC
from pathlib import Path
from typing import AsyncIterator, Optional, List, Dict, Any, Tuple
from urllib.parse import urlparse

from kdcube_ai_app.infra.aws.shared_clients import shared_async_client, shared_client
from kdcube_ai_app.storage.uri import local_file_uri_path

logger = logging.getLogger("KnowledgeBase.Storage")

mimetypes.add_type("application/json", ".json")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("application/wasm", ".wasm")


# Buckets this process has reached, each with the session arguments it was reached with.
_reachable_buckets: set[tuple[str, tuple[tuple[str, str], ...]]] = set()


class StorageUnavailableError(OSError):
    """The store could not answer, so nothing is known about the object.

    Distinct from FileNotFoundError, which means the object is absent: a missing
    bucket, a refused credential, a throttle, a timeout or a dropped connection
    must never read as data loss. The provider's exception is the ``__cause__``;
    ``retryable`` says whether the same call can succeed later unchanged.
    """

    def __init__(self, path: str, *, retryable: bool, code: str = ""):
        self.path = path
        self.retryable = retryable
        self.code = code
        kind = "retryable" if retryable else "not retryable"
        super().__init__(f"Storage unavailable for {path} ({code or 'no code'}, {kind})")


# S3 error codes. Absence of the key is the only thing a caller may read as "not there".
_S3_MISSING_KEY_CODES = frozenset({"NoSuchKey", "404", "NotFound"})
_S3_RETRYABLE_CODES = frozenset({
    "SlowDown", "Throttling", "ThrottlingException", "RequestLimitExceeded", "TooManyRequests",
    "RequestTimeout", "RequestTimeoutException", "InternalError", "ServiceUnavailable",
})


def _s3_failure(path: str, exc: BaseException) -> BaseException:
    """Classify a provider failure by its type and code, never by its text.

    A missing key becomes FileNotFoundError; a store that could not answer becomes
    StorageUnavailableError; anything else is returned unchanged so it raises as itself.
    """
    try:
        from botocore import exceptions as botocore_exceptions
    except ImportError:  # boto is optional; without it nothing here came from S3
        return exc
    if isinstance(exc, botocore_exceptions.ClientError):
        error = exc.response.get("Error") or {}
        code = str(error.get("Code") or "")
        status = int((exc.response.get("ResponseMetadata") or {}).get("HTTPStatusCode") or 0)
        if code in _S3_MISSING_KEY_CODES:
            return FileNotFoundError(f"{path} not found in S3")
        # NoSuchBucket is a 404 too, but it means the configured location is gone:
        # every object at once, a configuration failure rather than absence.
        retryable = code in _S3_RETRYABLE_CODES or status == 429 or status >= 500
        return StorageUnavailableError(path, retryable=retryable, code=code or str(status))
    if isinstance(exc, (botocore_exceptions.ConnectionError, botocore_exceptions.HTTPClientError)):
        # endpoint unreachable, connect or read timeout, connection closed
        return StorageUnavailableError(path, retryable=True, code=type(exc).__name__)
    if isinstance(exc, botocore_exceptions.NoCredentialsError):
        return StorageUnavailableError(path, retryable=False, code=type(exc).__name__)
    return exc


def _s3_precondition_failed(exc: BaseException) -> bool:
    """A conditional write lost to an existing key (If-None-Match), by code, never by text."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    code = str((response.get("Error") or {}).get("Code") or "")
    status = int((response.get("ResponseMetadata") or {}).get("HTTPStatusCode") or 0)
    return code in {"PreconditionFailed", "ConditionalRequestConflict"} or status == 412


def _raise_s3_failure(path: str, exc: BaseException):
    failure = _s3_failure(path, exc)
    if failure is exc:
        raise exc
    raise failure from exc


def _raise_undeleted(path: str, response: Any) -> None:
    """S3 answers a deletion of many keys with success and names in ``Errors`` those that are still there."""
    errors = (response or {}).get("Errors") or []
    if errors:
        code = str(errors[0].get("Code") or "")
        logger.error("%s object(s) under %s not deleted from S3 (%s)", len(errors), path, code or "no code")
        raise StorageUnavailableError(path, retryable=code in _S3_RETRYABLE_CODES, code=code)


def _raise_walk_error(error: OSError) -> None:
    """For os.walk, which leaves out a folder it cannot read without saying so."""
    raise error


def _remove_folder(folder: Path) -> None:
    """Remove a folder with all it holds, as much of it as possible; raise the first failure at the end.

    What another process removed meanwhile is gone, which is no failure.
    """
    failures: List[BaseException] = []

    def failed(_function, _path, error) -> None:
        error = error[1] if isinstance(error, tuple) else error
        if not isinstance(error, FileNotFoundError):
            failures.append(error)

    if sys.version_info >= (3, 12):
        shutil.rmtree(folder, onexc=failed)
    else:
        shutil.rmtree(folder, onerror=failed)
    if failures:
        raise failures[0]


class IStorageBackend(ABC):
    """Interface for storage backends."""

    @abstractmethod
    def exists(self, path: str) -> bool:
        """Whether a file or a folder is there. Raises when the store does not answer: False is only ever "not there"."""
        pass

    @abstractmethod
    def read_bytes(self, path: str) -> bytes:
        """Read raw bytes from storage."""
        pass

    @abstractmethod
    def write_bytes(self, path: str, data: bytes,  meta: Optional[dict] = None) -> None:
        """Write raw bytes to storage."""
        pass

    @abstractmethod
    def read_text(self, path: str, encoding: str = 'utf-8') -> str:
        """Read text from storage."""
        pass

    @abstractmethod
    def write_text(self, path: str, content: str, encoding: str = 'utf-8') -> None:
        """Write text to storage."""
        pass

    @abstractmethod
    def list_dir(self, path: str) -> List[str]:
        """The names directly under a folder; a folder that is not there is empty. Raises when the listing fails."""
        pass

    @abstractmethod
    def delete(self, path: str) -> None:
        """Delete a file or a folder with all it holds; one that is not there is no failure.

        Raises when anything could not be deleted, or when nothing is known about it.
        """
        pass

    @abstractmethod
    def get_size(self, path: str) -> int:
        """Get file size in bytes."""
        pass

    @abstractmethod
    def get_modified_time(self, path: str) -> datetime:
        """Get last modified time."""
        pass

    @abstractmethod
    def delete_tree(self, path: str) -> int:
        """
        Recursively delete everything under `path` and return the number of
        deleted objects (files/blobs). `path` may be a file or a logical directory.
        With a slash at its end it is only the directory: a file of the same name stays,
        which an object store can hold beside it.
        Raises as `delete` does: a returned number means that all of them are gone.
        """
        pass

    # ---------- Async convenience wrappers (default: run sync in a thread) ----------
    async def exists_a(self, path: str) -> bool:
        return await asyncio.to_thread(self.exists, path)

    async def read_bytes_a(self, path: str) -> bytes:
        return await asyncio.to_thread(self.read_bytes, path)

    async def iter_bytes_a(self, path: str, *, chunk_size: int = 1024 * 1024) -> AsyncIterator[bytes]:
        data = await self.read_bytes_a(path)
        if data:
            yield data

    async def write_bytes_a(self, path: str, data: bytes, meta: Optional[dict] = None) -> None:
        return await asyncio.to_thread(self.write_bytes, path, data, meta)

    async def create_bytes_a(self, path: str, data: bytes, meta: Optional[dict] = None) -> None:
        """Write only when nothing is stored at ``path``; otherwise raise FileExistsError.

        The refusal is atomic in every built-in backend, so two writers drawing the same key
        never silently replace each other. A backend without an atomic create does not
        pretend to have one.
        """
        raise NotImplementedError(f"{type(self).__name__} has no atomic create-only write")

    async def read_text_a(self, path: str, encoding: str = "utf-8") -> str:
        return await asyncio.to_thread(self.read_text, path, encoding)

    async def write_text_a(self, path: str, content: str, encoding: str = "utf-8") -> None:
        return await asyncio.to_thread(self.write_text, path, content, encoding)

    async def list_dir_a(self, path: str) -> List[str]:
        return await asyncio.to_thread(self.list_dir, path)

    async def delete_a(self, path: str) -> None:
        return await asyncio.to_thread(self.delete, path)

    async def get_size_a(self, path: str) -> int:
        return await asyncio.to_thread(self.get_size, path)

    async def get_modified_time_a(self, path: str) -> datetime:
        return await asyncio.to_thread(self.get_modified_time, path)

    async def get_modified_time_utc_a(self, path: str) -> datetime:
        """Return an aware UTC timestamp. Naive filesystem times are local."""
        return (await self.get_modified_time_a(path)).astimezone(UTC)

    def list_with_prefix(self, path: str, prefix: str) -> List[str]:
        """
        List files in a directory that start with the given prefix.

        Args:
            path: Directory path to search in
            prefix: Filename prefix to filter by (e.g., "cb|user-123|")

        Returns:
            List of filenames (not full paths) that match the prefix.
            Raises when the listing fails.
        """
        pass

    async def list_with_prefix_a(self, path: str, prefix: str) -> List[str]:
        """Async version of list_with_prefix"""
        return await asyncio.to_thread(self.list_with_prefix, path, prefix)

    def list_files(self, path: str) -> List[Tuple[str, int]]:
        """Every file under `path`, recursively, as (path, size in bytes), sorted by path.

        Paths are in the form the other methods take. Nothing under `path` is an
        empty list; a listing that fails raises (it never returns a partial or
        empty answer), because a caller deletes by this list.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot list files recursively")

    async def list_files_a(self, path: str) -> List[Tuple[str, int]]:
        return await asyncio.to_thread(self.list_files, path)

    async def delete_tree_a(self, path: str) -> int:
        """
        Async version of delete_tree. Backends can override with a native async
        implementation; default falls back to running the sync one in a thread.
        """
        return await asyncio.to_thread(self.delete_tree, path)

class LocalFileSystemBackend(IStorageBackend):
    """Local filesystem storage backend."""

    def __init__(self, base_path: str):
        self.base_path = Path(base_path).resolve()
        # Ensure base directory exists
        self.base_path.mkdir(parents=True, exist_ok=True)

    def _resolve_path(self, path: str) -> Path:
        """Resolve a path relative to the base path."""
        resolved = (self.base_path / path).resolve()
        # Security check - ensure path is within base directory
        if not str(resolved).startswith(str(self.base_path)):
            raise ValueError(f"Path {path} is outside base directory")
        return resolved

    def exists(self, path: str) -> bool:
        return self._resolve_path(path).exists()

    def read_bytes(self, path: str) -> bytes:
        return self._resolve_path(path).read_bytes()

    async def iter_bytes_a(self, path: str, *, chunk_size: int = 1024 * 1024) -> AsyncIterator[bytes]:
        resolved = self._resolve_path(path)
        size = max(1, int(chunk_size or 1024 * 1024))
        with resolved.open("rb") as fh:
            while True:
                chunk = await asyncio.to_thread(fh.read, size)
                if not chunk:
                    break
                yield chunk

    def write_bytes(self, path: str, data: bytes,  meta: Optional[dict] = None) -> None:
        resolved = self._resolve_path(path)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_bytes(data)

    def _create_bytes(self, path: str, data: bytes) -> None:
        resolved = self._resolve_path(path)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        with open(resolved, "xb") as handle:  # O_CREAT | O_EXCL: FileExistsError when taken
            handle.write(data)

    async def create_bytes_a(self, path: str, data: bytes, meta: Optional[dict] = None) -> None:
        await asyncio.to_thread(self._create_bytes, path, data)

    def read_text(self, path: str, encoding: str = 'utf-8') -> str:
        return self._resolve_path(path).read_text(encoding=encoding)

    def write_text(self, path: str, content: str, encoding: str = 'utf-8') -> None:
        resolved = self._resolve_path(path)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(content, encoding=encoding)

    def list_dir(self, path: str) -> List[str]:
        resolved = self._resolve_path(path)
        if not resolved.is_dir():
            return []
        return [item.name for item in resolved.iterdir()]

    def delete(self, path: str) -> None:
        resolved = self._resolve_path(path)
        if resolved.is_file():
            resolved.unlink(missing_ok=True)
        elif resolved.is_dir():
            _remove_folder(resolved)

    def get_size(self, path: str) -> int:
        return self._resolve_path(path).stat().st_size

    def get_modified_time(self, path: str) -> datetime:
        return datetime.fromtimestamp(self._resolve_path(path).stat().st_mtime)

    def list_with_prefix(self, path: str, prefix: str) -> List[str]:
        """
        List files in a directory that start with the given prefix.
        Much more efficient than list_dir() + filter for large directories.
        """
        resolved = self._resolve_path(path)
        if not resolved.is_dir():
            return []

        # Not glob: it leaves out a folder it cannot read without saying so.
        return [item.name for item in resolved.iterdir() if item.name.startswith(prefix) and item.is_file()]

    def list_files(self, path: str) -> List[Tuple[str, int]]:
        resolved = self._resolve_path(path)
        if resolved.is_file():
            return [(str(path).strip("/"), resolved.stat().st_size)]
        if not resolved.is_dir():
            return []
        out = []
        for root, _dirs, files in os.walk(resolved, onerror=_raise_walk_error):
            for name in files:
                full = Path(root) / name
                out.append((str(full.relative_to(self.base_path)), full.stat().st_size))
        return sorted(out)

    def delete_tree(self, path: str) -> int:
        """
        Recursively delete everything under `path` (file or directory)
        and return the number of files deleted.

        This is used by higher layers (e.g. ConversationStore._delete_tree)
        when they need stats about how many blobs were removed.
        """
        resolved = self._resolve_path(path)
        if not resolved.exists():
            return 0

        # Single file: just delete and return 1
        if resolved.is_file():
            if path.endswith("/"):
                return 0
            resolved.unlink(missing_ok=True)
            return 1

        # Directory: count files first, then delete the whole tree
        count = 0
        for _root, _dirs, files in os.walk(resolved):
            count += len(files)

        _remove_folder(resolved)
        return count


class S3StorageBackend(IStorageBackend):
    """Amazon S3 storage backend."""

    def __init__(self, bucket_name: str, prefix: str = "",
                 aws_access_key_id: Optional[str] = None,
                 aws_secret_access_key: Optional[str] = None,
                 region_name: Optional[str] = None,
                 profile_name: Optional[str] = None,
                 skip_bucket_check: bool = False):
        # try:
        #    import boto3
        #    from botocore.exceptions import NoCredentialsError, ClientError
        # except ImportError:
        #    raise ImportError("boto3 is required for S3 storage backend. Install with: pip install boto3")

        self.bucket_name = bucket_name
        self.prefix = prefix.rstrip('/') + '/' if prefix else ''

        # Initialize S3 client
        session_kwargs = {}
        # Keep for async session reuse
        self._aws_access_key_id = aws_access_key_id
        self._aws_secret_access_key = aws_secret_access_key
        self._profile_name = profile_name
        self._region_name = region_name

        if aws_access_key_id:
            session_kwargs['aws_access_key_id'] = aws_access_key_id
        if aws_secret_access_key:
            session_kwargs['aws_secret_access_key'] = aws_secret_access_key
        if region_name:
            session_kwargs['region_name'] = region_name
        if profile_name:
            session_kwargs['profile_name'] = profile_name

        self.s3_client = self._create_s3_client(session_kwargs)

        # Test connection (can be skipped for testing), once per process: a backend is built often, on the event loop,
        # and this call waits for the network. Only a success is remembered; a failure is tried again.
        checked = (bucket_name, tuple(sorted(session_kwargs.items())))
        if not skip_bucket_check and checked not in _reachable_buckets:
            try:
                self.s3_client.head_bucket(Bucket=bucket_name)
            except Exception as e:
                raise ConnectionError(f"Cannot connect to S3 bucket {bucket_name}: {e}")
            _reachable_buckets.add(checked)

    def _create_s3_client(self, session_kwargs):
        """The process's S3 client - separated for easier testing."""
        try:
            return shared_client("s3", **session_kwargs)
        except ImportError:
            raise ImportError("boto3 is required for S3 storage backend. Install with: pip install boto3")

    # ---------- Async (native) client helpers ----------
    def _build_async_session_kwargs(self) -> dict:
        # mirror sync creds/region config
        return {
            k: v for k, v in dict(
                aws_access_key_id=getattr(self, "_aws_access_key_id", None),
                aws_secret_access_key=getattr(self, "_aws_secret_access_key", None),
                region_name=getattr(self, "_region_name", None),
                profile_name=getattr(self, "_profile_name", None),
            ).items() if v
        }

    async def _get_async_client(self):
        # The event loop's kept client; the ``async with`` blocks below don't close it.
        return shared_async_client("s3", **self._build_async_session_kwargs())

    def _get_s3_key(self, path: str) -> str:
        """Convert local path to S3 key."""
        # Normalize path separators
        path = path.replace('\\', '/')
        return self.prefix + path.lstrip('/')

    def _prefix_exists(self, path: str) -> bool:
        try:
            resp = self.s3_client.list_objects(Bucket=self.bucket_name, Prefix=path, Delimiter='/', MaxKeys=1)
        except Exception as e:
            _raise_s3_failure(path, e)
        return 'Contents' in resp or ('CommonPrefixes' in resp and len(resp['CommonPrefixes']) > 0)

    def exists(self, path: str) -> bool:
        s3_key = self._get_s3_key(path)
        if s3_key.endswith('/'):
            return self._prefix_exists(s3_key)
        try:
            self.s3_client.head_object(Bucket=self.bucket_name, Key=self._get_s3_key(path))
            return True
        except Exception as e:
            if not isinstance(_s3_failure(path, e), FileNotFoundError):
                _raise_s3_failure(path, e)
        # no such object: it may be a folder
        return self._prefix_exists(s3_key + '/')

    def read_bytes(self, path: str) -> bytes:
        try:
            response = self.s3_client.get_object(Bucket=self.bucket_name, Key=self._get_s3_key(path))
            return response['Body'].read()
        except Exception as e:
            _raise_s3_failure(path, e)

    def write_bytes(self, path: str, data: bytes, meta: Optional[dict] = None) -> None:
        # No meta is an empty one: write_text, file_staging and AIBundleStorage pass none.
        meta = meta if isinstance(meta, dict) else {}
        try:
            key = self._get_s3_key(path)
            put_kwargs: Dict[str, Any] = {
                "Bucket": self.bucket_name,
                "Key": key,
                "Body": data,
            }
            content_type = None
            if meta:
                content_type = (
                        meta.get("ContentType")
                        or meta.get("content_type")
                        or meta.get("mime")
                        or meta.get("mime_type")
                )
                if content_type is not None and not isinstance(content_type, str):
                    logger.warning(
                        "S3 write_bytes: invalid ContentType %r for path %s; dropping",
                        content_type,
                        path,
                    )
                    content_type = None
            if not content_type:
                guessed_type, guessed_encoding = mimetypes.guess_type(path)
                if guessed_type:
                    content_type = guessed_type
                if guessed_encoding:
                    put_kwargs["ContentEncoding"] = guessed_encoding  # e.g., "gzip"

            if content_type:
                put_kwargs["ContentType"] = content_type

            header_names = [
                "ContentEncoding",
                "CacheControl",
                "ContentDisposition",
                "ContentLanguage",
                "Expires",  # can be datetime or RFC 1123 string
                "ACL",          # optional if you want to allow this
                "StorageClass", # e.g., "STANDARD_IA"
            ]
            if meta:
                for name in header_names:
                    if name in meta:
                        put_kwargs[name] = meta[name]
                    elif name.lower() in meta:
                        put_kwargs[name] = meta[name.lower()]

            # Merge/derive custom metadata
            metadata: Dict[str, str] = {}
            if isinstance(meta.get("Metadata"), dict):
                metadata.update({str(k): str(v) for k, v in meta["Metadata"].items()})

            reserved = set(
                ["ContentType", "content_type", "mime", "mime_type"]
                + header_names
                + ["Metadata"]
            )
            leftovers = {k: v for k, v in meta.items() if k not in reserved}
            if leftovers:
                # S3 requires str values for Metadata
                metadata.update({str(k): str(v) for k, v in leftovers.items()})

            if metadata:
                put_kwargs["Metadata"] = metadata

            self.s3_client.put_object(**put_kwargs)
        except Exception as e:
            failure = _s3_failure(path, e)
            if isinstance(failure, StorageUnavailableError):
                raise failure from e  # the store did not answer: retryable or not, never "missing"
            raise IOError(f"Cannot write {path} to S3: {e}") from e

    def read_text(self, path: str, encoding: str = 'utf-8') -> str:
        return self.read_bytes(path).decode(encoding)

    def write_text(self, path: str, content: str, encoding: str = 'utf-8') -> None:
        self.write_bytes(path, content.encode(encoding))

    def list_dir(self, path: str) -> List[str]:
        try:
            prefix = self._get_s3_key(path).rstrip('/') + '/'
            items = []
            continuation_token = None

            # Handle pagination
            while True:
                list_kwargs = {
                    'Bucket': self.bucket_name,
                    'Prefix': prefix,
                    'Delimiter': '/'
                }

                if continuation_token:
                    list_kwargs['ContinuationToken'] = continuation_token

                response = self.s3_client.list_objects_v2(**list_kwargs)

                # Add subdirectories
                for prefix_info in response.get('CommonPrefixes', []):
                    dir_name = prefix_info['Prefix'][len(prefix):].rstrip('/')
                    if dir_name:
                        items.append(dir_name)

                # Add files
                for obj in response.get('Contents', []):
                    file_name = obj['Key'][len(prefix):]
                    if file_name and '/' not in file_name:
                        items.append(file_name)

                # Check if there are more pages
                if response.get('IsTruncated'):
                    continuation_token = response.get('NextContinuationToken')
                else:
                    break

            return items
        except Exception as e:
            _raise_s3_failure(path, e)

    def delete(self, path: str) -> None:
        try:
            s3_key = self._get_s3_key(path)

            # Check if it's a "directory" (prefix with objects)
            objects_to_delete = []
            continuation_token = None

            # Handle pagination for listing objects to delete
            while True:
                list_kwargs = {
                    'Bucket': self.bucket_name,
                    'Prefix': s3_key.rstrip('/') + '/'
                }

                if continuation_token:
                    list_kwargs['ContinuationToken'] = continuation_token

                response = self.s3_client.list_objects_v2(**list_kwargs)

                # Collect objects to delete
                for obj in response.get('Contents', []):
                    objects_to_delete.append({'Key': obj['Key']})

                # Check if there are more pages
                if response.get('IsTruncated'):
                    continuation_token = response.get('NextContinuationToken')
                else:
                    break

            if objects_to_delete:
                # Delete objects in batches (S3 allows max 1000 per batch)
                batch_size = 1000
                for i in range(0, len(objects_to_delete), batch_size):
                    batch = objects_to_delete[i:i + batch_size]
                    _raise_undeleted(path, self.s3_client.delete_objects(
                        Bucket=self.bucket_name,
                        Delete={'Objects': batch}
                    ))
            else:
                self.s3_client.delete_object(Bucket=self.bucket_name, Key=s3_key)
        except Exception as e:
            if not isinstance(_s3_failure(path, e), FileNotFoundError):
                _raise_s3_failure(path, e)

    def get_size(self, path: str) -> int:
        try:
            response = self.s3_client.head_object(Bucket=self.bucket_name, Key=self._get_s3_key(path))
            return response['ContentLength']
        except Exception as e:
            _raise_s3_failure(path, e)

    def get_modified_time(self, path: str) -> datetime:
        try:
            response = self.s3_client.head_object(Bucket=self.bucket_name, Key=self._get_s3_key(path))
            return response['LastModified'].replace(tzinfo=None)  # Remove timezone for consistency
        except Exception as e:
            _raise_s3_failure(path, e)

    # ---------- Native async overrides (no threads) ----------
    async def exists_a(self, path: str) -> bool:
        key = self._get_s3_key(path)
        async with (await self._get_async_client()) as s3:
            if not key.endswith("/"):
                try:
                    await s3.head_object(Bucket=self.bucket_name, Key=key)
                    return True
                except Exception as e:
                    if not isinstance(_s3_failure(path, e), FileNotFoundError):
                        _raise_s3_failure(path, e)
                key += "/"  # no such object: it may be a folder
            try:
                paginator = s3.get_paginator("list_objects_v2")
                async for page in paginator.paginate(Bucket=self.bucket_name, Prefix=key, Delimiter="/", PaginationConfig={"MaxItems": 1}):
                    if page.get("KeyCount", 0) > 0:
                        return True
                return False
            except Exception as e:
                _raise_s3_failure(path, e)

    async def read_bytes_a(self, path: str) -> bytes:
        key = self._get_s3_key(path)
        async with (await self._get_async_client()) as s3:
            try:
                resp = await s3.get_object(Bucket=self.bucket_name, Key=key)
                body = resp["Body"]
                try:
                    return await body.read()
                finally:
                    body.close()
            except Exception as e:
                _raise_s3_failure(path, e)

    async def iter_bytes_a(self, path: str, *, chunk_size: int = 1024 * 1024) -> AsyncIterator[bytes]:
        key = self._get_s3_key(path)
        size = max(1, int(chunk_size or 1024 * 1024))
        async with (await self._get_async_client()) as s3:
            try:
                resp = await s3.get_object(Bucket=self.bucket_name, Key=key)
                body = resp["Body"]
                try:
                    while True:
                        chunk = await body.read(size)
                        if not chunk:
                            break
                        yield chunk
                finally:
                    # A download left halfway gives its connection back; the kept client doesn't do it.
                    body.close()
            except Exception as e:
                _raise_s3_failure(path, e)

    async def create_bytes_a(self, path: str, data: bytes, meta: Optional[dict] = None) -> None:
        await self.write_bytes_a(path, data, meta, _create_only=True)

    async def write_bytes_a(self, path: str, data: bytes, meta: Optional[dict] = None, *,
                            _create_only: bool = False) -> None:
        key = self._get_s3_key(path)
        put_kwargs: Dict[str, Any] = {
            "Bucket": self.bucket_name,
            "Key": key,
            "Body": data,
        }
        if _create_only:
            put_kwargs["IfNoneMatch"] = "*"  # S3 conditional write: refused when the key exists
        # Copy of your sync metadata logic
        content_type = None
        if meta and isinstance(meta, dict):
            content_type = (
                    meta.get("ContentType")
                    or meta.get("content_type")
                    or meta.get("mime")
                    or meta.get("mime_type")
            )
            if content_type is not None and not isinstance(content_type, str):
                logger.warning(
                    "S3 write_bytes_a: invalid ContentType %r for path %s; dropping",
                    content_type,
                    path,
                )
                content_type = None
        if not content_type:
            guessed_type, guessed_encoding = mimetypes.guess_type(path)
            if guessed_type:
                content_type = guessed_type
            if guessed_encoding:
                put_kwargs["ContentEncoding"] = guessed_encoding

        if content_type:
            put_kwargs["ContentType"] = content_type

        header_names = [
            "ContentEncoding",
            "CacheControl",
            "ContentDisposition",
            "ContentLanguage",
            "Expires",
            "ACL",
            "StorageClass",
        ]

        if meta and isinstance(meta, dict):
            for name in header_names:
                if name in meta:
                    put_kwargs[name] = meta[name]
                elif name.lower() in meta:
                    put_kwargs[name] = meta[name.lower()]

            metadata: Dict[str, str] = {}
            if isinstance(meta.get("Metadata"), dict):
                metadata.update({str(k): str(v) for k, v in meta["Metadata"].items()})

            reserved = set(["ContentType", "content_type", "mime", "mime_type"] + header_names + ["Metadata"])
            leftovers = {k: v for k, v in meta.items() if k not in reserved}
            if leftovers:
                metadata.update({str(k): str(v) for k, v in leftovers.items()})

            if metadata:
                put_kwargs["Metadata"] = metadata

        async with (await self._get_async_client()) as s3:
            try:
                await s3.put_object(**put_kwargs)
            except Exception as e:
                if _create_only and _s3_precondition_failed(e):
                    raise FileExistsError(f"{path} already exists in S3") from e
                failure = _s3_failure(path, e)
                if isinstance(failure, StorageUnavailableError):
                    raise failure from e
                raise IOError(f"Cannot write {path} to S3: {e}") from e

    async def read_text_a(self, path: str, encoding: str = "utf-8") -> str:
        data = await self.read_bytes_a(path)
        return data.decode(encoding)

    async def write_text_a(self, path: str, content: str, encoding: str = "utf-8") -> None:
        await self.write_bytes_a(path, content.encode(encoding))

    async def list_dir_a(self, path: str) -> List[str]:
        prefix = self._get_s3_key(path).rstrip("/") + "/"
        items: List[str] = []
        async with (await self._get_async_client()) as s3:
            try:
                paginator = s3.get_paginator("list_objects_v2")
                async for page in paginator.paginate(Bucket=self.bucket_name, Prefix=prefix, Delimiter="/"):
                    for p in page.get("CommonPrefixes", []):
                        dir_name = p["Prefix"][len(prefix):].rstrip("/")
                        if dir_name:
                            items.append(dir_name)
                    for obj in page.get("Contents", []):
                        file_name = obj["Key"][len(prefix):]
                        if file_name and "/" not in file_name:
                            items.append(file_name)
                return items
            except Exception as e:
                _raise_s3_failure(path, e)

    async def delete_a(self, path: str) -> None:
        key = self._get_s3_key(path)
        async with (await self._get_async_client()) as s3:
            try:
                # Collect children (if prefix)
                prefix = key.rstrip("/") + "/"
                paginator = s3.get_paginator("list_objects_v2")
                to_delete: List[Dict[str, str]] = []
                async for page in paginator.paginate(Bucket=self.bucket_name, Prefix=prefix):
                    for obj in page.get("Contents", []):
                        to_delete.append({"Key": obj["Key"]})

                if to_delete:
                    # Delete in batches of 1000
                    for i in range(0, len(to_delete), 1000):
                        batch = {"Objects": to_delete[i:i + 1000]}
                        _raise_undeleted(path, await s3.delete_objects(Bucket=self.bucket_name, Delete=batch))
                else:
                    await s3.delete_object(Bucket=self.bucket_name, Key=key)
            except Exception as e:
                if not isinstance(_s3_failure(path, e), FileNotFoundError):
                    _raise_s3_failure(path, e)

    async def get_size_a(self, path: str) -> int:
        key = self._get_s3_key(path)
        async with (await self._get_async_client()) as s3:
            try:
                head = await s3.head_object(Bucket=self.bucket_name, Key=key)
                return int(head["ContentLength"])
            except Exception as e:
                _raise_s3_failure(path, e)

    async def get_modified_time_a(self, path: str) -> datetime:
        return (await self._read_modified_time_a(path)).replace(tzinfo=None)

    async def get_modified_time_utc_a(self, path: str) -> datetime:
        lm = await self._read_modified_time_a(path)
        return lm.astimezone(UTC) if lm.utcoffset() is not None else lm.replace(tzinfo=UTC)

    async def _read_modified_time_a(self, path: str) -> datetime:
        key = self._get_s3_key(path)
        async with (await self._get_async_client()) as s3:
            try:
                head = await s3.head_object(Bucket=self.bucket_name, Key=key)
                return head["LastModified"]
            except Exception as e:
                _raise_s3_failure(path, e)

    def list_with_prefix(self, path: str, prefix: str) -> List[str]:
        """
        List files in S3 directory that start with the given prefix.
        Uses S3's native prefix filtering for efficiency.
        """
        # Build the full S3 prefix
        dir_prefix = self._get_s3_key(path).rstrip("/") + "/"
        full_prefix = dir_prefix + prefix

        items: List[str] = []

        try:
            paginator = self.s3_client.get_paginator('list_objects_v2')
            for page in paginator.paginate(Bucket=self.bucket_name, Prefix=full_prefix):
                for obj in page.get('Contents', []):
                    # Extract just the filename (not the full key)
                    full_key = obj['Key']
                    if full_key.startswith(dir_prefix):
                        filename = full_key[len(dir_prefix):]
                        # Only include files directly in this directory (no subdirs)
                        if '/' not in filename:
                            items.append(filename)
            return items
        except Exception as e:
            _raise_s3_failure(path, e)


    # =============================================================================
    # S3StorageBackend async implementation
    # =============================================================================

    async def list_with_prefix_a(self, path: str, prefix: str) -> List[str]:
        """
        Async version - list files in S3 directory that start with the given prefix.
        Uses S3's native prefix filtering for efficiency.
        """
        dir_prefix = self._get_s3_key(path).rstrip("/") + "/"
        full_prefix = dir_prefix + prefix

        items: List[str] = []

        async with (await self._get_async_client()) as s3:
            try:
                paginator = s3.get_paginator('list_objects_v2')
                async for page in paginator.paginate(Bucket=self.bucket_name, Prefix=full_prefix):
                    for obj in page.get('Contents', []):
                        full_key = obj['Key']
                        if full_key.startswith(dir_prefix):
                            filename = full_key[len(dir_prefix):]
                            # Only include files directly in this directory (no subdirs)
                            if '/' not in filename:
                                items.append(filename)
                return items
            except Exception as e:
                _raise_s3_failure(path, e)

    def list_files(self, path: str) -> List[Tuple[str, int]]:
        # Raises on a failed page: an empty answer would read as "nothing to delete".
        prefix = self._get_s3_key(path).rstrip("/") + "/"
        out: List[Tuple[str, int]] = []
        try:
            paginator = self.s3_client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket_name, Prefix=prefix):
                for obj in page.get("Contents", []):
                    out.append((obj["Key"][len(self.prefix):], int(obj.get("Size") or 0)))
        except Exception as e:
            _raise_s3_failure(path, e)
        return sorted(out)

    def delete_tree(self, path: str) -> int:
        """
        Recursively delete all S3 objects whose key starts with the given path
        (treated as a logical 'directory') and return the number of objects deleted.

        Without a slash at its end, the path may also be a single object, which goes too.

        We explicitly *count* the objects by listing before deleting.
        """
        # Treat `path` as a logical directory/prefix
        prefix = self._get_s3_key(path).rstrip("/") + "/"

        objects_to_delete: List[Dict[str, str]] = []
        continuation_token = None
        deleted_count = 0

        try:
            while True:
                list_kwargs: Dict[str, Any] = {
                    "Bucket": self.bucket_name,
                    "Prefix": prefix,
                }
                if continuation_token:
                    list_kwargs["ContinuationToken"] = continuation_token

                response = self.s3_client.list_objects_v2(**list_kwargs)
                contents = response.get("Contents", [])

                for obj in contents:
                    objects_to_delete.append({"Key": obj["Key"]})
                    deleted_count += 1

                if response.get("IsTruncated"):
                    continuation_token = response.get("NextContinuationToken")
                else:
                    break

            key = prefix[:-1]
            if key and not path.endswith("/"):
                try:
                    self.s3_client.head_object(Bucket=self.bucket_name, Key=key)
                except Exception as e:
                    if not isinstance(_s3_failure(path, e), FileNotFoundError):
                        raise
                else:
                    objects_to_delete.append({"Key": key})
                    deleted_count += 1

            # Perform deletion in batches of 1000
            if objects_to_delete:
                batch_size = 1000
                for i in range(0, len(objects_to_delete), batch_size):
                    batch = {"Objects": objects_to_delete[i:i + batch_size]}
                    _raise_undeleted(path, self.s3_client.delete_objects(
                        Bucket=self.bucket_name,
                        Delete=batch,
                    ))
            return deleted_count

        except Exception as e:
            _raise_s3_failure(path, e)

def create_storage_backend(storage_uri: str, **kwargs) -> IStorageBackend:
    """Factory function to create storage backends from URI."""
    parsed = urlparse(storage_uri)

    if parsed.scheme == 'file' or not parsed.scheme:
        # Local filesystem
        path = (
            local_file_uri_path(storage_uri) or storage_uri
            if parsed.scheme == 'file'
            else parsed.path or storage_uri
        )
        return LocalFileSystemBackend(path)

    elif parsed.scheme == 's3':
        # S3 storage
        bucket_name = parsed.netloc
        prefix = parsed.path.lstrip('/') if parsed.path else ''

        return S3StorageBackend(
            bucket_name=bucket_name,
            prefix=prefix,
            **kwargs
        )

    else:
        raise ValueError(f"Unsupported storage scheme: {parsed.scheme}")


class InMemoryObject:
    def __init__(self, key: str, data: bytes):
        self.__key = key
        self.__data = data
        self.__modified = datetime.now(UTC)

    @property
    def key(self):
        return self.__key

    @property
    def data(self) -> bytes:
        return self.__data

    @property
    def data_size(self):
        return len(self.data)

    @property
    def modified(self):
        return self.__modified

import threading
class InMemoryStorageBackend(IStorageBackend):
    """In-memory storage backend."""

    def __init__(self, max_total_size: Optional[int] = None, max_file_size: Optional[int] = None) -> None:
        self.max_total_size = max_total_size
        self.max_file_size = max_file_size
        self.__fs_objects: Dict[str, InMemoryObject] = {}
        self.__lock = threading.RLock()
        self.__total_size = 0

    # @contextmanager
    # def __with_lock(self):
    #     try:
    #         yield self.__lock.acquire()
    #     finally:
    #         if self.__lock is not None and self.__lock.locked():
    #             self.__lock.release()
    @contextmanager
    def __with_lock(self):
        self.__lock.acquire()
        try:
            yield
        finally:
            self.__lock.release()

    def __prefix_exists(self, path: str) -> bool:
        return any(k.startswith(path) for k in self.__fs_objects.keys())

    def exists(self, path: str) -> bool:
        with self.__with_lock():
            if path.endswith('/'):
                return self.__prefix_exists(path)
            if path in self.__fs_objects:
                return True
        return self.__prefix_exists(path + '/')


    def read_bytes(self, path: str) -> bytes:
        with self.__with_lock():
            if path in self.__fs_objects:
                return self.__fs_objects[path].data
        raise FileNotFoundError(f"{path} not found in storage")

    async def create_bytes_a(self, path: str, data: bytes, meta: Optional[dict] = None) -> None:
        self.write_bytes(path, data, meta, _create_only=True)

    def write_bytes(self, path: str, data: bytes,  meta: Optional[dict] = None, *, _create_only: bool = False) -> None:
        if path.endswith('/'):
            raise ValueError(f"{path} is a directory")
        if self.max_file_size and len(data) > self.max_file_size:
            raise ValueError(f"Max size of a file exceeded: {self.max_file_size}")
        if self.max_total_size and self.__total_size + len(data) > self.max_total_size:
            raise ValueError(f"Max size of file system exceeded: {self.max_total_size} ")
        with self.__with_lock():
            if _create_only and path in self.__fs_objects:
                raise FileExistsError(f"{path} already exists in storage")
            self.__fs_objects[path] = InMemoryObject(path, data)
            self.__total_size += len(data)

    def read_text(self, path: str, encoding: str = 'utf-8') -> str:
        return self.read_bytes(path).decode(encoding)

    def write_text(self, path: str, content: str, encoding: str = 'utf-8') -> None:
        self.write_bytes(path, content.encode(encoding))

    def list_dir(self, path: str) -> List[str]:
        prefix = path if path.endswith('/') else path + '/'
        with self.__with_lock():
            keys = list(filter(lambda k: k.startswith(prefix), self.__fs_objects.keys()))
            other_objects = set()
            def p(k:str):
                no_prefix = k.removeprefix(prefix)
                parts = no_prefix.split('/', maxsplit=1)
                if len(parts) > 1:
                    other_objects.add(prefix + parts[0])
                    return False
                return True
            files = list(filter(p, keys))
            return files + list(other_objects)

    def delete(self, path: str) -> None:
        """
        Delete a file or a whole subtree (prefix) from the in-memory storage.

        Behaves like LocalFileSystemBackend.delete and S3StorageBackend.delete:
        - If `path` is an exact file key, remove that file.
        - Additionally, remove all keys that start with `path + '/'`
          (i.e., treat `path` as a directory/prefix).
        """
        with self.__with_lock():
            # 1) delete exact file, if present
            obj = self.__fs_objects.pop(path, None)
            if obj is not None:
                self.__total_size -= obj.data_size

            # 2) delete everything under this "directory" prefix
            prefix = path if path.endswith('/') else path + '/'
            keys_to_delete = [k for k in self.__fs_objects.keys() if k.startswith(prefix)]

            for k in keys_to_delete:
                obj = self.__fs_objects.pop(k, None)
                if obj is not None:
                    self.__total_size -= obj.data_size

    def get_size(self, path: str) -> int:
        with self.__with_lock():
            if path in self.__fs_objects:
                return self.__fs_objects[path].data_size
        raise FileNotFoundError(f"{path} not found in storage")

    def get_modified_time(self, path: str) -> datetime:
        with self.__with_lock():
            if path in self.__fs_objects:
                return self.__fs_objects[path].modified
        raise FileNotFoundError(f"{path} not found in storage")

    def list_with_prefix(self, path: str, prefix: str) -> List[str]:
        """
        List files in memory storage that start with the given prefix.
        """
        dir_prefix = path if path.endswith('/') else path + '/'

        with self.__with_lock():
            matching_files = []
            for key in self.__fs_objects.keys():
                if key.startswith(dir_prefix):
                    filename = key[len(dir_prefix):]
                    # Only files directly in this directory (no subdirs)
                    if '/' not in filename and filename.startswith(prefix):
                        matching_files.append(filename)
            return matching_files

    def list_files(self, path: str) -> List[Tuple[str, int]]:
        prefix = path if path.endswith("/") else path + "/"
        with self.__with_lock():
            return sorted((k, o.data_size) for k, o in self.__fs_objects.items()
                          if k.startswith(prefix) or k == path)

    def delete_tree(self, path: str) -> int:
        """
        Delete a file or a whole subtree (prefix) from the in-memory storage
        and return the number of objects deleted.

        - Deletes the exact `path` key if present.
        - Deletes all keys that start with `path + '/'`.
        """
        with self.__with_lock():
            deleted_count = 0

            # Collect all keys under the prefix first (so we can count BEFORE deleting)
            prefix = path if path.endswith("/") else path + "/"
            keys_to_delete = [k for k in self.__fs_objects.keys() if k.startswith(prefix)]

            # Delete all children under path/
            for k in keys_to_delete:
                obj = self.__fs_objects.pop(k, None)
                if obj is not None:
                    self.__total_size -= obj.data_size
                    deleted_count += 1

            # Also delete the exact key `path` if it exists and wasn't already included
            if path in self.__fs_objects:
                obj = self.__fs_objects.pop(path)
                self.__total_size -= obj.data_size
                deleted_count += 1

            return deleted_count
