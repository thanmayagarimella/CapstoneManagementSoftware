# Backups and restore

Back up PostgreSQL and the private uploads directory together. Database rows refer to files by storage name, so restoring only one side can leave missing uploads or orphaned files. Use encrypted storage outside the application host and keep backups out of Git.

## Create a local Compose backup

With Compose running and `.env` configured, run:

```powershell
.\scripts\backup.ps1
```

The script briefly stops the app and Nginx when the web service is running, writes a compressed custom-format PostgreSQL dump and a ZIP archive of `private_uploads` under `backups/`, then starts the services again. Pass `-PrivateUploadRoot` if the host path differs from `./private_uploads`.

Set a retention policy that matches the university's recovery needs, encrypt off-host copies, and regularly verify archives. Schedule backups outside peak usage. Do a restore drill before relying on the files.

## Restore

1. Stop `web` and `nginx` so requests cannot change data during restore.
2. Extract the private upload ZIP directly into the exact host directory configured by `PRIVATE_UPLOAD_ROOT`.
3. Copy the database dump into the PostgreSQL container and restore it into a clean database. The database role must exist first.

```powershell
docker compose cp .\backups\capstone-20270101-120000.dump db:/tmp/restore.dump
Expand-Archive .\backups\private-uploads-20270101-120000.zip -DestinationPath .\private_uploads -Force
docker compose exec -T db sh -c 'pg_restore --clean --if-exists --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB" /tmp/restore.dump'
docker compose exec -T db rm -f /tmp/restore.dump
docker compose start web nginx
```

Replace the sample archive name and role/database names with the values from the backup and `.env`. A production restore should be rehearsed against an isolated database first. Verify login, team dashboards, and permission-checked file downloads after restoration.
