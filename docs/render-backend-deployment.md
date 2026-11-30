# RetailAtlas backend deployment on Render

**Storage update:** The deployment and storage instructions in [production-stabilization.md](production-stabilization.md) supersede the older disk-only guidance below. New uploads use private Supabase Storage with `/tmp/retail` as scratch space on Render Free. Do not use `/var/data/retail` without an attached persistent disk.

The frontend is available at the owner-provided address `https://retailsstores.netlify.app`. Its hash route `/#datasets/upload` is browser navigation, not part of the origin sent to FastAPI. Configure the backend through environment variables; no production frontend/API host is embedded in application source.

## 1. Complete the Render form

Create a **Web Service** from the existing repository. Change the automatically selected Node runtime to **Python 3**.

| Field | Value |
|---|---|
| Name | `retailatlas-api`, or another available unique service name |
| Branch | `main` |
| Language | **Python 3** |
| Region | Oregon may be retained; prefer a location near the existing Supabase project if choosing a region |
| Root Directory | `backend` |
| Build Command | `pip install -r requirements.lock && pip install --no-deps .` |
| Start Command | `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1 --no-access-log` |
| Health Check Path | `/api/v1/health` |
| Python version | `PYTHON_VERSION=3.12.16` in environment variables |
| Instances / Uvicorn workers | One instance, one worker |

Commands run inside `backend`, so do not prepend another `backend/` to their paths. Render supplies `PORT`; leave `$PORT` in the command. Do not use `yarn`, `yarn start`, a frontend build command or `--reload` here. The existing [render.yaml](../render.yaml) contains the same build/start/health settings.

Python 3.12.16 is a published security patch in the existing Python 3.12 series. Render accepts a fully qualified `PYTHON_VERSION`; the hosted build/start still needs verification on that patch. Local application verification used Python 3.12.3. No major Python-version migration is being introduced.

## 2. Import the real runtime environment privately

A local **`.env.render`** file was prepared from the existing root `.env`, with mode **0600**. It contains the actual restricted runtime database connection, Supabase URL and public publishable key already used by the project. Its values are intentionally absent from this documentation. The original `.env` was not modified.

In the Render form, use **Environment Variables → Add from .env** and import the contents of that private file. If the interface accepts pasted text, open it locally and paste directly into Render. Do not paste it into chat, commit it, add it to Netlify or include it in screenshots. `.gitignore` already excludes `.env.render`.

| Variables | Purpose |
|---|---|
| `DATABASE_URL` | Existing least-privilege runtime role, Supabase **Session Pooler**, TLS required; real value is in the private import file |
| `SUPABASE_URL`, `SUPABASE_PUBLISHABLE_KEY` | Existing project's real public authentication settings; keep frontend and backend on the same project |
| `CORS_ALLOWED_ORIGINS` | `https://retailsstores.netlify.app` — no trailing slash, path or hash |
| `DATA_DIR` | `/var/data/retail`, requiring persistent storage mounted at `/var/data` |
| `PYTHON_VERSION` | `3.12.16` |
| `MINING_RUNS_PER_HOUR`, `MINING_TIMEOUT_SECONDS`, `MINING_MEMORY_MB` | Existing bounded worker settings, copied from the current configuration or existing defaults |
| `DATABASE_*`, `SCHEDULER_RECONNECT_MAX_SECONDS` | Bounded pool/timeouts and reconnect policy |
| `UPLOAD_*` | Current upload size/row/time/memory limits |
| `OPENBLAS_NUM_THREADS`, `OMP_NUM_THREADS` | `1` to limit native thread overhead |

`MIGRATION_DATABASE_URL`, operator tokens, database-owner credentials and service-role keys are excluded. Migration credentials remain on the trusted local migration machine. `API_BASE_URL`/`VITE_API_BASE_URL` are frontend build settings and are not required by FastAPI.

The application reads `CORS_ALLOWED_ORIGINS` from its environment in `backend/app/config.py`; `backend/app/main.py` uses that setting for CORS. Frontend API/Supabase settings come from its public environment projection, and Auth redirects use the browser's current origin. Changing a deployment host does not require inserting the host into React or Python source.

## 3. Choose compute and durable storage

For the full UCI upload/preprocessing/mining workload, use **2 GB RAM or more as an initial capacity candidate**, then verify peak memory and timeouts on Render. The 512 MB options shown in the form have not been validated for the complete hosted workload. A child memory limit of 2048 MB does not give a 512 MB service additional RAM and is not a limit for the combined service.

