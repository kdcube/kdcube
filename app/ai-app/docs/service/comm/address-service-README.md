---
id: repo:kdcube-ai-app/app/ai-app/docs/service/comm/address-service-README.md
title: "Address Service"
summary: "An optional small process that tells an end behind a router its own outside address (STUN), so that two members of a Data Bus link in different networks can connect directly: what it answers, how to run it, what it can't do."
status: active
tags: ["service", "comm", "data-bus", "stun", "webrtc", "direct-connection"]
updated_at: 2026-12-20
keywords:
  [
    "address service",
    "stun",
    "outside address",
    "direct connection",
    "ice server",
    "nat",
    "data bus link",
    "self-hosted",
    "web tunnel",
    "ngrok",
  ]
see_also:
  - repo:kdcube-ai-app/app/ai-app/docs/service/comm/data-bus-README.md
  - repo:kdcube-ai-app/app/ai-app/docs/service/comm/README-comm.md
---
# Address Service

Two members of a [Data Bus link](data-bus-README.md#links-the-server-introduces-two-members)
can talk to each other directly. In one network they find each other without
help. Behind two routers, neither knows the address it has outside. The address
service tells it: an end asks over UDP, and the answer is the address and port
the question came from.

It is a STUN service ([RFC 8489](https://www.rfc-editor.org/rfc/rfc8489)), and
only the binding request of it. Browsers and WebRTC libraries ask it by
themselves once its name is in their list.

**It never sees content,** and it keeps no address: no store, no log line with
one. It needs no sign-in, no Redis and no database.

## Its Place In The Stack

```text
 internet ── HTTPS ──► web-proxy ──► web-ui, chat-ingress, chat-proc ──► Redis, PostgreSQL
 internet ── UDP ────► address service                      no way to any of the others
```

It is a process of its own, because everything else is reached through the web
proxy, and a web proxy carries no UDP. Nothing in KDCube calls it and it calls
nothing. Only the ends of a link ask it. A KDCube without one works as before:
members in one network still connect directly, the others stay on the way over
the server.

**One is enough for several deployments.** It knows no tenant, project or
application, so two KDCubes may name the same one.

| Your KDCube | The address service |
|---|---|
| In the cloud | a process of its own behind a load balancer that carries UDP and keeps the sender's address |
| On a Linux machine with a public address | on the same machine, with the UDP ports open |
| At home or in an office, reached through a web tunnel such as ngrok | **not here:** name one that runs elsewhere |
| On Docker Desktop | **not here,** for the reason under "Run It" |

## Run It

It is off by default. In `assembly.yaml` (descriptor only, no environment
fallback):

```yaml
platform:
  services:
    address_service:
      service:
        enabled: true
        ports: [3478]             # UDP, 1 to 4 different ports
        health_port: 3480         # TCP
        answers_per_second: 500   # one limit for all askers together
```

A value of the wrong kind stops the start. The process is in every platform
image. It is started on its own and isn't part of the local stack that the
`kdcube` command runs:

```bash
docker run -d --name kdcube-address-service --network host \
  -v "<config folder>:/config:ro" kdcube-metrics:latest \
  python -m kdcube_ai_app.infra.address_service.server
```

**It must see the asker's real address.** `--network host` on a Linux machine
does that, and so does a load balancer that keeps the sender's address for UDP.
Docker Desktop doesn't: there the service would answer with an address of
Docker's own.

**It must stand outside both networks,** on a public address whose UDP ports
are open. A KDCube behind an HTTPS tunnel can't offer it, because such a tunnel
carries no UDP; it names a service that runs elsewhere. Keep `health_port`
closed to the internet. It answers `200` as long as the process runs, for a load
balancer, which can't check a UDP port.

The application then names it to both members, for example as
`stun:address.example.com:3478`.

## What It Answers

| A packet | Gets |
|---|---|
| A binding request | the asker's address and port (`XOR-MAPPED-ADDRESS`), IPv4 or IPv6 |
| One with an attribute that must be understood and isn't | error 420 with their numbers |
| Anything else: cut, longer than 548 bytes, another kind | nothing |

An answer is at most 24 bytes longer than its question, and all askers share
one limit a second. So packets with a false sender can't turn the service into
a strong source of traffic. Who gets no answer keeps the way over the server.

Every five minutes, and at its end, the process logs three numbers since its
start: `answered`, `ignored` and `over_limit`.

## What It Can't Do

Some routers and VPNs use another outside port for every partner. The answer is
then right and still doesn't help, because the partner would need a different
port. **Two ports show it:** an end that asks both from one socket and hears two
different outside ports is behind such a router. A direct way to it usually
doesn't open, and the members stay on the way over the server.

The service never carries traffic for others (TURN).
