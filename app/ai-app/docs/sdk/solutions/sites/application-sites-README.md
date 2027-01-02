---
id: sdk/solutions/sites/application-sites
title: "Application-Hosted Sites"
summary: "How KDCube apps register directly addressable websites and participate in root host routing."
status: active
tags: ["sites", "website", "main-view", "routing", "bundles.yaml"]
updated_at: 2026-12-24
keywords: ["application site", "site catalog", "host routing", "route prefix", "clean paths"]
see_also:
  - repo:kdcube/app/ai-app/docs/arch/application-hosted-websites-README.md
  - repo:kdcube/app/ai-app/docs/sdk/bundle/bundle-website-integration-README.md
  - repo:kdcube/app/ai-app/docs/recipes/components/website-README.md
  - repo:kdcube/app/ai-app/docs/arch/control-plane-web-app-README.md
  - repo:kdcube/app/ai-app/docs/service/cicd/ngrok-README.md
---

# Application-Hosted Sites

An app can publish its normal `ui.main_view` as a website. Site registration is
app configuration in `bundles.yaml`; it is not an `assembly.yaml` setting and
is not interpreted by the CLI.

```yaml
- id: website@2026-07-12
  config:
    ui:
      main_view:
        site:
          enabled: true
          alias: workspace
          auth:
            mode: platform_session
          default: true
          hosts:
            - workspace.example.com
```

