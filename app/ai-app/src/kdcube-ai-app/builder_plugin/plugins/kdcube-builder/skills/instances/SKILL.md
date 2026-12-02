---
description: Provision, inspect, list or deprovision a KDCube instance copied from a prepared seed environment (one instance per host in this version).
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
- This version allows one instance per host: if `provision` refuses because another KDCube runtime exists, report it and stop. Never stop or remove that runtime.
- Show the user what `deprovision` would remove before you run it with `--yes`, and run `--yes` only after the user agrees.
- Never run `kdcube clean` or a host-wide `docker image|builder|system prune` around instances: deprovision removes only the instance's own images.
- Report the receipt's `running.platform_source`, `running.attestation`, every app attestation, `config_digest`, `health.ready` and the URL. Exit code 1 means a mismatch or not ready: say which check failed. Exit code 2 means refused: quote the message.
