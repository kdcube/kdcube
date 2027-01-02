# Delete one person's data

One command deletes what a deployment keeps of one person: rows, files, secrets, keys in Redis, recent and archived
conversations, and what each app adds. It runs inside the container that runs the apps.

```bash
printf %s "$ID" | python -m kdcube_ai_app.ops.person_data.cli look   --tenant T --project P
printf %s "$ID" | python -m kdcube_ai_app.ops.person_data.cli delete --tenant T --project P --expect N
```

`look` changes nothing. Its `total` is the `N` that `delete` wants to hear. The id comes from standard input only and stands
in no output: no output names a person.

| Exit | It means |
| --- | --- |
| 0 | nothing is left of what the command deletes. `stays_with_their_name` says what is kept on purpose |
| 1 | something is left, or it broke off. The person stays out; look again, then run `delete` again |
| 2 | refused, and nothing was changed |

## What to read in the look

- `complete: false`: a table or column nobody declared. Nothing can be deleted until its component declares it.
- `apps_that_say_nothing`: apps without a part. What they keep outside the project's schema isn't known.
- `schemas_nobody_looked_into`: another project's schemas belong here; a schema of one of your apps would be a gap.
- `stays_with_their_name`: rows and files a component keeps on purpose although they name the person, with their number
  and the reason. While it isn't empty, nobody may be told that everything is deleted. The number can be too high, never
  too low: a longer id that contains theirs is counted too.
- `mentioned`: rows that belong to somebody else and only name the person. They stay.
- `elsewhere_rows`: tables that another command deletes (`--elsewhere PREFIX=WHOSE`) still name the person. Run that
  command first. Is the rest meant to stay, say `--others-done`.

## The order

1. **Hold:** the account is switched off, its sessions end, and each app keeps the person from acting.
2. **Outside the database:** conversations, files, secrets, Redis.
3. **The rows,** all in one transaction, and only when nothing is left outside: they say which agents are the person's.
4. **Look again.** Is nothing left, the apps' holds are lifted.

It can't be undone. Backups and logs outside the deployment are not touched.
With the secrets in AWS Secrets Manager, the person's own secrets are deleted at once, without a waiting time. The list of
all secret names still has its last version from before, with the person's id in it, until the next secret is written.

**Their user at the identity provider stays.** `signs_in_with` names it, for example `cognito`. This command comes first,
because it finds the person's addresses and agents by their account; removing the sign-in for good
(`kdcube_ai_app.auth.bundle.sign_in_removal`) comes after it and needs only the id. Was the sign-in removed already, its
mark stays (`keep` at `kdcube_bundle_session_users`): it holds the id and the time, and keeps an old sign-in from bringing
the account back. An address that is then known nowhere else has to be looked for by hand.

## An app's own part

An app that keeps something of a person has `async def person_data(self, context)` on its entrypoint and returns a `Part`:
its tables (`Declaration`), what lies outside the database (`stores`), what keeps the person from acting (`holds`), and
schemas of its own (`more_schemas`). The app is opened without `on_bundle_load`: what that hook switches on and the part
needs, `person_data` switches on itself. `declaration.py`, `stores.py` and `part.py` say how each is written.
