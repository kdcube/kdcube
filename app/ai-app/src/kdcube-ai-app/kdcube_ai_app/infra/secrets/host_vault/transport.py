# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Mutual-TLS transport for the host vault: stdlib ``ssl`` + HTTP/1.1 JSON.

Server: requires a client certificate chained to the host CA
(``CERT_REQUIRED``), hands the verified peer certificate to the service.
Client: presents the deployment certificate and key, verifies the vault's
server certificate against the same CA, sends one JSON request per POST.

What the transport does NOT do: it never trusts a header, a deployment id in
the body, the socket address, or a bearer as identity. A caller bearer sent
in ``Authorization`` is ignored; the only identity input is the TLS peer
certificate, and the service still consults the live trust registry for it.
"""

from __future__ import annotations

import json
import socket
import ssl
import threading
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from kdcube_ai_app.infra.secrets.host_vault.protocol import (
    ErrorCode,
    VaultError,
    VaultRequest,
    VaultResponse,
)

VAULT_PATH = "/v1/vault"
MAX_BODY_BYTES = 256 * 1024
SERVER_CERT_WARNING_DAYS = 30
X509_V_ERR_CERT_HAS_EXPIRED = 10  # OpenSSL verify code


def server_certificate_status(peer_cert: dict[str, Any], *, now: float | None = None,
                              warning_days: int = SERVER_CERT_WARNING_DAYS) -> dict[str, Any]:
    """Expiry of a verified peer certificate (``SSLSocket.getpeercert()``):
    ``not_after`` (ISO 8601 UTC), ``days_left`` and ``code``: ``ok``,
    ``expiring`` (within ``warning_days``) or ``expired``. Read from the TLS
    handshake, so the vault protocol and its answers stay unchanged."""
    return expiry_status(float(ssl.cert_time_to_seconds(peer_cert["notAfter"])), now=now,
                         warning_days=warning_days)


def client_certificate_status(cert_file: Path, *, now: float | None = None,
                              warning_days: int = SERVER_CERT_WARNING_DAYS) -> dict[str, Any]:
    """Expiry of the client certificate this broker presents, read from its
    own identity file (public certificate only, never the key). Reading it
    locally is exact; a vault's TLS alert text is not."""
    from kdcube_ai_app.infra.secrets.host_vault.identity import certificate_not_after

    not_after = certificate_not_after(Path(cert_file).read_bytes()).timestamp()
    return expiry_status(not_after, now=now, warning_days=warning_days)


def expiry_status(not_after: float, *, now: float | None = None,
                  warning_days: int = SERVER_CERT_WARNING_DAYS) -> dict[str, Any]:
    """``not_after`` (ISO 8601 UTC), ``days_left`` and ``code``: ``ok``,
    ``expiring`` (within ``warning_days``) or ``expired``."""
    import datetime as dt
    import time

    days_left = (not_after - (time.time() if now is None else now)) / 86400.0
    code = "expired" if days_left <= 0 else "expiring" if days_left <= warning_days else "ok"
    return {
        "not_after": dt.datetime.fromtimestamp(not_after, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days_left": round(days_left, 1),
        "code": code,
    }


def _reject_json_constant(_value: str) -> None:
    raise ValueError("non-standard JSON constant")


def _object_without_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _decode_json_object(raw: bytes) -> dict[str, Any]:
    value = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_object_without_duplicate_keys,
        parse_constant=_reject_json_constant,
    )
    if not isinstance(value, dict):
        raise TypeError("JSON body is not an object")
    return value


@dataclass(frozen=True)
class ServerTLS:
    """Files the host service owns."""

    cert_file: Path
    key_file: Path
    ca_file: Path

    def context(self) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(self.cert_file), str(self.key_file))
        ctx.load_verify_locations(str(self.ca_file))
        ctx.verify_mode = ssl.CERT_REQUIRED
        return ctx


