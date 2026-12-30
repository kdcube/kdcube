---
id: repo:kdcube-ai-app/app/ai-app/docs/arch/proxy/proxy-ops-README.md
title: "Proxy Ops"
summary: "Ops guide for the OpenResty reverse proxy: responsibilities, SSL, auth unmask, routing, anti-DDoS hardening, and WAF protection."
tags: ["proxy", "openresty", "ops", "nginx", "ssl", "waf", "ddos", "rate-limiting", "auth"]
keywords: ["OpenResty", "unmask_token", "limit_req", "limit_conn", "lua-resty-waf", "ModSecurity", "OWASP CRS", "proxylogin", "SSE", "WebSocket", "gzip", "HSTS"]
updated_at: 2026-08-13
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/configuration/bundles-descriptor-README.md
  - repo:kdcube/app/ai-app/docs/recipes/components/website-README.md
---
# Proxy Ops Guide (OpenResty)

This guide is for **ops/deployment** owners who configure, harden, and operate the OpenResty reverse proxy.

---

## Responsibilities overview

The proxy runs every inbound request through six phases in sequence:

1. **SSL/TLS termination** — unwraps HTTPS, redirects HTTP → HTTPS, blocks direct IP access (returns `444`).
2. **Security headers + compression** — injects `HSTS`, `X-Frame-Options`, `X-XSS-Protection`, `Referrer-Policy`; gzip on all text responses.
3. **Rate limiting** — `limit_req` zones for chat, KB, upload, and auth routes.
4. **Auth cookie handling** — for protected routes, either accepts already-present real token cookies or internally calls `proxylogin /v1/unmask`, extracts real session cookies, and injects them into the upstream request.
5. **Path-based routing** — preserves explicit services, mounts the control
   plane at `proxy.route_prefix`, and forwards application-site paths to proc.
6. **Protocol handling** — SSE (buffering off, 600 s timeout, packed with gzip: about a third of the bytes, each event still sent at once, about 55 KiB more memory for each open stream), WebSocket
   upgrade, mounted control-plane SPA routing, and proc-backed site delivery.

```text
client
  -> 1 SSL/TLS termination        (HTTP->HTTPS redirect; direct-IP -> 444)
  -> 2 security headers + gzip    (HSTS, X-Frame-Options, X-XSS, Referrer-Policy)
  -> 3 anti-DDoS + rate limiting  (conn limit, limit_req 10r/s zones, timeouts, bot filter)
  -> 4 WAF inspection             (SQLi, XSS, path traversal — when enabled)
  -> 5 auth cookie unmask         (proxylogin /v1/unmask -> inject real cookies)
  -> 6 path-based routing         (reserved services + control plane + sites)
  -> 7 protocol handling          (SSE, WebSocket, mounted SPA, site responses)
  -> web-ui :80 | proxylogin | chat-ingress :8010 | chat-proc :8020 | kb :8000
```

Phase ordering matters: rate limiting (phase 3) runs *before* auth cookie handling (phase 4), so a DDoS burst is dropped before burning a `proxylogin` round-trip.

---

## Upstream backends

| Backend | Address | Routes |
|---|---|---|
| `web-ui` | `web-ui:80` | The descriptor-rendered `proxy.route_prefix`, such as `/platform/*`. |
| `proxylogin` | `proxylogin` | `/auth/*`, internal `/auth/unmask` |
| `chat-ingress` | `chat-ingress:8010` | `/sse/`, `/api/chat/`, `/api/cb/*`, `/admin/*`, `/monitoring`, `/cb/socket.io/` |
| `chat-proc` | `chat-proc:8020` | `/api/integrations/`, `/admin/integrations/`, aliases, root, and remaining non-reserved site paths. |
| `kb` | `kb:8000` | `/api/kb/` |

The shared Socket.IO transport is exposed at `/cb/socket.io/` and proxies to
chat ingress `/socket.io/`. Clients should use the slash route on the wire.
Outer dev proxies such as Caddy may accept `/cb/socket.io` too, but OpenResty
templates keep the routed location as `/cb/socket.io/`.

---

## Auth Cookie Flow

For every protected location, OpenResty checks the request cookies before
forwarding to the backend:

```
client request
  → access_by_lua: unmask_token()
      ├─ if configured auth + ID cookies already exist:
      │    → forward cookies unchanged
      │    → future: internal GET /auth/validate → proxylogin validation
      └─ otherwise:
           → internal GET /auth/unmask → proxylogin /v1/unmask
           ← Set-Cookie: <real session cookies>
           → inject cookies into upstream request
  → proxy_pass to backend
```

