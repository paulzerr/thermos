# Thermos development and deployment

Never modify a remote database, API resource, cloud service, or external system
without explicit user approval in the current turn. **Do not create backups
before pushing or deploying to any remote**, including GitHub and VIM3. This
explicit user exception replaces the earlier pre-push/pre-deployment backup
requirement. Use read-only inspection, hashes, a reviewable plan and validation.
Separate database writes still require their existing full before snapshot and
exact SQL/update payload; retain expanded runtime SQL audits. Source deployments
do not write or migrate the operating database. If the user insists on changing
a rule, do so immediately.

The requested Thermos development workflow includes **GitHub push followed by
VIM3 deployment of the exact pushed commit**. An authorized push is not complete
until deployment succeeds or a deployment failure/deferment is clearly reported.
Include both operations in the current-turn approval scope and displayed plan.
Follow [VIM3_DEPLOYMENT.md](VIM3_DEPLOYMENT.md); do not infer approval for unattended
future updates from approval for an interactive push/deployment.

- Public repository: `paulzerr/thermos`, branch `master`.
- Connection kit: `/home/rainfern/ALL_PROJECTS/temp_sensor_server/vim3/`.
- SSH: `vim3/ssh.sh vim3` in that kit; board `khadas@Khadas.local`, currently
  `192.168.1.50`.
- App: `/home/khadas/thermos`; Python: `.venv/bin/python`.
- Keep the running database untracked and ignored by Git. Deploy source only;
  never replace or delete board output when removing database tracking or
  updating source. Preserve `.venv`, `output`, audits, credentials and board configuration.
- Board overrides: `hci0`, plotting cutoff `2026-12-05`, read-only plot loading.
- Deployment and collection use `output/grab_data.lock`. Collection must take
  the lock before importing application code. Defer updates when collection is
  active; never start collection just to validate deployment without permission.
- Validate dependencies and upstream tests before activation. Use existing Git
  history for rollback; do not make new pre-deployment backups. Migrations need their own explicit plan,
  full before snapshot, exact SQL and Android compatibility checks.
- The separate read-only Android service is `/home/khadas/thermos-phone/server.py`,
  unit `thermos-file.service`, serving port 8080. Preserve schema 1, sensor IDs,
  names, and `[Unix seconds, Celsius]` points. Outside points come from
  `outside_temperature_samples(recorded_at, temperature / 100.0)`.
- Verify deployed SHA, database integrity and the phone endpoint. Do not enable
  unattended updates unless the user explicitly authorizes an exception to the
  current-turn approval rule. Update scheduling stays separate from collection.