@dataclass(frozen=True)
class ClientTLS:
    """The appliance identity mount as the broker sees it."""

    cert_file: Path
    key_file: Path
    ca_file: Path

    def context(self, *, server_hostname_check: bool = True) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_verify_locations(str(self.ca_file))
        ctx.load_cert_chain(str(self.cert_file), str(self.key_file))
        ctx.check_hostname = server_hostname_check
        ctx.verify_mode = ssl.CERT_REQUIRED
        return ctx


Handler = Callable[[Any, bytes | None], VaultResponse]


def _peer_cert_pem(connection: ssl.SSLSocket) -> bytes | None:
    der = connection.getpeercert(binary_form=True)
    if not der:
        return None
    return ssl.DER_cert_to_PEM_cert(der).encode("ascii")


class _VaultHTTPHandler(BaseHTTPRequestHandler):
    server_version = "kdcube-host-vault/1"
    handler: Handler  # set per server class

    def log_message(self, format: str, *args: Any) -> None:
        # No request logging: bodies carry values, and the audit sink is the record.
        return

    def _reply(self, status: int, response: VaultResponse) -> None:
        data = json.dumps(response.to_wire()).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        if self.path != VAULT_PATH:
            self._reply(404, VaultResponse.failure(VaultError(ErrorCode.INVALID_REQUEST, "unknown path")))
            return
        content_types = self.headers.get_all("Content-Type") or []
        if (
            len(content_types) != 1
            or content_types[0].partition(";")[0].strip().lower()
            != "application/json"
            or self.headers.get_all("Transfer-Encoding")
            or self.headers.get_all("Content-Encoding")
        ):
            self._reply(
                400,
                VaultResponse.failure(VaultError(ErrorCode.INVALID_REQUEST)),
            )
            return
        lengths = self.headers.get_all("Content-Length") or []
        if (
            len(lengths) != 1
            or not lengths[0].strip().isdecimal()
            or int(lengths[0]) <= 0
            or int(lengths[0]) > MAX_BODY_BYTES
        ):
            self._reply(413, VaultResponse.failure(VaultError(ErrorCode.TOO_LARGE)))
            return
        length = int(lengths[0])
        try:
            body = _decode_json_object(self.rfile.read(length))
        except Exception:  # noqa: BLE001
            self._reply(400, VaultResponse.failure(VaultError(ErrorCode.INVALID_REQUEST)))
            return
        peer = _peer_cert_pem(self.connection) if isinstance(self.connection, ssl.SSLSocket) else None
        response = type(self).handler(body, peer)
        self._reply(200 if response.ok else 403 if response.code in (ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN) else 400, response)