This application currently stores processed basket JSON and retained sources on private disk. Supabase PostgreSQL stores records/results; it does not automatically store those files. A complete deployment therefore requires durable file storage.

If you choose a disk-capable paid Render service, attach a persistent disk mounted at `/var/data`, and retain `DATA_DIR=/var/data/retail`. Only files under the mount survive redeploys/restarts. A disk is a separately priced resource; no plan or disk has been purchased or provisioned by this agent.

Free Render web services cannot attach persistent disks. For an explicitly temporary startup/read-only-results smoke test, a writable ephemeral location such as `/opt/render/project/src/backend/.runtime-data` can be supplied as `DATA_DIR`; do not treat uploads there as durable or certify production mining. Switching storage architectures would require additional implementation. Free-service sleep/cold starts can also exceed the frontend's request timeout.

## 4. Move existing artifacts without resetting data

Before submitting hosted mining jobs, securely transfer the existing private files from the local configured `DATA_DIR` to the Render `DATA_DIR`:

- Basket files named `<dataset-checksum>.json`.
- The `sources/` directory containing retained private CSV/XLSX files.

Use the service's supported private SSH/file-transfer or backup-restore workflow; preserve the names and private permissions. Do not publish the artifacts in Git or an unauthenticated download location. New deployments do not receive ignored local `data/processed` files from GitHub.

The checksum identifies the files; the database need not be recreated or rewritten to point to another absolute data directory. Dataset catalog and historical results may load from PostgreSQL while new mining still fails if its basket file is missing. A successful health check alone does not verify artifact availability.

Do not delete accounts, reset Supabase, reprovision runtime roles or reimport the existing UCI dataset merely to deploy. Check and apply migrations from a trusted environment using the migration-capable URL, not the restricted Render runtime role:

```bash
export DATABASE_URL='postgresql+psycopg://retail_app:...@.../postgres?sslmode=require'
export MIGRATION_DATABASE_URL='postgresql+psycopg://postgres.<project-ref>:...@aws-...pooler.supabase.com:5432/postgres?sslmode=require'
cd backend
../.venv/bin/alembic current       # production revision
../.venv/bin/alembic heads         # repository head; currently 008
../.venv/bin/alembic upgrade head  # additive migrations only
../.venv/bin/python scripts/check_schema.py
```

The previously reported production state was revision `006`; migration `007` adds `processing_stage`, `processing_rows`, and `processing_error`. Migration `008` adds fenced upload claims and leases. The application reports `DATABASE_SCHEMA_MISMATCH` and does not start the scheduler when required columns are absent. Apply both pending migrations before deploying the new code. Do not put owner credentials in Netlify or browser-visible variables, and do not append privileged migration provisioning to the web start command.

## 5. Transfer worker ownership before starting Render

The existing scheduler acquires a PostgreSQL advisory lock during startup and refuses a second application instance. A local backend was still active during this review: an attempted second startup was rejected with `Only one application worker is supported` before job recovery ran.

Before the Render service starts against this same database:

1. Allow active local work to finish and check the queue.
2. Stop the local Uvicorn process and any other app instance using the same database. Do not terminate database sessions or release locks administratively to bypass a live worker.
3. Start only the Render instance with `--workers 1`. Avoid simultaneous local mining against the deployed database; use an isolated test database for development.

Startup recovery marks interrupted Queued/Running jobs Failed for explicit retry; it does not silently replay them. Preserve completed history.

Overlapping rolling deployments are incompatible with this startup exclusivity policy. Render disk-backed services stop the old instance before bringing up its replacement, which fits this application's single-instance design. A service without a disk may attempt an overlapping zero-downtime rollout and fail the second scheduler's startup; do not certify that deployment mode without arranging a non-overlapping cutover. No distributed queue or multi-replica support is claimed.

## 6. Verify the backend, then connect Netlify

After deployment, copy the **actual HTTPS service URL Render assigns**. Do not infer it from the requested service name.

Open `<ACTUAL_RENDER_HTTPS_ORIGIN>/api/v1/health`. Expected:

```json
{"status":"ok","mining_available":true}
```

Without a bearer token, `<ACTUAL_RENDER_HTTPS_ORIGIN>/api/v1/datasets` should return **401**, not private data. Test CORS from the actual frontend origin and verify an unapproved origin is rejected. Avoid copying bearer tokens into reports or screenshots.

