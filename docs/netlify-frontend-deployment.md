# RetailAtlas frontend deployment on Netlify

For the current private-storage backend and verification sequence, see [production-stabilization.md](production-stabilization.md). The Netlify build and public frontend variable names below remain valid.

The frontend is a React/JavaScript Vite application in `frontend/`. The repository root also contains the FastAPI backend, so automatic framework detection may miss the frontend. Use **Configure manually** with the settings below, or publish the root [netlify.toml](../netlify.toml) through your normal Git review process.

The owner is deploying the frontend first and the backend later. Netlify serves the built frontend; this configuration does not deploy FastAPI, the mining worker, PostgreSQL or private dataset files. The owner subsequently provided `https://retailsstores.netlify.app` as the frontend address. A read-only check returned HTTP 200 with the RetailAtlas page title. No public deployment or Netlify account change was performed by this agent while preparing this guide.

## 1. Configure the build

Select `sanket-jadhav-cse/RETAIL-STORE-LAYOUT-OPTIMIZER` and the production branch `main`.

| Netlify field | Value |
|---|---|
| Framework, if requested | Vite; manual configuration also works |
| Base directory | Repository root: leave blank in the UI, or enter `.` |
| Package directory | Leave blank |
| Build command | `npm --prefix frontend ci --include=dev && npm --prefix frontend run build` |
| Publish directory | `frontend/dist` |
| Node version | `22` (latest 22.x; dependencies require at least 22.12) |
| Site address | `retailsstores.netlify.app` (owner-provided frontend address) |

These values intentionally run from the repository root. Do not combine this command with a `frontend` base directory. `npm ci` installs the committed frontend lockfile, including Vite and other build dependencies. Only `frontend/dist` is published; backend code and private data remain outside the publish directory.

The configuration also rewrites unknown paths to `index.html` with HTTP 200, preserving `/reset-password` and authentication callback query parameters. Existing hash routes such as `/#datasets` remain unchanged. The Vite development proxy is not part of a production build.

## 2. Add frontend variables

In Netlify's environment-variable screen, remove the automatically suggested backend-only entries and add these **public build-time** variables. Include the **Builds** scope if the interface offers scopes. Apply them to Production; configure previews separately if needed.

| Variable | Value / timing |
|---|---|
| `VITE_SUPABASE_URL` | Your existing Supabase project URL, such as `https://YOUR_PROJECT_REF.supabase.co`; add now |
| `VITE_SUPABASE_PUBLISHABLE_KEY` | The same project's public publishable key, or legacy `anon` key; add now |
| `VITE_API_BASE_URL` | The public HTTPS origin of your FastAPI backend; add after the backend is deployed |
| `NODE_VERSION` | `22` when configuring manually without `netlify.toml`; the file already supplies it |

Use the Supabase project already associated with the existing accounts and database. The frontend accepts the canonical aliases `SUPABASE_URL`, `SUPABASE_PUBLISHABLE_KEY` and `API_BASE_URL`, but the explicit `VITE_` names above make frontend ownership clear and take precedence when both forms exist.

Never import the root `.env` or private `.env.render` into Netlify for this static frontend. Do not add `DATABASE_URL`, `MIGRATION_DATABASE_URL`, Supabase secret/service-role keys, `CORS_ALLOWED_ORIGINS`, `MINING_*`, `DATABASE_*`, `SCHEDULER_*` or `UPLOAD_*` settings here. Those belong to trusted backend/migration infrastructure. The public Supabase key is expected to appear in the browser bundle; it does not replace backend authorization or database protections.

The current application can build without an API URL and defaults to the local development API. While the backend is pending, expect backend-dependent pages to display a connection error after sign-in. Do not enter `localhost`, `127.0.0.1`, the Netlify site URL or the Supabase project URL as the deployed FastAPI address. The frontend will become fully connected only after step 5.

## 3. Configure Supabase authentication URLs

In the existing Supabase project, open **Authentication → URL Configuration**.

Set **Site URL** to the frontend address Netlify actually assigns, expected to be:

```text
https://retailsstores.netlify.app
```

Add these exact **Redirect URLs**:

```text
https://retailsstores.netlify.app
https://retailsstores.netlify.app/reset-password
```

Keep existing authorized local-development redirects if you still use them. Update both production entries if the final site name or custom domain differs. This application sends signup/resend links to `location.origin` and recovery links to `location.origin + '/reset-password'`. Supabase's standard confirmation/recovery templates should retain their supported confirmation URL flow; inspect any previously customized template if links still point to localhost.

A deployment preview has its own origin. Production redirects do not automatically authorize previews; configure preview Auth URLs and backend CORS deliberately before testing authenticated previews. Use exact production URLs rather than a broad wildcard.

## 4. Deploy and check the frontend

On the manual setup screen, save the values above and start the frontend deployment when ready. If using `netlify.toml`, it must first exist on the branch Netlify builds. A local uncommitted file does not configure a GitHub-connected build.

After the build succeeds:

1. Open the assigned HTTPS site in a fresh browser tab.
2. Confirm the RetailAtlas sign-in form loads, with its CSS and JavaScript assets.
3. Open `/reset-password` directly and refresh it. It must render the application instead of a Netlify 404; without a valid recovery link it should require a fresh reset link.
4. Test sign-in with your existing verified account, then sign out. Supabase authentication can work before FastAPI is deployed. The application will attempt API requests after authentication, so data-page errors are expected at this stage.
5. After configuring the Auth URLs, test a genuine signup confirmation or password reset with an account/inbox you control. No existing accounts need to be deleted or recreated.

