# VIM3 push and deployment workflow

After each currently authorized Thermos GitHub push, deploy **that exact commit**
to VIM3. Show the planned changes first. **Do not create backups before pushing
or deploying to any remote.** This is the user's explicit replacement for the
previous pre-push/pre-deployment backup requirement. Read-only inspection and
hashes are used for validation. No unattended remote changes are authorized.

The connection kit is `/home/rainfern/ALL_PROJECTS/temp_sensor_server/vim3/`.
Its `ssh.sh vim3` connects to `khadas@Khadas.local` (currently `192.168.1.50`).
The board runs `/home/khadas/thermos`, using `.venv/bin/python`.

## Interactive deployment

1. Finish changes and run `python -m unittest discover -q`. Inspect the current
   GitHub refs without making a mirror or backup. Show the commits/files that
   will change, then make the authorized push to `master`.
2. Obtain the exact pushed SHA and use a new private plan/log directory outside
   the public checkout:

   ```bash
   python tools/deploy_vim3.py prepare /absolute/private/plan-directory --sha FULL_PUSHED_SHA
   ```

   Preparation only reads the board while holding the collection lock. It
   records Git/source/database/output/phone hashes, the incoming source payload,
   a change list and `plan.json`. It does not copy installed source, databases,
   environments or phone files. Collection must be idle. If it is running,
   defer and prepare again when idle.
3. Review/show `plan.json` and `changes.json`. Current-turn authorization must
   cover this board update. The helper does not run database migrations or
   import repository data. Database writes are a separate operation requiring
   their own explicit approval and existing SQL audit/snapshot safeguards.
4. Apply the approved plan:

   ```bash
   python tools/deploy_vim3.py apply /absolute/private/plan-directory
   ```

   The helper takes the application lock and rejects stale inspected state.
   It stages source only, checks installed dependency versions, runs all upstream
   tests against scratch data, then activates source under the same lock.
   Git fetch is bounded and noninteractive. Git metadata is updated without
   checking out/resetting the operating output files. A pinned detached HEAD or
   local `master` is supported; its existing layout is preserved. No root privileges or
   service-definition changes are required. No collection is started.
   Removing database tracking updates Git's index only; the database file stays
   on disk and becomes ignored. No rebase or history rewrite is needed.
5. Retain `apply.log` and the final JSON result; independently verify the board's
   HEAD matches the pushed SHA and the phone endpoint returns schema 1. Check
   database/PNG hashes match the inspected values. The helper runs SQLite
   integrity/foreign-key checks read-only and requires the phone response and
   phone server source to remain unchanged.

The board's settings are in untracked `config.local.json`:

```json
{"adapter":"hci0","plot":{"start_date":"2026-12-05"}}
```

Existing override files are preserved. On the first deployment using this
workflow, these existing board settings move out of its patched `config.py`
into that file. Other upstream defaults come from the deployed commit. Plot
loading always opens SQLite read-only and honors the optional cutoff. The
separate phone server remains unchanged and reads `outside_temperature_samples`
as `recorded_at` and `temperature / 100.0`.

`output/grab_data.lock` coordinates deployment and collection before app imports.
The collection unit remains `thermos.service`; the read-only phone service is
`thermos-file.service`. Deployment never restarts either service to test changes.
The phone URL is `http://192.168.1.50:8080/temperatures.json`.

## Phone endpoint source

`phone_server.py` is the versioned source for the separate read-only phone service.
It includes T2, label `floor`, in schema 1. Its standard-library HTTP tests run
with the rest of `python -m unittest discover -q`, using a temporary local database.

The source-only collector deployment above deliberately preserves the installed
phone service. When applying the T2 update, deploy the exact pushed commit to the
collector first, then separately update `/home/khadas/thermos-phone/server.py`
from that commit's `phone_server.py` and restart `thermos-file.service` under an
authorized maintenance session. Inspect the installed source first; do not make
backup copies. Preserve the existing APK, unit and database. Verify that
`temperatures.json` returns schema 1 and includes `T2`; it can initially have an
empty points list until collection runs. No Android APK update or database
migration is required.

## Failure handling

No backup files or Git mirrors are created. Existing Git commits remain
available for a later source rollback. During activation, changed source bytes
are held only in memory so an error can undo that activation before releasing
the lock. These temporary bytes are discarded when the deployment process ends;
there is no persistent source/config/Git backup. Validation failures before
activation leave installed source untouched. Never restore an older operating
database or PNG as part of source rollback.

Keep the staging directory and logs for investigation. Use a new plan directory
after a stale-state failure. Report failed/deferred deployments explicitly; a
successful GitHub push alone does not mean the board was updated.

## Optional unattended updater — proposal only

Do not install or enable it yet. A small **user-level systemd oneshot** under
`khadas` plus a separate five-minute timer would be sufficient:

- Check `master` over outbound HTTPS with bounded timeouts. Exit immediately
  when unchanged; retry network failures at the next tick.
- Use an update lock and the collection lock. When collection is active, defer.
- Validate a staged source-only release, activate under the lock, verify the
  phone contract and log the result. Do not make pre-deployment backups.
- Run without unrestricted root access. Use no webhook, listener or public port.

Before enabling it, the user must explicitly authorize future scheduled VIM3
deployments without per-turn confirmation, resolving the current-turn approval
rule for this narrowly defined updater. Keep its timer independent of the sensor
collection schedule. No unattended update or collection timer is added here.
