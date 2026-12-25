---
id: sdk.connections.device-approval-by-an-application
title: An application approves a waiting device for a person
summary: How a deployment lets one application approve a device sign-in for one declared authorization profile, on a person's earlier, limited permission.
tags: [sdk, connection-hub, credentials, device-authorization, delegation]
keywords: [device approval, authorization profile, device_approvals, receipt, upper limit]
see_also:
  - ./oauth-delegated-credential-protocol-adapter-README.md
  - ./delegation-edges-README.md
---

# An application approves a waiting device for a person

**State: built in the platform, not used by a published Connection Hub yet.**

A device signs in with a user code, and a person approves it on a page. Sometimes the person has said beforehand:
"this application may do that for me, for these devices". A shop then puts ten new scanners into use without ten visits
to the approval page. This page says how a deployment allows that, and what stays impossible.

## Who decides what

| Who | Decides | Can't |
|---|---|---|
| **The deployment,** in Connection Hub's settings | which application may do this, for which resource, with which profile, and what of the device must match | - |
| **The person,** beforehand | whether, for which devices, and how much of the profile; the page names the profile | give more than they may delegate themselves |
| **The application,** in the call | which waiting device, and the facts it expects of it | name another profile or resource, leave out a fact, widen anything |
| **The core** | compares, limits, writes the receipt | know an application's words |

## The settings

Under Connection Hub's own entry, **not** in the application's `delegated_catalog`: an application can write its own
settings while it runs (`set_bundle_props`), so a mark there would be one it could give itself.

```yaml
connections:
  delegated_credentials:
    oauth:
      device_approvals:
        - application: orders@1-0
          resource: orders:desk          # a resource of the catalogue
          profile: scanner               # a name in that resource's authorization_profiles
          match:                         # what the device says about itself
            station: {field: station_id}
            serial:  {field: device.serial}
            holder:  {field: account.email, compare: sha256}
            kind:    {field: device.kind, equals: scanner}
```

- The list is empty by default. Then no application may do this.
- Without an entry for application, resource and profile the call is refused. So is a profile the resource doesn't have.
- At most one entry for an application and a resource. An entry that can't be read refuses; it is never skipped in favour of a wider one.
- `match` needs at least one fact without `equals`: something has to tell this device from another.
- `compare: sha256` takes the value trimmed and in lower case, so the application needs to hold only its hash.
- An application's `delegated_catalog` can't carry `device_approvals`. If it does, that application's part of the
  catalogue is refused and logged, and the rest stands: an application must not be able to stop the access of all others.
- The entry isn't part of the catalogue row. Adding one leaves every permission a person gave as it is. Removing one ends approvals at once.

## The two calls

```python
profile = await prepare_device_approval(request, owner=person, application="orders@1-0", resource="orders:desk")
# {"ok": True, "profile": "scanner", "catalog_version": …, "permissions": [...],
#  "match": {"station": {"field": "station_id"}, …}}      what the person is asked for, and how each fact is compared

response = await approve_device_for_person(
    request, owner=person, application="orders@1-0", resource="orders:desk", profile="scanner",
    facts={"station": "north-3", "serial": "8841", "holder": "<sha256>"},   # exactly the facts without `equals`
    receipt_facts=("shift-2027-03", "row-17"),                              # the application's own reference, in order
    user_code=code, catalog_version=version, actor_principal=actor, grant_version=grant,
    within=limit,                                                           # what the person allowed
    limited_to={"station": {"field": "station_id", "value": "north-3"}},    # the facts their yes counts for
)
```

**What the application's own call may supply: the facts, its reference and the user code. Nothing else.** The host

- takes `application` from the platform's peer identity;
- reads the person's permission from its own record at this moment, and takes `owner`, `actor_principal`, `grant_version`,
  `profile`, `within` and `limited_to` from there. When the permission is gone, it refuses.

`profile` must be the one in the settings at this moment.

## What the person is asked

The page names the application, the profile and **the facts the yes counts for,** for example "station north-3". Those
facts are kept with the permission, each with the `field` and `compare` that `prepare_device_approval` gave. Each is compared at every approval, **also when the settings no longer name it:** a
wider `match` later doesn't widen an earlier yes. A fact the settings add later is compared too.

