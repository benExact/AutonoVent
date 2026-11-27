# Omniprod production deployment

Deploy the `production` branch from this PC to the DigitalOcean Droplet with one command:

```powershell
cd C:\Projects\AutonoVent
python deployment.py
```

`python deploy.py` does the same thing. Run either command from the repository folder. The script prints `Starting Omniprod production deployment.` before it connects to the server. The script uses Windows OpenSSH. It does not contain database passwords, and it does not deploy uncommitted files from this PC. The Droplet pulls `origin/production` from GitHub.

Do not run the script until the commit you want is already pushed to the `production` branch.

## What it deploys

The site is static HTML, CSS, and JavaScript. `package.json` has no build step. Nginx serves `/var/www/omniprod` directly.

The API is the `omniprod-api` container, built with `docker-compose.production.yml` on the Droplet. It must listen on `127.0.0.1:8000` only. Its environment stays in `/etc/omniprod.env`. The script never writes that file.

Uploaded files stay in:

- `/var/lib/omniprod/product-images/`
- `/var/lib/omniprod/carousel-images/`
- `/var/lib/omniprod/product-specifications/`

The database is DigitalOcean Managed PostgreSQL. The script reads `DATABASE_URL` on the server, backs it up, and then runs Alembic inside the API container.

## Requirements

- Python 3.11 or newer on this PC (`python --version`).
- Bash and Python 3 on the Droplet. The script sends each stage to `bash -s`. Python 3 on the server reads the compose file and runs the backup without printing `DATABASE_URL`.
- Windows OpenSSH Client. In Windows Settings, open Optional features and add **OpenSSH Client** if `ssh` is not recognised.
- An SSH key that the Droplet already accepts.
- Passwordless `sudo` only if the SSH user is not `root`. The script runs `nginx -t` and `sudo systemctl reload nginx`.
- PostgreSQL 16 client tools on the Droplet, or Docker. If `pg_dump` 16 is missing, the script uses the `postgres:16` image. Install the client with `sudo apt-get install postgresql-client-16` if you do not want that image pulled during a deployment.
- The production checkout must already be on the `production` branch with a clean working tree.

No extra Python packages are required.

## SSH login

The Droplet accepts an SSH key. It does not accept an account password. A normal `ssh root@165.22.122.31` from this PC uses `C:\Users\ben\.ssh\id_ed25519`. The script does the same thing.

When it asks for `SSH key passphrase:`, type the passphrase for that key. That is the prompt which says `Enter passphrase for key` during a manual login. Press Enter if the key has no passphrase. The passphrase is used for every stage in that run and is not saved.

## SSH key

The default key is used when `identity_file` is empty. To choose a different key:

```powershell
ssh-keygen -t ed25519 -f $env:USERPROFILE\.ssh\id_ed25519
```

Install the public key in `/root/.ssh/authorized_keys` on the Droplet, or in `~/.ssh/authorized_keys` for another user. Then set:

```powershell
$env:OMNIPROD_SSH_IDENTITY = "$env:USERPROFILE\.ssh\id_ed25519"
```

Or put that path in `identity_file` in the local configuration file below. Leave `identity_file` empty to use the default key, the same way a manual `ssh root@165.22.122.31` login does.

## Local configuration

Copy the example and edit it on this PC only:

```powershell
copy deployment\deploy.example.json deployment\deploy.local.json
```

`deployment/deploy.local.json` is ignored by Git. Do not put a database password or the SSH key passphrase in it. Useful values are `host`, `user`, and `identity_file`.

Environment variables override the file:

- `OMNIPROD_DEPLOY_HOST`
- `OMNIPROD_DEPLOY_USER`
- `OMNIPROD_SSH_IDENTITY`

The default host is `165.22.122.31`.

## Commands

Full deployment:

```powershell
python deploy.py
```

Show the plan and run read-only checks, without pulling, building, backing up, migrating, or reloading Nginx:

```powershell
python deploy.py --dry-run
```

Another server:

```powershell
python deploy.py --host 165.22.122.31
```

Skip the frontend file check. `git pull` still updates the static files, because they live in the same repository:

```powershell
python deploy.py --skip-frontend
```

Skip the database backup and Alembic upgrade. If the database revision is behind the code, the report says so and the command exits with status 2:

```powershell
python deploy.py --skip-migrations
```

Help:

```powershell
python deploy.py --help
```

## What a normal deployment does

1. Checks that Python and SSH exist, then connects with a key.
2. Takes a deployment lock at `/var/lock/omniprod-deploy`. A second deployment stops instead of running beside the first.
3. Checks the checkout, clean Git tree, production branch, Docker, the production compose file, `/etc/omniprod.env` (without printing it), Nginx, free disk space, persistent directories, and a database connection.
4. Fetches `origin/production` and pulls with `--ff-only`. It records the old and new commit. It does not use `git reset --hard` or `git clean`.
5. Checks that the main site files exist and that `js/config.js` does not point at `127.0.0.1` or `localhost`.
6. Runs `docker compose -f docker-compose.production.yml up -d --build`.
7. Confirms the container is bound to `127.0.0.1:8000`, uses `unless-stopped`, and answers `/api/v1/health`. A running container is not treated as a healthy API.
8. Writes a new custom-format `pg_dump` under `/var/backups/omniprod/`. The filename includes a UTC timestamp. The script checks that the file is non-empty and that `pg_restore --list` can read it. It never replaces or deletes an older backup.
9. Runs `alembic current` and `alembic heads`. If there is one newer head, it runs `alembic upgrade head` in the API container and reads the revision again. More than one head stops the deployment before any upgrade.
10. Runs `nginx -t`. Nginx is reloaded only after that test succeeds. The Nginx configuration files are not replaced.
11. Checks the local API, `https://omniprod.co.za/api/v1/health`, the homepage, the catalogue, the container, Nginx, and that the TLS certificate has not expired.

The report names each stage. Green and red text is used when the terminal supports it. `DEPLOYMENT SUCCESSFUL` is printed only when no critical stage failed.

## Database backup and migrations

The backup runs on the Droplet. `DATABASE_URL` is read from `/etc/omniprod.env` and is not printed. `postgresql+psycopg://` URLs are converted for `pg_dump`. `sslmode` from the URL is used, and a remote database without one uses `require`.

A failed or unreadable backup stops the deployment before Alembic runs. A failed migration also stops the deployment. The report includes the backup path. The script does not run `alembic downgrade`, stamp a revision, drop the database, or restore a backup by itself.

Migrations are not automatically reversible. Restoring a backup is a separate recovery decision. It replaces later orders and product changes with the older copy, so do not restore one unless that data loss is intended. A restore needs a maintenance window and a command you run yourself, for example `pg_restore` against the managed database. Take a fresh backup first.

## If a deployment fails

The report names the failed stage. Later stages are not started.

- Uncommitted files on the Droplet: leave them in place, inspect `git status` in `/var/www/omniprod`, and commit or move them yourself. The script will not discard them.
- Git pull cannot fast-forward: the server branch has commits that are not on GitHub. Do not force the pull.
- API does not become healthy: read `docker logs --tail 100 omniprod-api`. Migrations were not applied.
- Backup failed: fix `pg_dump` or Docker access. Migrations were not applied.
- Migration failed: the database may be partly migrated. Use the backup path in the report. Do not guess a downgrade.
- `nginx -t` failed: Nginx was not reloaded. The previous site configuration is still loaded.
- Lock remains after a crashed run: confirm no deployment is still running, then remove `/var/lock/omniprod-deploy/owner` and remove the empty `/var/lock/omniprod-deploy` directory. Do not do this while a deployment is active.

A code-only rollback, after you choose a known good commit, is:

```powershell
python deploy.py --rollback-code abc1234
```

That requires a clean server checkout. It uses `git reset --keep`, rebuilds the API, and checks the local health URL. It does not change the database. If a migration from the newer code already ran, the older code may not match the schema. Restoring a backup is the database recovery path, and it is not part of this command.

## Check after each deployment

- The report says `DEPLOYMENT SUCCESSFUL`.
- https://omniprod.co.za/ loads.
- https://omniprod.co.za/api/v1/health returns `{"status":"ok","service":"autonovent-api"}`.
- A product page opens and its images still load.
- The owner portal can sign in.
- The new commit in the report is the commit you pushed.

## Tests

The tests use fake SSH results. They do not connect to the Droplet:

```powershell
python -m unittest deployment.tests.test_deploy
```