Before FastAPI is available, dataset catalog, upload validation/processing, mining configuration/execution, rules, graph, reports/export and account API information cannot be verified end to end. A successful static deployment alone does not verify those workflows.

## 5. Connect the backend later

Deploy the existing backend using [the deployment guide](deployment.md), preserving Supabase, migrations and private durable `DATA_DIR` artifacts. The existing [render.yaml](../render.yaml) describes a possible backend service; no host or paid storage has been provisioned.

Once the backend has a real HTTPS URL:

1. Open `https://YOUR_ACTUAL_API_HOST/api/v1/health`. Expect HTTP 200 with `status: 'ok'`; mining workflows also require `mining_available: true`.
2. On the **backend host**, set `CORS_ALLOWED_ORIGINS=https://retailsstores.netlify.app` (substitute the actual frontend origin). This value has no trailing slash. If retaining local development, use a comma-separated list without spaces. The existing middleware permits the application's bearer token, JSON and idempotency headers.
3. On **Netlify**, set `VITE_API_BASE_URL=https://YOUR_ACTUAL_API_HOST`, with no trailing slash and **without `/api/v1`**. The frontend appends `/api/v1` itself. Keep the same Supabase project in both services.
4. Trigger a new Netlify production build/deploy. Vite embeds these values during the build; editing a variable alone does not update an already-built bundle.
5. In browser developer tools, verify API requests go to the real HTTPS backend, then test all nine pages, the synthetic CSV/XLSX upload/mining workflow, saved runs and CSV export. An unauthenticated protected API request should return 401; that response is expected.

## Troubleshooting

| Symptom | Check |
|---|---|
| Framework or build script not detected | Use the root-based command and `frontend/dist` above; the actual package is `frontend/package.json` |
| `package.json` not found or nested `frontend/frontend` path | Clear the `frontend` base directory; run from repository root |
| `vite: not found` | Install frontend dependencies with `npm ci --include=dev`; use Node 22.x and the committed lockfile |
| Deploy succeeded but site is a 404 | Publish only `frontend/dist`; confirm that folder contains `index.html` |
| `/reset-password` returns Netlify 404 | Ensure the deployed branch contains the `netlify.toml` HTTP-200 rewrite |
| Supabase is unavailable or sign-in is unconfigured | Verify both public Supabase values belong to the existing project, then rebuild |
| Email links point to localhost or fail | Check Supabase Site URL, exact Redirect URLs and any customized email templates |
| “Unable to reach the service” before backend deployment | Expected for API-dependent pages during frontend-only deployment |
| Same error after backend deployment | Check backend health, HTTPS API origin, CORS and the frontend's newly rebuilt API URL |
| Request URL contains `/api/v1/api/v1` | Remove `/api/v1` from `VITE_API_BASE_URL` and rebuild |
| Browser CORS failure | Set the exact frontend origin on the backend, not in Netlify |
| Build complains that an API key is secret | Supply only the public publishable/anon key; do not disable scanning or use a service-role key |

## Preparation verification — 2026-11-27

| Check | Result |
|---|---|
| Project deployment review | Frontend package/lockfile, Vite public-variable projection, Auth callbacks, API prefix, FastAPI CORS/health and existing backend hosting configuration inspected |
| Source under test | Clean archive of merged `main` at `c44884d`; private root `.env` and backend/data directories excluded |
| Netlify configuration | Parsed with Python `tomllib`; validated against the current official Netlify JSON schema |
| Exact configured build command | Passed using Node **22.23.5**, npm **10.9.9**, two public Supabase fixtures and no API URL; generated `frontend/dist/index.html` |
| Dependencies | Fresh `npm ci --include=dev` succeeded; its audit reported zero known vulnerabilities |
| Frontend regression suite | `npm --prefix frontend test`: **43 passed**, eight files, on Node 22 |
| API configuration for later deployment | Separate production build with a test HTTPS API origin passed; all three public values were found in the output |
| Local production browser smoke | `/`, protected `/#datasets`, direct `/reset-password` and refresh passed; 390 px login had no horizontal overflow; CSV/XLSX example downloads passed; no JavaScript page errors |
| Published contents | No `.env` or backend directory in the configured publish folder |
| Live hosting / real email / hosted backend | **Pending**: no Netlify deployment, Supabase dashboard edit, paid provisioning or live Auth round trip performed |

The browser smoke used Vite's local production preview and public fixture configuration. It does not certify Netlify's live routing or actual email delivery; the Netlify rewrite was checked as configuration against the official schema. The backend was reviewed for integration requirements, not redeployed or retested as part of this frontend deployment preparation.

## References

- [Netlify: Vite build settings](https://docs.netlify.com/build/frameworks/framework-setup-guides/vite/)
- [Netlify: monorepo base and publish directories](https://docs.netlify.com/build/configure-builds/monorepos/)
- [Netlify: file-based build configuration](https://docs.netlify.com/build/configure-builds/file-based-configuration/)
- [Netlify: build-time environment variables](https://docs.netlify.com/build/configure-builds/environment-variables/)
- [Supabase: Site URL and redirect URL configuration](https://supabase.com/docs/guides/auth/redirect-urls)
