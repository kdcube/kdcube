---
description: Provision, inspect, list or deprovision a KDCube instance copied from a prepared seed environment; several instances run on one host beside other KDCube runtimes.
argument-hint: "provision <name> --from <seed workdir> --refs kdcube=<ref>[,<app id>=<ref>] --port-base <n> [--lease-until <UTC>] | info <name> | list | deprovision <name> [--yes]"
disable-model-invocation: true
allowed-tools: Bash Read Grep Glob LS
---

# KDCube Instances

Parse `$ARGUMENTS` and run the matching command:

```bash
kdcube provision --instance <name> --from <seed workdir> --refs <refs> --port-base <n> [--lease-until <UTC>] --wait --json
kdcube info --instance <name> --json
kdcube instances list --json
kdcube deprovision <name>          # shows what would be removed
kdcube deprovision <name> --yes    # removes it
```

The behaviour, the receipt fields and the exit codes are in
`app/ai-app/docs/service/cicd/cli-README.md`, section 12.

Operational rules:

- The seed is a prepared environment the user names. Never create, edit or copy secrets into a seed yourself.
- Several instances run on one host, each its own compose project `kdcube-<name>` with its own lock, ports and data. Other KDCube runtimes on the host keep their own project, lock, `:latest` images and ports; never stop, refresh or remove one of them for an instance.
- Pick a `--port-base` at least 100 away from every other instance's (`kdcube instances list --json` shows them). Every derived port, the postgres (+32), clamav (+33), pgadmin (+50) and redis (+79) host ports included, must be free. If `provision` refuses with `ports_taken`, choose another base; never stop what holds the port.
- Instances on the same platform source share their images (tagged by the source); deprovision keeps them while another instance uses that tag. Say so when you report a deprovision.
- Show the user what `deprovision` would remove before you run it with `--yes`, and run `--yes` only after the user agrees.
- Never run `kdcube clean` or a host-wide `docker image|builder|system prune` around instances: `kdcube clean` removes every unused `kdcube-*` image, a stopped instance's included. Deprovision removes only the instance's own images.
- Report the receipt's `running.platform_source`, `running.attestation`, every app attestation, `config_digest`, `health.ready` and the URL. Exit code 1 means a mismatch or not ready: say which check failed. Exit code 2 means refused: quote the message.
