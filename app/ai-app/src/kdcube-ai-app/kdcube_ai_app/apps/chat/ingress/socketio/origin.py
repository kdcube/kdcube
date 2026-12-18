"""Browser Origin policy for the chat and Data Bus socket transports."""


def socket_origin_allowed(origin, environ, allowed_origins):
    if origin is None:
        # Polling and native clients may omit Origin. Socket authentication still applies.
        return True
    if allowed_origins and "*" not in allowed_origins:
        return origin in allowed_origins

    # The gateway preserves Host and sets X-Forwarded-Proto at the TLS boundary.
    host = environ.get("HTTP_HOST")
    scheme = environ.get("HTTP_X_FORWARDED_PROTO", "").split(",", 1)[0].strip().lower()
    if scheme not in ("http", "https"):
        scheme = environ.get("asgi.scope", {}).get("scheme") or environ.get("wsgi.url_scheme")
        scheme = {"ws": "http", "wss": "https"}.get(scheme, scheme)
    return bool(host and scheme in ("http", "https") and origin == f"{scheme}://{host}")
