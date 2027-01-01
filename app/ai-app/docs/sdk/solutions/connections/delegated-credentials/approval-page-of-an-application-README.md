---
id: sdk.connections.approval-page-of-an-application
title: An application shows the requests for its own resource on its own page
summary: How a deployment sends a person to an application's page to approve access to that application's resource, while Connection Hub keeps deciding what is granted.
tags: [sdk, connection-hub, credentials, consent, delegation]
keywords: [approval page, approval_pages, consent draft, consent decision, choose_more, oauth_consent_needs_the_full_page]
see_also:
  - ./device-approval-by-an-application-README.md
  - ./oauth-delegated-credential-protocol-adapter-README.md
---

# An application shows the requests for its own resource on its own page

**State: built in the platform, not used by a published Connection Hub yet.**

A person approves access on Connection Hub's page. An application that a person knows can show the same request in its own
words and its own style. It only shows and asks; Connection Hub reads the answer, checks it and grants.

## The setting

In Connection Hub's own settings, **not** in the application's `delegated_catalog`:

```yaml
connections:
  delegated_credentials:
    oauth:
      consent_ui: {mode: connection_hub}   # the setting counts only here
      approval_pages:
        - resource: orders:desk
          page: /apps/orders/public/allow
```

- The list is empty by default: every request goes to Connection Hub's page.
- `page` is a plain path on the deployment's own public address (`connections.oauth.public_base_url`): one `/` at the
  beginning, no `//`, `\`, `?`, `#`, `%`, space, control character, `.` or `..` as a part. Anything else is no entry.
- Two entries for one resource are none. So is an entry with another field.
- An application whose `delegated_catalog` carries `approval_pages` loses its part of the catalogue; the rest stands.

## When the application's page is used

Only when the request, and the Card the person already has for this client, hold nothing beyond this one resource. With a
second resource, a named service or an account scope the person goes to Connection Hub's page: a yes on the smaller page
would take the rest away without a word.

## What the page does

1. It opens with `oauth_consent=<number>` (and `surface=card` inside a dialog), and takes the number out of its address line.
2. It reads `consent/draft?draft_id=<number>` in the person's browser and shows what stands there: who asks, `trusted: false`
   where the client only claims it, what it may do, and the Card that exists already.
3. It posts the answer to `consent/decision` as JSON, also from the person's browser, and follows `redirect_url`.

The application's server never answers for the person.

| Answer | What happens |
|---|---|
| `approve`, within the resource | as on Connection Hub's page |
| `approve` with anything outside it, or with `properties` | `409 oauth_consent_needs_the_full_page`; the request stays open |
| `deny` | as on Connection Hub's page |
| `choose_more` | the same request opens on Connection Hub's page under a new number; the old one is used up |

Reading answers the same `409` when the person's Card has grown in the meantime.

## The way back

Take the entry out: the next request goes to Connection Hub's page. A request that is open on the application's page can
still be answered there. An older Connection Hub doesn't read the entry.

## Cost

Per agent and minute 0, per user 0, per change 0. Per request with an entry: one more read of the person's Card.
