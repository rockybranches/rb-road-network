# rb-road-network Worker

Cloudflare Python Worker that answers "which counties, and how many people,
are within a road distance of this point" from data stored in D1. It serves
a map page, keeps every analysis run from that page, and runs batches of
sites from a CSV. What it keeps is private to each user: see
[Workspaces](#workspaces). Customers of the Rocky Branches platform
(app.rockybranches.com) keep theirs in their account: see
[Tenants](#tenants).

## How it works

- Roads and county boundaries are stored as tiles on one national grid
  (EPSG:5070, 250 m cells, 128-cell tiles) in the `raster_tiles` table.
- A request loads the tiles around the start point, runs a shortest-path
  search over road cells up to the distance budget, and counts the reached
  cells in each county.
- County names and population series come from the `counties` and
  `county_population` tables, and are summarised into the report.
- Stored analyses live in the `analyses` table: the request, the full result
  and a coarse (1 km) copy of the reachable area for drawing on a map.
- Every stored analysis and batch belongs to one workspace, and a request
  reads and changes only the rows of its own.
- A batch is a set of `analyses` rows created as `pending` from a sites CSV.
  The page then runs them one request at a time, so a batch of any size
  stays within Worker limits and can be stopped and resumed. It needs the
  page to stay open.
- A **detailed result** (see below) is the one thing that runs in the
  background, on a Cloudflare Queue.

## Layout

- `src/entry.py` — Worker entrypoint; the route list is at the top of the file
- `public/` — the map page (static files, served without running the Worker). `public/_headers` lets only this tool and the Rocky Branches platform (its service window) show the page in a frame
- `public/vendor/` — the built [rb-viz](https://github.com/rockybranches/rb-viz)
  files the map page draws with (see "Shared map components" below)
- `src/rbnet/grid.py` — the national grid and projection
- `src/rbnet/reach.py` — the search
- `src/rbnet/analysis.py` — reachability plus the per-county roll-up
- `src/rbnet/report.py` — population report and the legacy LaTeX layout
- `src/rbnet/area.py` — the stored reachable area and its GeoJSON
- `src/rbnet/detail.py` — the fully detailed result, in the legacy layout
- `src/rbnet/params.py` — request validation, the sites CSV, the batch summary
- `src/rbnet/workspace.py` — workspace keys, the cookie, and what a new
  workspace is given
- `migrations/` — D1 schema
- `tests/` — run with ordinary pytest; `rbnet` has no Cloudflare imports
- `../tools/ingest/` — local tools that build the SQL loaded into D1

## Tenants

A **tenant** is a customer of the Rocky Branches platform, signed in with
their Rocky Branches account (rockybranches-auth). Each tenant has one
workspace (see below), the same on every browser and device they sign in
from. Who may use this service is the platform's decision, not this
Worker's: it is the access shown on the platform's Services page, set by
staff in its Admin area.

- **How a tenant is recognised.** rockybranches-auth's `rb_session` cookie
  covers all of rockybranches.com, so the browser sends it here too. The
  Worker passes the token, and nothing else, to the platform's
  `ServiceAccess` entrypoint over the `PLATFORM` service binding (RPC; see
  rb-platform's README, "Access policy for services' own Workers"), which
  answers who it belongs to and their access to `rb-road-network`. The
  tenant is identified by their rockybranches-auth user id, the id the
  platform keys everything by (`workspaces.tenant_id`); their email is
  shown on the page but not stored. A request carrying two `rb_session`
  cookies counts as signed out, as rockybranches-auth's README asks.
- **Access.** Only access `active` lets a tenant in. A tenant whose access
  was removed, or who doesn't have the service yet, is answered 403 with
  where to ask, and their saved work is kept for when it comes back. If the
  platform can't be asked, the answer is 503: the Worker never guesses, and
  never falls back to a guest workspace for someone who is signed in.
- **Their workspace** is made the first time they arrive, with a copy of
  the sample data, and is never removed by the cleanup.
- **Saving needs an account.** A visitor who is not signed in sees the
  sample data, read-only, and can run analyses without saving them (the
  map page then uses `POST /api/analysis`, which also returns the reachable
  area). Anything that would store, change or delete is answered 401 with a
  request to sign in, and no guest workspace is made. Guest workspaces made
  before tenants open read-only until their browser signs in. Set the
  variable `GUEST_WORKSPACES` to `"true"` to give visitors guest workspaces
  they can save in, as before (do this in `.dev.vars` for a local
  `pywrangler dev`, which has no platform to sign in with).
- **Moving in.** When a browser that has a guest workspace signs in, the
  guest workspace's own work (what it ran and built, not its sample copies)
  moves into the tenant's workspace, under the same ids, so its links keep
  working; the guest workspace and its cookie are removed. Entering another
  browser's guest key under "Use another key" while signed in moves that
  workspace's work in the same way.
- **Command-line keys.** A tenant's workspace has no browser key. On the
  map page, "Copy a new command-line key" makes one for the command-line
  client (`POST /api/workspace/key`); each new key replaces the one before.
  A key that opens a tenant's workspace works only while the platform still
  gives that tenant access (`ServiceAccess.forUser`).
- **The sample.** A browser holding the `SAMPLE_WORKSPACE_KEY` keeps the
  sample workspace even when signed in, so the owner can still edit it.
- **Without the binding** (a local `pywrangler dev`, or a copy deployed
  elsewhere) nobody is a tenant, so nothing can be saved unless
  `GUEST_WORKSPACES` is `"true"`.

## Batch inputs from platform storage

A tenant's CSVs in their Rocky Branches platform storage (Datasets on
app.rockybranches.com) can feed batches, and a sites CSV made here can be
saved there. The platform reads and writes its own storage; this Worker asks
it over the same `PLATFORM` binding, with the `datasets`, `readDataset` and
`saveDataset` methods of `ServiceAccess` (rb-platform's README, "Access
policy for services' own Workers"; `src/rbnet/storage.py` here).

- **Whose storage.** Always the owner of the caller's workspace. Signed in
  as that owner, the platform is shown their `rb_session` and checks it; a
  tenant workspace opened by a command-line key is named by its tenant id,
  as the access checks do. The platform checks the customer's access to
  `rb-road-network` again and scopes every query to their own user id, so
  nobody reaches another customer's files. A visitor who is not signed in,
  or a guest workspace, has no storage: 401 with a request to sign in.
- **Which files.** Whole, uploaded `.csv` files of the customer's datasets
  (the formats listed for `rb-road-network` in the platform's
  `services.ts`), newest first, up to 5 MB each.
- **Routes.** `GET /api/platform/datasets` lists them. `POST /api/batches`
  takes `dataset_id` (and `file_id`, for a dataset with several CSVs) in
  place of `csv`; the batch is named after the dataset unless given a
  `label`. With `csv` and `save_to_platform: true` the CSV is checked, saved
  as `dataset_name`, and only then made into a batch. `POST
  /api/platform/datasets` saves a checked sites CSV (`csv`, `name`) without
  running it. A saved CSV is a new dataset of the customer's, described as
  "Made in rb-road-network.", counted against their storage and processed
  like any upload.
- **Failures.** What the customer can fix (no access, not found, storage
  full) comes back with the platform's status and message. If the platform
  can't be asked, the answer is 503 and nothing is guessed at or saved.
- **Map page.** The Batches tab asks where the sites come from: a CSV
  file (which can also be saved to storage), a CSV from storage, or a new
  CSV written in the page (saved to storage unless that box is cleared, or
  saved without running it).
- **Command line.** `rb-road-network datasets` lists them with their ids,
  `datasets save FILE --name NAME` saves one, `batch --dataset ID [--file
  ID]` runs one, and `batch --csv FILE --save-to-platform NAME` also saves
  the file.

The platform must be deployed with these methods before this Worker is
deployed with the routes that call them. Nothing here changes the database,
so no migration comes with it.

## Workspaces

With `GUEST_WORKSPACES` set to `"true"`, every visitor who is not signed in,
and every client with a guest key, gets a **guest workspace** they can save
in: a private set of analyses and batches. By default guest workspaces are
read-only (see [Tenants](#tenants)). Tenants get a
workspace too (see [Tenants](#tenants)); everything below holds for both
kinds, except where it says guest. Nothing stored in one workspace can be listed, read, run, changed
or deleted from another; a row of another workspace answers "not found",
exactly as a row that does not exist.

- **How a caller is recognised.** A caller asks for a workspace once and is
  handed a random key. The map page asks with `GET /api/workspace` before
  its first request that needs one, and gets the key as a cookie
  (`rb_workspace`, `HttpOnly`, `SameSite=Lax`, `Secure`) that page scripts
  cannot read. The command-line client and other programs ask with
  `POST /api/workspace` and send the key as `Authorization: Bearer <key>`.
  The database keeps only the SHA-256 of the key (`workspaces.key_hash`).
  Without a workspace, the routes under `/api/analyses` and `/api/batches`
  answer 401; none of them makes one.
- **The key is the whole of the access.** Whoever has it has the workspace,
  and a workspace whose key is lost cannot be recovered. The map page shows
  the key on request ("Your workspace", "Copy workspace key") and can switch
  to another ("Use another key"), which is how one workspace is used from a
  second browser or from the command-line client.
- **Sample data.** A new workspace starts with a copy of everything in the
  workspace `sample`: its stand-alone analyses and its batches, up to 200
  rows in all (`SEED_MAX_ROWS`). The copies are ordinary rows that the user
  can run, change and delete without touching the sample or anyone else's
  copy. A copy has no detailed result; it is built again on request. The id
  of a sample row also works as a name for the caller's copy, so one link
  to a sample analysis (`/#a/<id>`) opens for every visitor.
- **Looking after the sample data.** Set the secret `SAMPLE_WORKSPACE_KEY`
  to a long random string (32 to 128 letters, digits, `-` or `_`). Entered
  on the map page under "Use another key", it opens the sample workspace
  itself: what is saved or deleted there is what new workspaces start with
  from then on. Existing workspaces keep the copy they were given. Without
  the secret the sample workspace cannot be opened by anyone.

  ```bash
  openssl rand -hex 32          # a key; keep it somewhere safe
  uv run pywrangler secret put SAMPLE_WORKSPACE_KEY
  ```

- **Cleaning up.** A cron trigger runs once a day and removes guest workspaces
  that were opened but never used: nothing run, deleted or built, and not
  seen for 30 days. Such a workspace holds only its untouched sample copy,
  and a browser that comes back is given a new one. A workspace that has
  been used is never removed.
- **What this does not do.** It keeps users' stored work apart; it does not
  limit how much anyone runs or stores. Use Cloudflare rate limiting rules
  for that, or put Cloudflare Access in front (see "Deploying") to choose
  who can reach the Worker at all.

Requests that change something are refused when a browser sends them from
another site's page (the `Origin` header must be the Worker's own address).

The cookie belongs to the whole browser, so all its tabs share one
workspace. When one tab switches to another key the others reload, and the
Worker refuses any request from a page that is still showing the workspace
the browser has left (the page names it in `X-RB-Workspace`; the answer is
409 with `workspace_changed`), so nothing is saved into a workspace the page
is not showing. Only two requests ever set the cookie: asking for the
workspace (`GET /api/workspace`, which also renews it) and switching. The
page sends those one at a time across all its tabs, and nothing else it
does (scripts, download links) can set the cookie, so an answer that
arrives late cannot put back a workspace the browser has left.

A new workspace's copy of the sample data is taken so that a batch arrives
whole or not at all, also while the sample's owner is adding or deleting one.

## Build the data

The ingest tools need numpy, pyogrio and shapely, which are the `ingest`
extra of the repo root project. Output goes to `build/d1/`, which is
git-ignored.

```bash
cd ..   # repo root
uv sync --extra ingest
PY=.venv/bin/python
COUNTIES="$RB_DATA"/tl_2016_us_county/tl_2016_us_county.shp
ROADS="$RB_DATA"/gis_osm_roads_2026-11

# Download the roads layer of every state extract from Geofabrik: 50
# archives, about 7 GB fetched and 20 GB on disk. It reads only the roads
# files out of each archive, and can be run again after an interruption.
$PY tools/ingest/fetch_roads.py --out "$ROADS"

# Roads: pass every state extract for one dataset in a single run.
# --counties marks roadless tiles (open water, wilderness) in those states
# as loaded, so the Worker does not warn that data is missing there.
$PY tools/ingest/rasterize_roads.py "$ROADS"/*/gis_osm_roads_free_1.shp \
  --counties "$COUNTIES" --dataset osm-2026-11 --sql build/d1/roads.sql

# County boundaries and attributes (contiguous US).
$PY tools/ingest/rasterize_counties.py "$COUNTIES" \
  --dataset tl-2016 --sql build/d1/counties.sql

# Population. Prints which rows it corrected or could not place.
$PY tools/ingest/load_population.py \
  --counties "$COUNTIES" --csv-dir "$RB_DATA"/county_pop \
  --source county-pop-reconciled-2026-11 --sql build/d1/population.sql
```

The road extracts are the Geofabrik archives of 2026-11-10 and 2026-11-11;
`sources.json` in the download directory lists the exact archive for each
state. California comes as two extracts (`norcal`, `socal`).

### Population figures

The per-state CSVs in `$RB_DATA/county_pop` were reconciled on 2026-11-11
against the figures in the legacy county shapefile and the Census Bureau's
county estimates, using `tools/ingest/reconcile_population.py` (the rule is
described at the top of that file). The originals are in
`$RB_DATA/county_pop_backup_2026-11-11`, and
`$RB_DATA/county_population_reconciled.csv` lists every county with the
chosen figures, which source each came from, and the Census figures they
were checked against.

The dataset labels must match `ROADS_DATASET` and `COUNTIES_DATASET` in
`wrangler.jsonc`.

## Run locally

The repo root `.envrc` sets `UV_PYTHON` to a relative path that does not exist
in this directory, so clear it first:

```bash
cd worker
unset UV_PYTHON VIRTUAL_ENV
uv sync
uv run pywrangler d1 migrations apply DB --local
for f in roads counties population; do
  uv run pywrangler d1 execute DB --local --file ../build/d1/$f.sql
done
uv run pywrangler dev
```

Then open <http://localhost:8787/> for the map page, or use the API:

```bash
curl "http://localhost:8787/api/status"

# Run without storing.
curl "http://localhost:8787/api/analysis?lat=33.732&lon=-84.4166&radius_m=75000"
curl "http://localhost:8787/api/analysis.tex?lat=33.732&lon=-84.4166&tons_per_person=4.5"

# Stored analyses belong to a workspace: make one and keep its key.
KEY=$(curl -s -X POST "http://localhost:8787/api/workspace" | jq -r .key)

# Run and store; the response carries the id used by the other routes.
curl -X POST "http://localhost:8787/api/analyses" -H "content-type: application/json" \
  -H "authorization: Bearer $KEY" \
  -d '{"label": "Atlanta", "lat": 33.732, "lon": -84.4166}'
curl "http://localhost:8787/api/analyses" -H "authorization: Bearer $KEY"
```

The examples below leave the `authorization` header out for brevity; every
route under `/api/analyses` and `/api/batches` needs it (or the page's
cookie).

Optional parameters: `radius_m` (default 75000), `tons_per_person` (default
4.5) and `min_km2`, which leaves out counties with less reachable area than
the given figure.

### Detailed results

The fully detailed result of a stored analysis lists every reached 250 m
road cell, as GeoJSON in the layout the C++ program wrote: a `StartPoint`
feature (the point as given) and an `AccessibleArea` MultiPoint of cell
centres, with the same names and marker styles, so existing tools such as
`scripts/qgis_scripts/rb_r2pop_qgis.py` read it. Its properties add the
point count, cell size, radius and datasets, and where the search started
if the point was moved to the nearest road. A 75 km search gives on the
order of 100,000 points, a few megabytes.

That is too large for a D1 row, so it is built in the background and kept
in R2:

1. `POST /api/analyses/{id}/detail` (or `/api/batches/{id}/detail` for every
   finished site of a batch) marks it `queued` and sends a message to the
   `rb-road-network-details` queue, then answers at once with 202.
2. The queue consumer, the `queue` method in the same Worker, runs the
   search again against the datasets the stored result used, writes
   `details/{id}.geojson` to the `rb-road-network-details` bucket and marks
   it `done` (or `failed`, with the reason).
3. `GET /api/analyses/{id}/detail` shows the state; the record from
   `GET /api/analyses/{id}` carries it too as `detail`.
   `GET /api/analyses/{id}/detail.geojson` returns the file once it is done
   (409 before then).

Asking again while a job is queued, running or done does nothing; a failed
one is queued again, and so is one stuck for over an hour (a job killed at
the CPU limit after its last retry). Deleting an analysis or batch deletes
its files.

```bash
curl -X POST "http://localhost:8787/api/analyses/<id>/detail"
curl "http://localhost:8787/api/analyses/<id>/detail"
curl -o detail.geojson "http://localhost:8787/api/analyses/<id>/detail.geojson"
```

`pywrangler dev` runs the queue and bucket locally, so this works on the
development server without any setup.

A sites CSV for a batch needs a header row with `site, lat, lon` (the legacy
batch format). Optional `radius_m`, `tons_per_person` and `min_km2` columns
override the batch-wide values for a row. A batch holds at most 500 sites.

## Branding

The colours, logo and favicon of the web page are inherited from [rb-brand](https://github.com/rockybranches/rb-brand), the
single source for Rocky Branches branding. They are embedded in `public/app.css` and
`public/index.html`. To change the look, change rb-brand first, then copy the new values
into those files. The distance-band colours on the map are this app's own.

## Tests

```bash
uv run pytest tests ../tools/ingest/tests
```

`tests/test_golden.py` compares against saved legacy results using the local
D1 database, and is skipped until that database has been built.

## Command-line client

`rb-road-network` in the repo root sends the same requests as the map page
and saves the report files; see the [root README](../README.md).

## Shared map components

The map page does not have its own map code or colours. The basemap, the
reachable area in distance bands with its legend, the start point with its
name, the "Zoom to area" button, the map PNG, the stat tiles and the light and
dark colours come from [rb-viz](https://github.com/rockybranches/rb-viz), the
library shared by the rockybranches projects. `public/app.js` and
`public/app.css` hold only what is particular to this page: the forms, tabs,
tables, batches and the page layout.

rb-viz is copied in, not installed: `public/vendor/rb-viz.js` and
`public/vendor/rb-viz.css` are its built files, deployed with the rest of
`public/`, and `public/vendor/RB_VIZ_VERSION` names the commit they came from.
To update them:

```bash
scripts/sync-rb-viz.sh              # from ../../rb-viz (cloned from GitHub if absent), at origin/master
scripts/sync-rb-viz.sh PATH REV     # another checkout or commit
```

Do not edit the files in `public/vendor/`; change rb-viz and sync again.

## Continuous integration

`.github/workflows/ci.yml` runs these tests, the command-line client's tests,
a syntax check of the map page scripts and a dry-run bundle of the Worker on
every push and pull request. It does not deploy; `.github/workflows/deploy.yml`
does, when started by hand (see "Updating a deployment").

## Deploying

State on 2026-11-11:

- **Database: done.** The D1 database `rb-road-network` exists (its id is in
  `wrangler.jsonc`), has the schema, and holds the same data as the local
  build: counties, population and roads (`osm-2026-11`) for the contiguous
  US. The earlier roads dataset `osm-2026-02` (AL, GA, NC, SC and TN only)
  is still in the database but no longer read.
- **Worker: live** at <https://rb-road-network.rockybranches.workers.dev>,
  on Workers Paid, behind Cloudflare Access. Without a sign-in every path,
  including the map page and all of `/api`, redirects to the Access login.

Anyone who can reach the Worker can run analyses, and gets a workspace of
their own for what they store (see [Workspaces](#workspaces)); nobody
reaches another workspace's rows. So the Worker can be public, and
Cloudflare Access in front of it is a choice: it decides who may use the
Worker at all. The steps below, all done for the `workers.dev` address of
this deployment, keep a Worker unreachable until Access is in front of it;
follow them for a new one that should not be public.

1. Switch the account to Workers Paid (dashboard: Workers & Pages, Plans).
2. Deploy with `workers_dev` and `preview_urls` set to `false` in
   `wrangler.jsonc`, so the Worker is created with no address:

   ```bash
   uv run pywrangler deploy
   ```

3. Protect it. In the dashboard open Workers & Pages, `rb-road-network`,
   the Access tab, and select "Protect this Worker behind Access". Choose
   "All traffic" and who may sign in. This needs Zero Trust enabled on the
   account, and covers every address of the Worker, including the map page.
4. Give it an address: set `"workers_dev": true` in `wrangler.jsonc` and
   deploy again. The address is printed at the end.
5. Check it: the address should ask you to sign in, then show the map page;
   `/api/status` should list the datasets.

For the command-line client, create a service token (Zero Trust, Access
controls, Service credentials, Service Tokens) and add a policy to the
Worker's Access application with the action "Service Auth" that includes
that token. The client sends it from `RB_ACCESS_CLIENT_ID` and
`RB_ACCESS_CLIENT_SECRET`.

The Worker does not check the Access sign-in itself, and workspaces do not
depend on it: with Access switched off, or on a public custom domain, the
Worker is open to anyone with the address, each in their own workspace.

### Workspaces: one-time setup

Workspaces arrive with migration `0005_workspaces.sql`. Apply it and deploy
the code that goes with it together, migration first:

```bash
uv run pywrangler d1 migrations apply DB --remote
uv run pywrangler deploy
```

- Everything stored before the migration, which every visitor could see,
  change and delete, becomes the **sample data**: each new workspace gets a
  private copy, and the originals can only be changed through the sample
  workspace. To choose what the sample data is, set `SAMPLE_WORKSPACE_KEY`
  (see [Workspaces](#workspaces)) and tidy it on the map page.
- The Worker of before the migration does not know about workspaces. An
  analysis it stores between the two commands belongs to no workspace and
  is shown to nobody; to make such rows sample data too, run
  `UPDATE analyses SET workspace_id = 'sample' WHERE workspace_id IS NULL`
  (and the same for `batches`) with `pywrangler d1 execute DB --remote`.
- The deploy adds the daily cron trigger. It needs no setup.
- Links to stored analyses that were shared before keep working: they now
  open each visitor's own copy.

### Tenants: one-time setup

Tenants arrive with migration `0006_tenants.sql` and the `PLATFORM` service
binding to rb-platform's `ServiceAccess` entrypoint. In this order:

1. **Deploy rb-platform** with its `ServiceAccess` entrypoint (its README,
   "Deploying"). Until it has one, a deploy of this Worker with the binding
   is refused by Cloudflare, or every signed-in request answers 503.
2. **Apply the migration**, then **deploy this Worker**:

   ```bash
   uv run pywrangler d1 migrations apply DB --remote
   uv run pywrangler deploy
   ```

- Existing guest workspaces become read-only. Each one's own work moves
  into an account the first time its browser signs in. Command-line keys of
  guest workspaces can read but not save; a signed-in customer makes a new
  key on the map page.
- The platform lists this service at `rb-road-network.rockybranches.com`
  (and `roads.` and `roadsrb.`). The Worker must be on a rockybranches.com
  address to receive the sign-in cookie; on `workers.dev` everyone is a
  guest.
- Afterwards: open the map page signed in, check that "Your workspace" shows
  your email, save an analysis, and open it from a second browser signed in
  as the same account.

### Detailed results: one-time setup

Detailed results need an R2 bucket and a queue (R2 must be enabled on the
account first: dashboard, R2). Create both, apply the migration that adds
the detail columns, then deploy:

```bash
uv run pywrangler r2 bucket create rb-road-network-details
uv run pywrangler queues create rb-road-network-details
uv run pywrangler d1 migrations apply DB --remote
uv run pywrangler deploy
```

The queue consumer has the same CPU limit as requests (`limits.cpu_ms`).
Building the file adds well under a second to the search for 75 km;
at the 300 km maximum it can take tens of seconds, so raise the limit (up to
300000) if those fail.

### Updating a deployment

```bash
uv run pywrangler d1 migrations apply DB --remote                    # schema changes
uv run pywrangler d1 execute DB --remote --file ../build/d1/roads.sql   # new data
uv run pywrangler deploy                                              # code or map page
```

The last step, on its own, can also be run from GitHub without a local
checkout: in the repository's Actions tab choose "Deploy", then "Run
workflow" on `main`. It runs the tests and then `pywrangler deploy`; it does
not apply migrations or load data. It needs the repository secret
`CLOUDFLARE_API_TOKEN` (Settings, Secrets and variables, Actions), a
Cloudflare API token made from the "Edit Cloudflare Workers" template.

Load new data under a new dataset label and switch `ROADS_DATASET` or
`COUNTIES_DATASET` in `wrangler.jsonc`, so a reload never changes what live
requests read.

## References

Outside sources the tenant and workspace design rests on:

- Cloudflare, "Service bindings: RPC (WorkerEntrypoint)", Workers documentation. Named entrypoints reachable only through a binding, which is why the platform can answer for a user id over RPC and no public route does. <https://developers.cloudflare.com/workers/runtime-apis/bindings/service-bindings/rpc/>
- Cloudflare, changelog entry on RPC between Python and JavaScript Workers, 3 August 2026. Calling the TypeScript platform from this Python Worker. <https://developers.cloudflare.com/changelog/post/2026-08-03-python-javascript-rpc/>
- Cloudflare, "Foreign Function Interface (FFI)", Python Workers documentation. Why the platform answers with JSON strings rather than objects. <https://developers.cloudflare.com/workers/languages/python/ffi/>
- A. Barth, "HTTP State Management Mechanism", RFC 6265, IETF, April 2011. Section 5.4: a browser sends every cookie whose domain and path match, so a sibling subdomain can add a second `rb_session`; sections 5.2.2 and 5.3: a cookie set again with `Max-Age=0` expires at once and is removed. <https://www.rfc-editor.org/rfc/rfc6265>
- OWASP Cheat Sheet Series, "Session Management Cheat Sheet". `HttpOnly`, `Secure` and `SameSite` on the workspace cookie, and failing closed when a session can't be checked. <https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html>
- SQLite, "Partial Indexes". A `UNIQUE` index `WHERE tenant_id IS NOT NULL` allows one workspace per tenant while guest workspaces have none; `INSERT OR IGNORE` lets two first requests race without making two. <https://www.sqlite.org/partialindex.html>