The `unmask_token()` Lua function is defined once in `init_by_lua_block` and
called in every protected `access_by_lua_block`. The direct-cookie branch uses
`AUTH_TOKEN_COOKIE_NAME` and `ID_TOKEN_COOKIE_NAME`, both rendered from
`assembly.yaml` with defaults `__Secure-LATC` and `__Secure-LITC`.

The direct-cookie branch currently contains a commented `/auth/validate`
subrequest. Keep it commented until proxylogin implements that endpoint. Runtime
services still validate the forwarded JWTs through the configured auth provider.

Unprotected routes (e.g. `/api/kb/`) skip this step — align them if KB routes
should also be auth-gated.

---

## Rate limiting

Rate limiting zones are defined in the `http {}` block. All zones use `$binary_remote_addr` as the key (per client IP).

| Zone | Rate | Used on |
|---|---|---|
| `chat_api_zone` | 10 r/s | `/api/chat/`, `/sse/` |
| `kb_api_zone` | 10 r/s | `/api/kb/` |
| `monitoring_api` | 10 r/s | `/monitoring` |
| `upload` | 2 r/s | upload endpoints |

The `limit_req` directives are present in the config but currently commented out on most locations. Enable them per location:

```nginx
limit_req zone=chat_api_zone burst=20 nodelay;
limit_req_status 429;
```

---

## Request header capacity

Delegated Cards with service grants can produce an Authorization field larger
than nginx's default 8 KiB buffer. The supported proxy templates use this
bounded capacity in `http {}` so those requests can reach authentication:

```nginx
large_client_header_buffers 4 16k;
```