class HostVaultServer:
    """Serve one ``HostVaultService`` over mTLS. ``serve_in_thread`` for tests
    and the thin deployment entrypoint alike."""

    def __init__(self, *, tls: ServerTLS, handler: Handler, host: str = "127.0.0.1", port: int = 0) -> None:
        handler_cls = type("BoundVaultHandler", (_VaultHTTPHandler,), {"handler": staticmethod(handler)})
        self._server = ThreadingHTTPServer((host, port), handler_cls)
        self._server.socket = tls.context().wrap_socket(self._server.socket, server_side=True)
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._server.server_address[:2]
        return str(host), int(port)

    def serve_in_thread(self) -> None:
        self._thread = threading.Thread(target=self._server.serve_forever, name="host-vault", daemon=True)
        self._thread.start()

    def serve_forever(self) -> None:
        self._server.serve_forever()

    def shutdown(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class HostVaultClient:
    """The broker's client: one request, one response, over a fresh mTLS
    connection. Bearer headers are never sent; identity is the certificate."""

    def __init__(self, *, host: str, port: int, tls: ClientTLS, server_hostname: str | None = None,
                 timeout: float = 10.0, hostname_check: bool = True) -> None:
        self._host = host
        self._port = port
        self._tls = tls
        self._server_hostname = server_hostname or host
        self._timeout = timeout
        self._hostname_check = hostname_check
        self._seen = threading.local()

    def server_certificate(self) -> dict[str, Any] | None:
        """Expiry of the vault server certificate this thread's last
        connection saw in the TLS handshake (``server_certificate_status``),
        or ``{"code": "expired"}`` when the handshake failed on an expired
        certificate. None before any connection. Public certificate data only."""
        return getattr(self._seen, "status", None)

    def client_certificate(self) -> dict[str, Any] | None:
        """Expiry of the client certificate this client presents
        (``client_certificate_status`` of its identity file, read on each
        call so a renewal shows at once). None when the file is unreadable."""
        try:
            return client_certificate_status(self._tls.cert_file)
        except Exception:  # noqa: BLE001 - advisory
            return None

    def _connect(self) -> HTTPSConnection:
        """An HTTPS connection whose TLS server-name check uses the vault's
        configured name even when the socket address is an IP or an alias."""
        context = self._tls.context(server_hostname_check=self._hostname_check)
        server_hostname = self._server_hostname
        seen = self._seen
        seen.status = None

        class _NamedHTTPSConnection(HTTPSConnection):
            def connect(self) -> None:
                raw = socket.create_connection((self.host, self.port), self.timeout)
                try:
                    self.sock = context.wrap_socket(raw, server_hostname=server_hostname)
                except ssl.SSLCertVerificationError as exc:
                    if getattr(exc, "verify_code", None) == X509_V_ERR_CERT_HAS_EXPIRED:
                        seen.status = {"code": "expired", "not_after": "", "days_left": None}
                    raw.close()
                    raise
                try:
                    seen.status = server_certificate_status(self.sock.getpeercert())
                except Exception:  # noqa: BLE001 - expiry is advisory; never fail the call on it
                    seen.status = None

        return _NamedHTTPSConnection(self._host, self._port, timeout=self._timeout, context=context)

    def call(self, request: VaultRequest) -> VaultResponse:
        connection = self._connect()
        try:
            data = json.dumps(request.to_wire()).encode("utf-8")
            connection.request("POST", VAULT_PATH, body=data, headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            content_types = response.headers.get_all("Content-Type") or []
            if (
                len(content_types) != 1
                or content_types[0].partition(";")[0].strip().lower()
                != "application/json"
                or response.headers.get_all("Content-Encoding")
            ):
                raise VaultError(
                    ErrorCode.BACKEND_UNAVAILABLE,
                    detail="invalid response content type",
                )
            lengths = response.headers.get_all("Content-Length") or []
            if (
                len(lengths) != 1
                or not lengths[0].strip().isdecimal()
                or int(lengths[0]) <= 0
                or int(lengths[0]) > MAX_BODY_BYTES
            ):
                raise VaultError(
                    ErrorCode.BACKEND_UNAVAILABLE,
                    detail="invalid response length",
                )
            expected_length = int(lengths[0])
            raw = response.read(MAX_BODY_BYTES + 1)
            if len(raw) != expected_length or len(raw) > MAX_BODY_BYTES:
                raise VaultError(
                    ErrorCode.BACKEND_UNAVAILABLE,
                    detail="invalid response body length",
                )
        except Exception as exc:
            raise VaultError(ErrorCode.BACKEND_UNAVAILABLE, detail=type(exc).__name__) from exc
        finally:
            connection.close()
        try:
            return VaultResponse.from_wire(_decode_json_object(raw))
        except VaultError:
            raise
        except Exception as exc:
            raise VaultError(ErrorCode.INTERNAL, detail=type(exc).__name__) from exc


__all__ = [
    "MAX_BODY_BYTES",
    "SERVER_CERT_WARNING_DAYS",
    "VAULT_PATH",
    "ClientTLS",
    "HostVaultClient",
    "HostVaultServer",
    "ServerTLS",
    "client_certificate_status",
    "expiry_status",
    "server_certificate_status",
]