| Field | Contract |
| --- | --- |
| `enabled` | `true` registers the already-built main view as a site. `paths` serves its short paths only, and no page of it ([below](#a-site-that-answers-its-short-paths-only)). Anything else is off. |
| `alias` | Required unique route key. `_root` is reserved. |
| `auth.mode` | Browser authentication owner: `public` (default) or `platform_session`. A signed-out document request for a `platform_session` site enters the configured sign-in lane before the shell loads. |
| `default` | Optional root fallback. At most one enabled site may be default. |
| `hosts` | Optional exact hosts or `*.example.com` patterns used before the default. |
| `redirect_hosts` | Optional. Further hosts that serve nothing and send every request to the first of `hosts` ([below](#one-address-for-the-site-redirect_hosts)). Without it nothing changes. |
| `discovery.mcp_endpoint` | Optional. The alias of the app's public MCP endpoint that a client given only the site's address should connect to. Declaring it opts the site into the discovery route (below); without it the site is not discoverable. One path segment (letters, digits, `.`, `_`, `-`). |
| `paths` | Optional. Short paths for the app's own public pages, `<name>: <public operation alias>` ([below](#short-paths-for-the-apps-public-pages)). Without it nothing changes. |
| `path_aliases` | Optional. Further names under `/sites/` that answer the short paths only ([below](#short-paths-for-the-apps-public-pages)). Without it nothing changes. |

## App And Deployment Cardinality

The registered-site field is singular because the app browser root is
singular:

```text
one app -> zero or one effective ui.main_view -> zero or one site
deployment -> many apps -> many registered sites
```

The catalog reads the one effective `ui.main_view.site` mapping from each app.
The main view may be configuration-backed without `@ui_main`. If the app also
declares that optional code surface, the loader rejects multiple `@ui_main`
methods on one entrypoint. Multiple `hosts` values route several names to the
same app, alias, and built main-view tree; they do not create several sites.
Use separate apps for independently built or independently configured
websites.

```text
request /sites/{alias}/{path}
        |
        +--> OpenResty stable forward
        +--> proc reads its immutable in-memory SiteCatalog
        +--> alias selects app without Redis or descriptor reads
        +--> platform_session site requires a verified browser session
        +--> standard app static lifecycle serves main view/assets

request /
        |
        +--> proc /api/integrations/site-root
        +--> host match
        +--> otherwise one default
        +--> otherwise configured platform chat route

request /{clean-path} without a resolved site
        |
        +--> proc /api/integrations/site-root/{clean-path}
        +--> host match
        +--> otherwise one default
        +--> otherwise controlled 404
```

OpenResty does not contain an app list. Its generated route matrix reserves
`proxy.route_prefix` for the control plane, preserves explicit platform
services, and forwards `/`, clean paths, and `/sites/*` to proc. This allows
descriptor reloads to add, remove, or remap sites without regenerating proxy
configuration.

## Catalog Projection And Hot Routing

`bundles.yaml` remains the only authority. Proc projects the routing and
browser-authentication fields into a versioned catalog:

```text
bundles.yaml application config
        |
        | startup / application update / properties update /
        | application ready / periodic reconcile
        v
validated ApplicationSiteCatalog
        |
        +--> Redis catalog snapshot + monotonic generation
        +--> Redis update channel
                     |
                     v
             each proc worker
             immutable in-memory catalog
                     |
                     v
             request-time host/alias lookup
```

The projection is derived and rebuildable. Redis distributes generations; it
is not the descriptor authority. A proc subscribes before loading the current
snapshot, then rejects delayed generations. Request handlers never read Redis,
parse YAML, or scan application properties.

Every publication replaces the stored catalog, so the last publisher wins. A
proc does not publish when its `allowed_bundle_ids` predate the assembly
descriptor (the list is resolved once per process, and during a rolling
replacement an older task would omit newly allowed apps); it keeps the stored
catalog and logs that it should be restarted. A catalog whose revision equals
the stored one is not published again. Proc refreshes the catalog when an
application becomes ready and on the periodic bundle reconcile, so a catalog
left by an older peer converges on the current view.

Invalid aliases, duplicate aliases, duplicate host declarations, and multiple
defaults are rejected while compiling the catalog. The previous valid hot
catalog remains active until a valid replacement is published.

If any application-hosted site is enabled, `proxy.route_prefix` must be a
non-root control-plane mount. `proxy.route_prefix: /` plus an enabled site is
invalid because root paths cannot simultaneously belong to the platform
frontend and to a host/default-selected website. `proxy.route_prefix: /` is
still valid when no application-hosted sites are enabled.

Neutral public fixture mounts used by tests and documentation:

```text
/platform/chat                  control-plane chat route
/platform/assets/index-....js   control-plane frontend JavaScript
/platform/img/favicon.svg       control-plane frontend image
/platform/config.json           optional static frontend fallback

/control/ui/chat                multi-segment control-plane chat route
/control/ui/assets/index-....js control-plane frontend JavaScript
/control/ui/img/favicon.svg     control-plane frontend image
/control/ui/config.json         optional static frontend fallback
```

`/api/cp-frontend-config` remains a root API route reserved for runtime
configuration. It is not a static frontend file and does not move under the
control-plane mount.

## Proc Result Matrix

| Request | Catalog outcome | Result |
| --- | --- | --- |
| `/` or `/{clean-path}` | the host is one of a site's `redirect_hosts` | `301` to the same path and query at the first of that site's `hosts`, before any sign-in check. |
| `/` | host match | Serve the matched site's `index.html` with base `/`. |
| `/` | no host match, one default | Serve the default site's `index.html` with base `/`. |
| `/` | no resolved site | Redirect to `<proxy.route_prefix>/chat`. |
| `/{clean-path}` | host match or default | Serve file/directory index/SPA fallback for the selected site. |
| `/{clean-path}` | no resolved site | Return controlled `404`, not a platform fallback. |
| `/sites/{alias}` | known alias | Serve that site's `index.html` with base `/sites/{alias}/`. |
| `/sites/{alias}/{path}` | known alias | Serve file/directory index/SPA fallback for that site. |
| `/{name}` or `/sites/{alias}/{name}` | the site declares `name` under `paths` | Answer what the named public operation answers at its full address, before any sign-in check. |
| a site address that names no file or directory index | the site's files include `404.html` | Serve that page with `404` instead of the SPA fallback. |
| any `platform_session` site document | signed-out browser | Redirect to the configured sign-in lane with the complete path and query in `next`. |
| any `platform_session` site non-document request | signed-out caller | Return `401`; site bytes are not served. |
| any `platform_session` site request | verified platform user | Continue normal site serving; app operations still enforce their own authorization. |
| `/sites/{alias}` | unknown alias | Return controlled `404`. |
| `GET /sites/{alias}/.well-known/application` | site declares `discovery.mcp_endpoint` and has a target | Return the routing coordinates (below), before any sign-in check. |
| `GET /sites/{alias}/.well-known/application` | unknown, disabled, not opted in, or no target | Return the same `404` `{"detail": "Not found"}` for every case. |
| any site route | invalid or unavailable catalog | Return `503` while the last valid hot catalog remains active. |

## Short Paths For The App's Public Pages

A public page of an app has a long address,
`/api/integrations/bundles/<tenant>/<project>/<app id>/public/<alias>`. A site
can give such a page a short one:

```yaml
site:
  enabled: true
  alias: workspace
  hosts:
    - workspace.example.com
  paths:
    welcome: greeting_page      # <short name>: <alias of a public GET operation of this app>
```

`https://workspace.example.com/welcome?x=1` and `/sites/workspace/welcome?x=1`
then answer what `.../public/greeting_page?x=1` answers.

- **Only what is public already.** The name reaches public operations of the
  site's own app, through the same call as the full address, with that
  operation's visibility, limits and query. It opens nothing else, and the full
  address keeps working.
- **Before the site's sign-in check,** also on a `platform_session` site, so
  the short path can be the deployment's sign-in page
  (`issuer.sign_in.page_url: /welcome`).
- **Under a further name, if the site declares one.** `path_aliases: [hi]`
  beside `paths` makes `/sites/hi/welcome` answer the same. A further name
  answers the short paths and nothing else: no page of the site, no sign-in, no
  discovery. `alias` stays the site's own name and the one the platform writes
  into links. A further name follows the rules of `alias`, and no other site may
  have it, as its own name or as a further one: such a setting is refused,
  whatever the order of the apps.
- **`GET` only, and the exact name only.** `/welcome/more` and `/Welcome` are
  ordinary site paths. Where the site has a page of that name, the short path
  answers instead of it.
- **The operation isn't checked** when the setting is read: a name that points
  to no public `GET` operation answers `404`.
- **Refused names:** a name is one segment of lower-case letters, digits, `-`
  or `_`. The platform's own first segments (`admin`, `api`, `auth`, `cb`,
  `health`, `profile`, `sites`, `sse`), names that begin with `monitoring`, and
  the first segment of `proxy.route_prefix` are refused. Like every invalid site
  setting, a refused one keeps the last valid catalog in use.
- **Going forward: `paths` and `path_aliases` only after every proc process runs a version that
  knows it, and `issuer.sign_in.page_url` last.** An earlier version can't read
  a catalog with them and publishes its own without them, so while both run,
  a short path answers only some of the time. The site itself keeps working.
- **Going back to an earlier version: take the short path out of
  `issuer.sign_in.page_url` first,** then `path_aliases` and `paths`. An earlier version serves the
  short path as an ordinary site page. On a `platform_session` site that page
  asks for a sign-in, and the browser goes in a circle: nobody can sign in.

### A site that answers its short paths only

An app can need one public address without publishing its pages, such as the
address an outside provider returns the browser to:

```yaml
ui:
  main_view:
    site:
      enabled: paths
      alias: hello
      path_aliases: [hi]
      paths:
        welcome: greeting_page
```

- **Answered:** `/sites/hello/welcome` and `/sites/hi/welcome`, on every host of
  the deployment, exactly as above.
- **Not answered, `404`:** the site's root, its pages and files, and its
  discovery. It never answers for a host's root.
- **Refused as a setting:** no `paths`, or `hosts`, `redirect_hosts`, `default`
  or `discovery.mcp_endpoint` beside it.
- **An earlier version reads `paths` as off:** the short path answers `404`
  there, and the pages stay closed.

## A Site Of Separate Pages: `404.html`

A site is served as a one-page application: an address that names no file gets
the site's `index.html` with `200`, and the page routes on it. For a site made
of separate pages that is wrong, because a search engine then finds the home
page under every address.

A site that brings a `404.html` beside its `index.html` is a site of separate
pages. There, an address that names no file gets that page with status `404`:

```text
/about.html      -> about.html, 200
/guide/          -> guide/index.html, 200
/nothing-here    -> 404.html, 404
/assets/old.js   -> 404.html, 404
```

- **There is no setting.** The file decides, and a site without it keeps the
  one-page fallback.
- **Don't add the file to a one-page application:** its deep links name no file
  and would answer `404`.
- **Only sites.** The same main view at `/api/integrations/static/...` and
  `.../public/static/...` keeps the one-page fallback.
- **The page gets the site's base and context** like every page of the site. It
  is revalidated at each use, without an `ETag`.

## One Address For The Site: `redirect_hosts`

Several `hosts` serve the same pages, so a search engine sees the site twice.
`redirect_hosts` names the hosts that should only lead to it:

```yaml
site:
  enabled: true
  alias: workspace
  hosts:
    - example.com              # the first one is where redirect hosts lead
  redirect_hosts:
    - www.example.com
```

`https://www.example.com/guide/?x=1` then answers `301` to
`//example.com/guide/?x=1`.

- **The target is always the first of `hosts`,** never a value from the
  request. The scheme is left out, so the browser keeps the one it used.
- **Exact names or `*.example.com` patterns,** as in `hosts`. The first of
  `hosts` must be an exact name.
- **Refused:** a redirect host that is also in `hosts`, that another site names
  in either list, or that falls under a pattern of either. Like every invalid
  site setting, a refused one keeps the last valid catalog in use.
- **Every address of the host-selected site is redirected,** short paths
  included, before any sign-in check. `/sites/{alias}` doesn't depend on the
  host and is served as before.
- **`Cache-Control: no-store`,** so a shared cache that ignores the host can't
  send visitors of the site itself in a circle.
- **Going forward: only after every proc process runs a version that knows
  `redirect_hosts`.** An earlier version can't read a catalog with it and
  publishes its own without it. **Going back to an earlier version:** move the
  names back to `hosts` first, or they fall to the default site.
- **The redirect host still has to reach the platform:** its DNS name, its
  certificate and the edge stay as for any other host.

## Discovery: `/sites/{alias}/.well-known/application`

A client that knows only a site's address (for example a machine connecting to
an app with `pb connect https://host/sites/project-board`) needs the app's
endpoint, which lives under `/api/integrations/bundles/<tenant>/<project>/<app>/...`.
A site that declares `discovery.mcp_endpoint` answers a public `GET` with:

```json
{
  "schema_version": 1,
  "tenant": "<tenant>",
  "project": "<project>",
  "application_id": "<app id>",
  "site_alias": "<alias>",
  "mcp_endpoint_path": "/api/integrations/bundles/<tenant>/<project>/<app id>/public/mcp/<mcp_endpoint>"
}
```

**What it exposes, and why that is acceptable:** exactly these six fields. They
are the routing coordinates already written into the declared endpoint's own
address, which anyone can see, and that endpoint still requires its own sign-in.
The answer names no person, session, version, commit, operator, host or other
site, and there is no list of sites: each site is asked for by its own alias.

**How it is served:**

- Before the site's sign-in check, so a `platform_session` site that opts in
  answers too. The route reads no cookie, token or request header.
- `mcp_endpoint_path` is a path on the same origin, with one leading `/` and no
  scheme or host. A client joins it to the address it was given and never
  follows it to another origin.
- `Cache-Control: no-store`, no `Set-Cookie`, never a redirect, no CORS headers.
  Only `GET`; any other method answers `405`.
- An unknown alias, a disabled site, a site that does not declare
  `discovery.mcp_endpoint`, and a site with no target all answer the same
  `404` with the same body, so the route does not reveal which sites exist.

## Multipage And Edge Routing

Direct alias routes support files, directory indexes, and SPA fallback:

```text
/sites/docs/guide/index.html -> UI file guide/index.html
/sites/docs/guide/           -> UI directory guide/index.html
/sites/docs/client-route     -> index.html when no file exists
```

An edge that owns `docs.example.com` forwards clean public paths to OpenResty
while preserving the viewer host. The generated OpenResty route matrix owns
the internal rewrite to the reserved host-selected proc surface:

```text
viewer GET https://docs.example.com/guide/
  -> edge forwards /guide/
     Host: docs.example.com
  -> OpenResty rewrites internally
     /api/integrations/site-root/guide/
  -> proc hot catalog selects the application
  -> standard application UI storage serves the file
  -> edge may cache the response
```

The edge contains no site registry or duplicate path map. Entry HTML and
root-level non-hashed files revalidate; hashed files below `assets/` are
immutable for one year. The app declares the site, platform storage serves it,
OpenResty owns the stable route contract, and the edge only forwards and caches
responses. Only a `public` site's responses are marked for shared caches; a
`platform_session` site's are `private` (see the cache policy below).

The same ownership applies to local tunnels and Caddy. An outer proxy can
forward the complete origin while preserving `Host`, in which case KDCube owns
root selection. If a separate website already owns `/`, the adapter must route
`/sites` and `/sites/*` to KDCube; application sites are then available by
alias, while the separate website remains the root owner.

`site.auth.mode: platform_session` lets the shared platform route initiate
login before serving the shell. The redirect preserves the requested path and
query, and the login lane returns the browser there after authentication. This
is a browser-entry contract, not an authorization grant: every protected
widget, API, and operation continues to enforce its own user and authority
requirements. `site.auth.mode: public` serves the shell to anonymous visitors;
such a shell may read authenticated session truth from `/profile` when it
offers different anonymous and signed-in experiences. Provider-specific login
settings do not belong in site source.

The standard main-view static lifecycle supplies cache policy. Entry HTML and
root-level non-hashed files revalidate with `no-cache`; hashed files under
`assets/` are immutable for one year. A site does not use the public-content
publication registry merely to cache its shell.

Who may keep a copy follows `site.auth.mode`:

| `site.auth.mode` | Entry HTML and root-level files | Files under `assets/` | Other files |
| --- | --- | --- | --- |
| `public` | `no-cache` | `public, max-age=31536000, immutable` | `public, max-age=3600` |
| `platform_session` | `private, no-cache` | `private, max-age=31536000, immutable` | `private, max-age=3600` |

A `platform_session` site's files are `private`, so a browser keeps them but a
CDN or shared proxy never stores one and serves it to a caller who has not
signed in. The main view under `/api/integrations/static/...`, which needs a
signed-in user, follows the `platform_session` row; its public shell under
`.../public/static/...` follows the `public` row.

The reference implementation is
`sdk/examples/bundles/website@2026-07-12`.

See [Application-Hosted Website Architecture](../../../arch/application-hosted-websites-README.md)
for the ownership/topology map and [Bundle Website Integration](../../bundle/bundle-website-integration-README.md)
for the app package contract.