Each complete HTTP/1 header line must fit one buffer, including its name,
separator and line ending. Increasing the buffer count does not enlarge a
single field. Buffers are allocated on demand. See
[nginx's request-header contract](https://nginx.org/en/docs/http/ngx_http_core_module.html#large_client_header_buffers).

The public edge has its own limits: [AWS ALB](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-limits.html)
allows 16 KiB per header and 64 KiB for request headers, both non-adjustable;
[CloudFront](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/cloudfront-limits.html)
limits the request including headers and query strings, excluding the body,
to 32,768 bytes. Leave room for other fields and headers added by proxy hops.
A Card that exceeds the applicable edge limit needs a smaller token payload.

For diagnosis, record byte lengths and HTTP status only. nginx's verbose
header-parser logs can contain credential values. Use synthetic values for
parser boundary tests and the caller's normal service request for live proof.
Local deployments regenerate their CLI-rendered mounted configuration;
[ECS deployments activate the reviewed template and verify its hashes](proxy-ecs-ops-README.md#configuration-activation).

## Anti-DDoS hardening

```text
incoming request
  -> connection limit      max 50/IP (Slowloris)           -> excess: conn dropped
  -> rate limiting         limit_req 10r/s, burst=20       -> excess: 429
  -> scanner / bot filter  bad UA, probe paths             -> match: 403 / 444
  -> timeout hardening     10s header, 15s body            -> slow: connection closed
  -> pass to next phase
```
The following changes extend the base rate limiting into a layered anti-DDoS posture.

### Connection limits (Slowloris + resource exhaustion)

Add a connection zone to the `http {}` block:

```nginx
limit_conn_zone $binary_remote_addr zone=per_ip_conn:10m;
```

Apply globally in the server block:

```nginx
server {
    limit_conn per_ip_conn 50;   # max concurrent connections per IP
}
```

For SSE, which holds connections open, apply a tighter per-location cap:

```nginx
location /sse/ {
    limit_req  zone=chat_api_zone burst=5 nodelay;
    limit_conn per_ip_conn 10;
    # ... rest unchanged
}
```

### Timeout hardening (slow clients)

Add to the `http {}` block to close connections that stall at the header or body stage:

```nginx
client_header_timeout  10s;
client_body_timeout    15s;
send_timeout           30s;
keepalive_timeout      65s;
keepalive_requests     1000;
large_client_header_buffers 4 16k;  # bounded request-header capacity
```

### Auth zone (credential stuffing protection)

`/auth/` endpoints are high-value DDoS targets. Add a dedicated zone:

```nginx
# In http {}
limit_req_zone $binary_remote_addr zone=auth_zone:10m rate=5r/s;

# In location ^~ /auth/
limit_req zone=auth_zone burst=10 nodelay;
limit_req_status 429;
```

### Scanner / bad bot blocking

Add to the server block to reject common scanner agents and sensitive path probes:

```nginx
# Block known scanner user agents
if ($http_user_agent ~* (sqlmap|nikto|nmap|masscan|zgrab|dirbuster|libwww-perl)) {
    return 403;
}

# Block probes for sensitive file extensions
location ~* \.(env|git|htaccess|DS_Store|bak|sql|zip|tar|gz)$ {
    return 404;
}

# Block requests without a Host header (common in L7 flood tools)
if ($host = "") {
    return 444;
}
```

### Generic error responses

Avoid leaking backend error detail:

```nginx
proxy_intercept_errors on;
error_page 400 401 403 404 405 429 500 502 503 504 = @generic_error;

location @generic_error {
    default_type application/json;
    return 400 '{"error":"bad_request"}';
}
```

---

## WAF protection

```text
incoming request
  -> WAF unit (lua-resty-waf / ModSecurity)
       signature inspection: SQLi, XSS, path traversal, bad UA
       score threshold: anomaly score > 5
         ACTIVE mode   -> 403 blocked
         SIMULATE mode -> log only, no block
  -> auth unmask (unmask_token(), inject cookies)
  -> proxy to backend
```
OpenResty runs LuaJIT natively, so WAF inspection runs inline in the request pipeline — no recompile, no nginx Plus license required.

> **Note on nginx Plus JWT module:** the paid `ngx_http_auth_jwt_module` is irrelevant to this stack. OpenResty uses `lua-resty-jwt` (free, OPM) for any JWT validation, and our auth flow delegates token validation to `proxylogin` rather than the proxy layer.

### Option A — lua-resty-waf (recommended for this stack)

Pure-Lua WAF. No recompile. Runs in the existing OpenResty container.

**Install:**

```bash
opm get p0pr0ck5/lua-resty-waf
```

**Add shared dict to `http {}`:**

```nginx
lua_shared_dict waf_storage 64m;
```

**Initialise in `init_by_lua_block`** (alongside the existing `unmask_token` function):

```nginx
init_by_lua_block {
    local waf = require "resty.waf"
    waf.init()

    function unmask_token()
        -- existing implementation unchanged
    end
}
```

**Apply per protected location** (WAF runs before auth unmask):

```nginx
location /api/chat/ {
    access_by_lua_block {
        local waf = require "resty.waf"
        local _waf = waf:new()

        _waf:set_option("mode", "ACTIVE")        -- use "SIMULATE" first (log-only)
        _waf:set_option("score_threshold", 5)    -- OWASP anomaly scoring
        _waf:set_option("allowed_content_types", {
            "application/json",
            "multipart/form-data",
            "application/x-www-form-urlencoded",
        })
        _waf:set_option("storage_zone", "waf_storage")
        _waf:exec()

        unmask_token()   -- auth runs only if WAF passes
    }

    proxy_pass http://chat_api/api/chat/;
    -- ... rest unchanged
}
```

### Option B — ModSecurity v3 + OWASP CRS (deeper request inspection)

Use the pre-built image instead of the base OpenResty image:

```dockerfile
FROM owasp/modsecurity-crs:nginx-alpine
COPY nginx.conf /etc/nginx/nginx.conf
```

Enable in `http {}`:

```nginx
modsecurity on;
modsecurity_rules_file /etc/modsecurity.d/include.conf;
```

ModSecurity runs automatically before `access_by_lua`, so no location-level changes are needed. Key tuning in `crs-setup.conf`:

```
SecRuleEngine On
SecRequestBodyLimit 20971520     # match client_max_body_size 20M
SecDefaultAction "phase:1,log,auditlog,deny,status:403"

# Our API sends JSON — skip form-body inspection
SecRule REQUEST_HEADERS:Content-Type "application/json" \
    "id:9000,phase:1,pass,nolog,ctl:requestBodyProcessor=JSON"
```

### Rollout order

1. **Enable `limit_req`** on all locations (already defined, just uncomment). Zero risk.
2. **Add `limit_conn`** and timeout hardening.
3. **Deploy lua-resty-waf in `SIMULATE` mode** — review logs for false positives for one week before activating.
4. **Switch WAF to `ACTIVE` mode** once the allowlist is tuned.
5. **ModSecurity** when the deployment threat model or security program calls
   for CRS-based request inspection. It is one technical control; enabling it
   does not establish PCI-DSS, SOC 2, or other compliance.

---

## References (code)

- Proxy config: `deployment/proxy/nginx.conf`
- Auth unmask service: `proxylogin` (internal service, `/v1/unmask`)
- Chat ingress: `src/kdcube-ai-app/kdcube_ai_app/apps/chat/ingress/`
- Chat processor: `src/kdcube-ai-app/kdcube_ai_app/apps/chat/processor.py`