## What must hold, in this order

1. A receipt for exactly this decision exists: the earlier answer is given again. **That approves nothing:** no new
   access and no second one, also when the entry or the permission has gone in the meantime.
2. The settings have an entry for application and resource, and its profile is the one named.
3. The catalogue version is the active one.
4. The user code belongs to a waiting request for a **new** access of this resource, with exactly this profile's scope. The device named this application.
5. The facts are exactly those the entry declares, none empty, none more. Each equals what the device says about itself.
   So does each fact the person's permission is limited to.
6. The new access is the profile, cut to `within`. A limit that can't be read, or leaves nothing, refuses.
7. The usual decision for a person's consent runs, with everything it checks: what the person may delegate, and the grants at this moment.

**Step 5 isn't proof of who the device is.** It says these facts about itself. Proof is the user code, which only the
device has, and which the application must have got from it. The facts keep an application from approving the wrong one
of several devices.

## The receipt

A digest over the application, the person, the resource, the profile, `receipt_facts`, `facts`, the user code and the
names of a succession. Each part is a list of its own, so that two different decisions never give the same digest. The
profile is in it: a receipt for one profile never answers for another.

## One access follows another

An application may let a new device take over from an earlier one. It passes a `succession` object:

- `names`: must equal what the device's own request names;
- `select(proposal, …)`: what the new access may hold, or a refusal;
- `given(receipt)`: called once it is approved.

The rules for a succession are the host's. **The core cuts the answer of `select` to the proposal,** so a mistake there
can give less, never more.

## Refusals

| Code | Status | When |
|---|---|---|
| `device_approval_not_declared` | 403 | no entry, or one that can't be read. The answer names the setting: `connection-hub@1-0`, `connections.delegated_credentials.oauth.device_approvals`, with the application and the resource it looked for |
| `device_approval_profile_changed` | 409 | the permission names another profile than the settings |
| `device_approval_profile_unavailable` | 409 | the resource has no such profile, or it gives nothing |
| `device_approval_facts_invalid` | 400 | a fact is missing, empty or not declared |
| `device_approval_device_mismatch` | 403 | the device says something else about itself; the answer doesn't say which fact |
| `device_approval_new_access_required` | 409 | the request is for an existing access |
| `device_approval_nothing_within_limit` | 409 | the limit leaves nothing |

The codes of the catalogue, the user code and the consent stay as they are.

## Moving from the present functions

The present functions for one application stay beside these, unchanged, with their own receipt and codes. They go when no
published Connection Hub calls them.

**The order, at each server**

1. This version of the platform runs. Nothing changes yet.
2. The settings get the entry.
3. Connection Hub is changed, in an announced quiet window: a sign-in that waits at that moment may have to begin again.
   It **doesn't fall back** to the old calls where the new ones exist: a missing entry refuses. It gives the application's
   present codes until that application knows the new ones.
4. The application is changed.

**The way back** is the same in reverse: the application, then Connection Hub. The entry can stay; an older Connection Hub
doesn't read it. An access that was approved in the meantime stays valid.

A person's earlier permission names no profile. It counts for the one profile it was given for, and for no other. If the
settings name another, the person is asked again.

The old functions go only after a real device was really approved this way, and when no published Connection Hub calls them.

## Cost

Per agent and minute 0, per user 0, per change 0, per approval as today: the entry stands in settings that are loaded
already.

## Tests it needs

- Each row of the refusals; each of the seven conditions broken alone, the others right.
- The application names a wider profile of the same resource, its own resource without an entry, another application's entry.
- The application writes an entry into its own `delegated_catalog`: its part is refused, the other applications' access stands.
- The application's call names another person, another limit or another permission than the host's record: they have no effect.
- The entry is removed and the permission taken back; the same call again gives the old answer, and there is no new access.
- The person's yes is for one station; the settings no longer name the station; a device of another station is refused.
- One fact missing, one too many, one empty; two waiting devices, the facts of the one with the code of the other.
- `within` unreadable, empty, wider than the profile; `select` answers more than the proposal.
- The same call twice, and twice at once; the same facts with another profile.
- Old and new functions side by side: the same device, one approval.
- A permission given before the change, with the same and with another profile in the settings.
- A real approval of a real device, in a deployment that has the entry.