In **Netlify → Environment variables**, set:

```text
VITE_API_BASE_URL=<ACTUAL_RENDER_HTTPS_ORIGIN>
```

Use HTTPS with no trailing slash and no `/api/v1`; the client appends that prefix. Keep the existing `VITE_SUPABASE_URL` and `VITE_SUPABASE_PUBLISHABLE_KEY`, then **rebuild and deploy the frontend**. Changing a build-time variable alone does not update an existing bundle. The Vite local development proxy is not deployed to Netlify.

In **Supabase → Authentication → URL Configuration**, use the current frontend origin as Site URL and allow the exact origin and its `/reset-password` path. For this deployment they are `https://retailsstores.netlify.app` and `https://retailsstores.netlify.app/reset-password`. Keep authorized local redirects if needed. No password/account reset or project recreation is required.

Test login, all nine destinations, existing saved results, a clearly labeled synthetic CSV/XLSX upload, mining, graph inspection and report export. Restart/redeploy the hosted service and confirm database results and disk artifacts persist before accepting the deployment.

## Troubleshooting

| Symptom | Check |
|---|---|
| `yarn`/`package.json` errors | Select Python 3 and root `backend`; replace Node commands |
| `No module named app` or missing lockfile | Confirm commands run inside `backend` and install the project after its locked dependencies |
| Render cannot detect an open port | Keep `--host 0.0.0.0 --port $PORT` |
| `Only one application worker is supported` | Finish work, stop the prior local/hosted instance and arrange non-overlapping deployment; keep one worker |
| Database connection/TLS failure | Import the existing restricted Session Pooler URL, check networking and retain `sslmode=require` or stronger |
| Browser CORS failure | Set exact frontend **origin** in backend `CORS_ALLOWED_ORIGINS`; exclude the hash, path and trailing slash |
| Frontend calls localhost | Set the actual hosted API origin in Netlify and rebuild |
| `Dataset baskets are unavailable` | Restore matching checksum JSON under the hosted `DATA_DIR` |
| Upload permission error or data disappears | Mount persistent storage and write under that mount |
| Out-of-memory or killed mining child | Measure combined process memory and raise host capacity or use less intensive parameters; worker caps do not expand host RAM |
| First request times out on a sleeping free service | Wake/check the backend and retry; free-service cold starts are not verified always-on capacity |

## Preparation checks — 2026-11-27

- Read-only frontend request returned HTTP 200 with the RetailAtlas title. Its entry bundle contains the same public Supabase project/key as the current local environment and the local development API URL; a hosted API connection is not yet verified.
- The 23-variable private export round-trips through the dotenv parser, loads the existing Settings model, excludes migration/operator credentials, is mode 0600 and is ignored/untracked. Real runtime values do not appear in the public configuration or guides.
- Using the exported environment and the actual FastAPI CORS middleware, a POST preflight for the frontend origin returned 200 with the correct allow-origin header. An unapproved origin returned 400 without that header. This check did not start a worker.
- The runtime database connection passed read-only `SELECT 1` with TLS. The runtime role could not read Alembic's revision table; verify that revision through the trusted migration tooling instead of widening runtime privileges.
- An initial configuration-check harness inadvertently entered application startup and was rejected by the existing scheduler lock before startup recovery. It was corrected to check middleware without entering the application lifespan. The existing worker was preserved; no cutover or additional active scheduler was created.
- The Render YAML parses and agrees with the guide/private export for Python version, runtime, root, worker count, CORS input and artifact path. Documentation links and `git diff --check` pass.

## References and verification boundary

- [Render FastAPI deployment](https://render.com/docs/deploy-fastapi).
- [Render Python version selection](https://render.com/docs/python-version); [Python 3.12.16 security release](https://www.python.org/downloads/release/python-31216/).
- [Render environment-variable import](https://render.com/docs/configure-environment-variables).
- [Render persistent disks](https://render.com/docs/disks), [deploy lifecycle](https://render.com/docs/deploys) and [free service limits](https://render.com/docs/free).
- [Supabase authentication redirects](https://supabase.com/docs/guides/auth/redirect-urls).

No Render service creation, paid provisioning, credential rotation, database reset, worker cutover or hosted deployment was performed in preparing this guide. The private environment file and local integration checks are preparation; actual Render Python-patch startup, storage restoration, target-host memory and end-to-end live Auth/API behavior remain to be verified during deployment.
