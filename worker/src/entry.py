"""Worker entrypoint: road-distance market area analysis backed by D1.

Everything under /api is handled here; all other paths are the static map
page in `public/`, which Cloudflare serves without invoking this code.

Every stored analysis and batch belongs to one workspace, and a request
sees only its own workspace's rows; see "Workspaces" below.

Routes
  GET    /api/status                      which datasets are loaded
  GET    /api/analysis                    run an analysis, do not store it
  GET    /api/analysis.tex                the same, as the legacy LaTeX table
  POST   /api/analysis                    the same, with its reachable area,
                                          for the map page of a visitor who
                                          is not signed in
  GET    /api/workspace                   the caller's workspace (made if new)
  POST   /api/workspace                   make a new workspace, return its key
  GET    /api/workspace/key               the caller's workspace key
  POST   /api/workspace/key               a new command-line key (tenants)
  POST   /api/workspace/switch            point this browser at another key
  POST   /api/analyses                    run an analysis and store it
  GET    /api/analyses                    recent stand-alone analyses
  GET    /api/analyses/{id}               a stored analysis with its result
  GET    /api/analyses/{id}/report.tex    its report as the legacy LaTeX table
  GET    /api/analyses/{id}/area.geojson  its reachable area, for maps
  POST   /api/analyses/{id}/detail        start building its detailed result
  GET    /api/analyses/{id}/detail        progress of the detailed result
  GET    /api/analyses/{id}/detail.geojson  the detailed result, once built
  POST   /api/analyses/{id}/run           run a pending or failed batch row
  DELETE /api/analyses/{id}
  POST   /api/batches                     create a batch from a sites CSV, given
                                          as text (`csv`) or as a CSV in the
                                          customer's platform storage
                                          (`dataset_id`, optional `file_id`);
                                          `save_to_platform` also saves the
                                          given text there (`dataset_name`)
  GET    /api/batches                     batches with progress counts
  GET    /api/batches/{id}                a batch and its rows
  GET    /api/batches/{id}/summary.csv    one line per site
  POST   /api/batches/{id}/detail         detailed results for every finished row
  DELETE /api/batches/{id}                the batch and all its rows
  GET    /api/platform/datasets           CSVs in the customer's platform storage
  POST   /api/platform/datasets           save a sites CSV (`csv`, `name`) there

Analysis parameters (query string for GET, JSON body for POST)
  lat, lon           start point in decimal degrees (required)
  radius_m           road-distance budget in metres (default 75000)
  tons_per_person    default 4.5
  min_km2            ignore counties with less reachable area than this
                     (default 0: any reachable cell counts, as before)
  label              optional name for a stored analysis

A batch is created with every row 'pending'; the client then calls
/api/analyses/{id}/run for each row. Each run is an ordinary short request,
so a batch of any size stays within Worker limits and can be resumed.

Platform storage
  A customer's Datasets on the Rocky Branches platform can feed batches: the
  Worker lists their CSV files, reads one for a batch, and saves a sites CSV
  made here as a new dataset of theirs (see rbnet/storage.py). The platform
  reads and writes; it is asked over the PLATFORM binding, for the owner of
  the caller's workspace: by their session when they are signed in as that
  owner, by their tenant id when a command-line key opened it. A visitor who
  is not signed in has no storage to use and is asked to sign in (401).

A detailed result (every reached 250 m cell, in the legacy GeoJSON layout;
see rbnet/detail.py) runs in the background: the POST queues the analysis
on DETAIL_QUEUE and returns at once, `queue` below runs the search again
and writes the file to the DETAILS bucket, and the client polls the GET.

Workspaces
  Every stored row belongs to one workspace, and there are two kinds.

  A tenant's workspace belongs to a customer of the Rocky Branches platform
  (app.rockybranches.com), whoever they are signed in as on any device: the
  browser sends rockybranches-auth's rb_session cookie, and the Worker asks
  the platform, over the PLATFORM service binding, who it belongs to and
  whether that customer may use this service (see rbnet/tenant.py). Only
  access "active" lets them in; if the platform cannot be asked, the request
  is refused (503) rather than guessed at. A tenant's workspace is made the
  first time they arrive, starts with a copy of the sample data, and is
  never removed by `purge`. Its owner can make a command-line key for it
  (POST /api/workspace/key, which replaces the last one); the key opens it
  only while the platform still gives the owner access.

  Saving needs a Rocky Branches account. A visitor who is not signed in
  sees the sample data, read-only, and can run analyses without saving
  them (POST /api/analysis); anything that would store, change or delete is
  answered 401 with a request to sign in. Guest workspaces made before
  this (and any that GUEST_WORKSPACES="true" allows) open read-only too,
  until their browser signs in and their work moves into the account.

  A guest workspace belongs to whoever holds its random key (see
  rbnet/workspace.py): the map page holds it in an HttpOnly cookie, the
  command-line client sends `Authorization: Bearer <key>`. A browser that is
  not signed in, with no key or one that is not known, is given a new guest
  workspace when it asks for its workspace (GET /api/workspace), and
  nowhere else: every other route under /api/analyses and /api/batches
  answers 401 to a caller without one. An unknown bearer key is refused with
  401 as well. When a browser with a guest workspace signs in, its own work
  (not its sample copies) moves into the tenant's workspace the next time
  the page asks for its workspace, and the guest workspace is removed.
  Switching to a guest key while signed in moves that workspace's work in
  the same way.

  A bearer key wins over a session, so the command-line client always uses
  the workspace its key names. A browser holding the sample workspace's key
  keeps the sample even when signed in, so the owner can still edit it.

  A new workspace starts with a copy of the rows of the workspace 'sample'.
  A copy is a separate row with its own id, and carries the id of the row
  it came from as `sample_id`. That id also works in the workspace's routes,
  as a name for its copy, so one link to a sample analysis opens for
  everybody (the map page puts it in the links it makes). The sample workspace itself is opened
  only with the key in the SAMPLE_WORKSPACE_KEY secret, if that is set.

  The cookies belong to the whole browser, so a page can be left behind:
  another tab switches workspace or signs in, and this one still shows the
  old one. The map page therefore names the workspace it is showing in
  `X-RB-Workspace`, and a request that names a workspace other than the
  caller's is refused with 409 and `workspace_changed`, before it reads or
  stores anything.

  For the same reason the workspace cookie is set in only two places, which
  the page calls one at a time under a lock shared by its tabs: GET
  /api/workspace (which makes a workspace if need be, renews the cookie, and
  moves a guest's work into a tenant's) and POST /api/workspace/switch. No
  other route sets it, whether the page calls it through a script, a
  download link or the address bar, so no answer can arrive late and undo a
  switch.

  The first three routes above read no stored rows and need no workspace.
  `scheduled` removes guest workspaces that never did anything (see `purge`).
"""

import json
import secrets
import time
import traceback
import zlib
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

from workers import Response, WorkerEntrypoint

from rbnet import area as ar
from rbnet import detail as dt
from rbnet import storage as st
from rbnet import tenant as tn
from rbnet import workspace as ws
from rbnet.analysis import CELL_KM2, AnalysisError, analyze, plan_window
from rbnet.params import Params, parse_params, parse_sites_csv, summary_csv
from rbnet.report import BASE_YEAR, REPORT_YEARS, TARGET_YEAR, build_report, to_latex

MAX_BODY_BYTES = 256 * 1024
LIST_LIMIT = 100
# Queue deliveries of one detail job, matching max_retries in wrangler.jsonc.
DETAIL_ATTEMPTS = 3
# A job still queued or running after this long is taken to be lost (for
# example, killed at the CPU limit after its last retry), and asking again
# queues it afresh.
DETAIL_STALE_S = 3600
QUEUE_SEND_LIMIT = 100  # messages per sendBatch call
# last_seen_at is written at most this often per workspace.
SEEN_EVERY_S = 24 * 3600
# A workspace that never ran, deleted or built anything holds only its copy
# of the sample data. One not seen for this long is removed (see `purge`).
UNTOUCHED_DAYS = 30
PURGE_LIMIT = 500  # workspaces per scheduled run
# Rows of removed workspaces are deleted a chunk at a time, so that no one
# statement runs long. A run can remove PURGE_LIMIT workspaces of up to
# ws.SEED_MAX_ROWS copies each; a run's passes cover twice that, so the
# cleanup keeps up at the busiest and catches up after a run that stopped.
# Counting the statements: 2 for the workspaces, then a count and at most
# ORPHAN_PASSES deletes for each of the two tables.
ORPHAN_CHUNK = 25000  # rows per DELETE
ORPHAN_PASSES = 8  # DELETEs per table per run

TILES_SQL = (
    "SELECT layer, tx, ty, hex(data) AS h FROM raster_tiles "
    "WHERE ((dataset = ?1 AND layer = 'roads') OR (dataset = ?2 AND layer = 'counties')) "
    "AND ty BETWEEN ?3 AND ?4 AND tx BETWEEN ?5 AND ?6"
)
# One bound JSON array instead of one parameter per id: D1 allows only 100
# bound parameters and a wide search can reach more counties than that.
COUNTIES_SQL = (
    "SELECT geoid, name, stusps FROM counties "
    "WHERE geoid IN (SELECT value FROM json_each(?1))"
)
POPULATION_SQL = (
    "SELECT geoid, year, population FROM county_population "
    "WHERE geoid IN (SELECT value FROM json_each(?1)) "
    "AND year IN (SELECT value FROM json_each(?2))"
)

# Stored rows are read back as one JSON document per row, built by SQLite.
# That keeps SQL NULLs as JSON nulls instead of passing them through the
# JavaScript bridge, and makes the record shape identical on every route.
DETAIL_JSON = (
    "CASE WHEN detail_status IS NOT NULL THEN json_object("
    "'status', detail_status, 'error', detail_error, "
    "'requested_at', detail_requested_at, 'completed_at', detail_completed_at, "
    "'points', detail_points, 'bytes', detail_bytes) END"
)
RECORD = (
    "json_object('id', id, 'batch_id', batch_id, 'seq', seq, 'status', status, "
    "'sample_id', sample_id, "
    "'error', error, 'created_at', created_at, 'completed_at', completed_at, "
    "'request', json_object('label', label, 'lat', lat, 'lon', lon, "
    "'radius_m', radius_m, 'tons_per_person', tons_per_person, 'min_km2', min_km2), "
    f"'detail', {DETAIL_JSON}, "
    "'summary', CASE WHEN status = 'done' THEN json_object('counties', counties, "
    "'reached_km2', reached_km2, 'population_base', population_base, "
    "'population_target', population_target) END"
)
RECORD_SQL = f"SELECT {RECORD}) AS j FROM analyses "
# Every route reads a row through one of these two, so a row of another
# workspace is simply not found. ?1 is the id asked for and ?2 the caller's
# workspace; the id of a sample row stands for the workspace's copy of it.
OWN_ANALYSIS = (
    "(SELECT id FROM analyses WHERE workspace_id = ?2 "
    "AND (id = ?1 OR sample_id = ?1) ORDER BY (id = ?1) DESC LIMIT 1)"
)
OWN_BATCH = (
    "(SELECT id FROM batches WHERE workspace_id = ?2 "
    "AND (id = ?1 OR sample_id = ?1) ORDER BY (id = ?1) DESC LIMIT 1)"
)
FULL_RECORD = f"SELECT {RECORD}, 'result', json(result)) AS j FROM analyses "
FULL_RECORD_SQL = FULL_RECORD + f"WHERE id = {OWN_ANALYSIS}"
# The queue consumer works on an id the Worker queued itself, for whichever
# workspace asked; nothing a client sends reaches this one.
QUEUED_RECORD_SQL = FULL_RECORD + "WHERE id = ?1"

# Rows are written from one bound JSON array for the same reason: optional
# values arrive as JSON nulls, and a whole batch is a single statement.
INSERT_SQL = (
    "INSERT INTO analyses (id, workspace_id, batch_id, seq, label, lat, lon, radius_m, "
    "tons_per_person, min_km2, status, created_at, completed_at, counties, "
    "reached_km2, population_base, population_target, result, area) "
    "SELECT v->>'id', v->>'workspace_id', v->>'batch_id', v->>'seq', v->>'label', "
    "v->>'lat', v->>'lon', "
    "v->>'radius_m', v->>'tons_per_person', v->>'min_km2', v->>'status', "
    "v->>'created_at', v->>'completed_at', v->>'counties', v->>'reached_km2', "
    "v->>'population_base', v->>'population_target', v->>'result', "
    "unhex(v->>'area') FROM (SELECT value AS v FROM json_each(?1))"
)
FINISH_SQL = (
    "UPDATE analyses SET status = ?2->>'status', error = ?2->>'error', "
    "completed_at = ?2->>'completed_at', counties = ?2->>'counties', "
    "reached_km2 = ?2->>'reached_km2', population_base = ?2->>'population_base', "
    "population_target = ?2->>'population_target', result = ?2->>'result', "
    "area = unhex(?2->>'area') WHERE id = ?1"
)
DETAIL_QUEUED_SQL = (
    "UPDATE analyses SET detail_status = 'queued', detail_error = NULL, "
    "detail_requested_at = ?2, detail_completed_at = NULL, detail_points = NULL, "
    "detail_bytes = NULL WHERE id IN (SELECT value FROM json_each(?1))"
)
DETAIL_FINISH_SQL = (
    "UPDATE analyses SET detail_status = ?2->>'status', "
    "detail_error = ?2->>'error', detail_completed_at = ?2->>'completed_at', "
    "detail_points = ?2->>'points', detail_bytes = ?2->>'bytes' WHERE id = ?1"
)
# A new workspace's copy of the sample rows: ?1 is the new workspace and ?2
# a JSON array naming each copy (see workspace.plan_seed). The detailed
# result is not copied; it can be built again in the copy.
#
# The sample can change while it is being copied (its owner makes or
# deletes a batch). Each statement here sees it whole at one moment, and
# together they keep a copied batch whole: the plan is read in one
# statement, the rows are copied before their batches, a batch is copied
# only if its rows were, and rows whose batch was not copied are removed.
SAMPLE_PLAN_SQL = (
    "SELECT json_object('id', a.id, 'batch_id', a.batch_id, "
    "'batch_created_at', b.created_at) AS j FROM analyses a "
    "LEFT JOIN batches b ON b.id = a.batch_id AND b.workspace_id = a.workspace_id "
    "WHERE a.workspace_id = ?1 ORDER BY a.created_at DESC, a.id"
)
COPY_BATCHES_SQL = (
    "INSERT INTO batches (id, workspace_id, sample_id, label, created_at) "
    "SELECT v->>'new', ?1, s.id, s.label, s.created_at "
    "FROM (SELECT value AS v FROM json_each(?2)) "
    f"JOIN batches s ON s.id = v->>'old' AND s.workspace_id = '{ws.SAMPLE_ID}' "
    "WHERE EXISTS (SELECT 1 FROM analyses c "
    "WHERE c.workspace_id = ?1 AND c.batch_id = v->>'new')"
)
DROP_ROWS_WITHOUT_BATCH_SQL = (
    "DELETE FROM analyses WHERE workspace_id = ?1 AND batch_id IS NOT NULL "
    "AND batch_id NOT IN (SELECT id FROM batches WHERE workspace_id = ?1)"
)
COPY_ANALYSES_SQL = (
    "INSERT INTO analyses (id, workspace_id, sample_id, batch_id, seq, label, lat, "
    "lon, radius_m, tons_per_person, min_km2, status, error, created_at, "
    "completed_at, counties, reached_km2, population_base, population_target, "
    "result, area) "
    "SELECT v->>'new', ?1, s.id, v->>'batch', s.seq, s.label, s.lat, s.lon, "
    "s.radius_m, s.tons_per_person, s.min_km2, s.status, s.error, s.created_at, "
    "s.completed_at, s.counties, s.reached_km2, s.population_base, "
    "s.population_target, s.result, s.area "
    "FROM (SELECT value AS v FROM json_each(?2)) "
    f"JOIN analyses s ON s.id = v->>'old' AND s.workspace_id = '{ws.SAMPLE_ID}'"
)
WORKSPACE = (
    "SELECT json_object('id', id, 'tenant_id', tenant_id, 'created_at', created_at, "
    "'last_seen_at', last_seen_at, 'changed_at', changed_at) AS j FROM workspaces "
)
BATCHES_SQL = (
    "SELECT json_object('id', b.id, 'label', b.label, 'created_at', b.created_at, "
    "'sample_id', b.sample_id, "
    "'sites', count(a.id), "
    "'done', coalesce(sum(a.status = 'done'), 0), "
    "'failed', coalesce(sum(a.status = 'failed'), 0)) AS j "
    "FROM batches b LEFT JOIN analyses a ON a.batch_id = b.id "
)


class NotFound(Exception):
    pass


class Conflict(Exception):
    """The request is valid but cannot be met yet; the message says why."""


class WorkspaceChanged(Exception):
    """The page that sent the request is showing a workspace the browser
    no longer uses; it must reload before it reads or stores anything."""


class Refused(Exception):
    """The caller may not do this (401, 403), or who they are cannot be
    checked just now (503)."""

    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


class Reply:
    """What a route answers. `fetch` turns it into the Response, adding the
    workspace cookie when the request was given a workspace."""

    def __init__(self, body, status=200, headers=None):
        self.body, self.status, self.headers = body, status, headers or {}


# Routes that store, change or delete; a read-only workspace refuses them.
def _writes(method, parts):
    return method in ("POST", "DELETE") and parts[:1] in (["analyses"], ["batches"], ["platform"])


SIGN_IN_FOR_STORAGE = (
    "Sign in with your Rocky Branches account to use the CSVs in your "
    "platform storage, or to save one there."
)

SIGN_IN_TO_SAVE = (
    "Sign in with your Rocky Branches account to save your work. Until then "
    "you can run analyses and look at the sample data, but nothing is saved."
)


class Session:
    """Who is asking. The workspace is looked up, or made, by the first
    route that needs it (`Default.enter`), once per request."""

    def __init__(self, request):
        self.request = request
        self.workspace = None  # the workspaces row, as a dict
        self.key = None  # the key the caller holds for it
        self.by_cookie = False  # whether that key came in the cookie
        self.cookie = None  # Set-Cookie value to answer with, if any
        self.clear_cookie = False  # whether to remove the workspace cookie
        self.who = None  # the signed-in platform customer (tenant.py), if any
        self.who_known = False  # whether the platform has been asked
        self.read_only = False  # a guest's or the sample's view: nothing stored

    def header(self, name):
        value = self.request.headers.get(name)
        return str(value) if value else None


def _json(obj, status=200):
    return Reply(json.dumps(obj), status, {"content-type": "application/json"})


def _text(body, content_type="text/plain; charset=utf-8"):
    return Reply(body, headers={"content-type": content_type})


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _age_s(iso):
    """Seconds since an ISO timestamp written by `_now`."""
    try:
        then = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return float("inf")
    return (datetime.now(timezone.utc) - then).total_seconds()


def _new_id():
    return secrets.token_hex(8)


def _public(workspace):
    """What a client is told about a workspace. Never the key or its hash."""
    return {
        "id": workspace["id"],
        "created_at": workspace["created_at"],
        "sample": workspace["id"] == ws.SAMPLE_ID,
    }


def _stored_fields(result, area):
    """The columns a finished analysis fills in, from its API result."""
    report = result["report"]
    years = report["years"]
    reachable = result["reachable"]
    return {
        "status": "done",
        "error": None,
        "completed_at": _now(),
        "counties": reachable["counties_reached"] - reachable["counties_below_min_km2"],
        "reached_km2": reachable["km2"],
        "population_base": report["totals"][years.index(BASE_YEAR)],
        "population_target": report["totals"][years.index(TARGET_YEAR)],
        "result": json.dumps(result),
        "area": ar.encode(area).hex(),
    }


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        url = urlparse(request.url)
        parts = [p for p in url.path.split("/") if p]
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        session = Session(request)
        try:
            if parts[:1] != ["api"]:
                raise NotFound
            method = str(request.method)
            if method not in ("GET", "HEAD") and not ws.same_origin(
                request.url, session.header("origin")
            ):
                raise Refused("this request did not come from this site's page", 403)
            reply = await self.route(request, method, parts[1:], query, session)
        except AnalysisError as exc:
            reply = _json({"error": str(exc)}, 400)
        except Refused as exc:
            reply = _json({"error": str(exc)}, exc.status)
        except NotFound:
            reply = _json({"error": "not found"}, 404)
        except Conflict as exc:
            reply = _json({"error": str(exc)}, 409)
        except WorkspaceChanged:
            reply = _json(
                {
                    "error": "This browser has switched to another workspace. "
                    "Reload the page to carry on.",
                    "workspace_changed": True,
                },
                409,
            )
        except Exception:
            traceback.print_exc()  # goes to the Worker's logs
            reply = _json({"error": "internal error"}, 500)
        # Answers differ by workspace, so nothing in between may keep one.
        headers = {**reply.headers, "cache-control": "no-store"}
        if session.cookie:
            # Also on an error: the workspace was made, so the browser must
            # learn its key or the next request would make another.
            headers["set-cookie"] = session.cookie
        elif session.clear_cookie:
            # Its guest workspace has moved into the tenant's.
            headers["set-cookie"] = ws.clear_cookie(ws.is_https(request.url))
        return Response(reply.body, status=reply.status, headers=headers)

    async def route(self, request, method, parts, query, session):
        # Routes that read no stored rows, and so need no workspace.
        match (method, parts):
            case ("GET", ["status"]):
                return _json(await self.status(session))
            case ("GET", ["analysis"]):
                result, _ = await self.compute(parse_params(query))
                return _json(result)
            case ("GET", ["analysis.tex"]):
                result, _ = await self.compute(parse_params(query))
                return _text(to_latex(result["report"]))
            case ("POST", ["analysis"]):
                result, area = await self.compute(parse_params(await self.body(request)))
                return _json({**result, "area": ar.to_geojson(area, result["request"]["radius_m"])})
            case ("POST", ["workspace"]):
                if not self.guests_allowed():
                    raise Refused(
                        "New workspaces belong to Rocky Branches accounts. Sign in on the "
                        "map page and make a command-line key under Your workspace.",
                        403,
                    )
                key = ws.new_key()
                created = await self.create_workspace(key)
                return _json({**self.described(session, created), "key": key}, 201)
            case ("POST", ["workspace", "switch"]):
                return _json(await self.switch(await self.body(request), session))

        # Everything else happens inside the caller's workspace: `w` is its
        # id, and every statement below is limited to it. A path that is not
        # a route at all is turned away first, so it cannot make a workspace.
        if method not in ("GET", "POST", "DELETE") or parts[:1] not in (
            ["workspace"],
            ["analyses"],
            ["batches"],
            ["platform"],
        ):
            raise NotFound
        #
        # Only asking for the workspace makes one. A page that names the
        # workspace it is showing must be in it: if its cookie opens
        # another, or none any more, it is sent back to start afresh.
        showing = session.header("x-rb-workspace")
        asking = (method, parts) == ("GET", ["workspace"])
        found = await self.enter(session, create=asking and not showing)
        if showing and (found is None or showing != found["id"]):
            raise WorkspaceChanged
        if found is None:
            raise Refused(
                "no workspace: ask for one with GET /api/workspace (the map page "
                "does), or send a workspace key",
                401,
            )
        w = found["id"]
        if session.read_only and _writes(method, parts):
            raise Refused(SIGN_IN_TO_SAVE, 401)
        match (method, parts):
            case ("GET", ["workspace"]):
                if session.by_cookie:
                    # The one place the cookie is renewed before it expires.
                    # The page asks this under the lock it also switches
                    # workspace under, so a renewal that arrives late cannot
                    # put back a workspace the browser has since left.
                    self.give_cookie(session, session.key)
                return _json(self.described(session, session.workspace))
            case ("GET", ["workspace", "key"]):
                if session.key is None and session.read_only:
                    raise Refused(SIGN_IN_TO_SAVE, 401)
                if session.key is None:
                    raise Conflict(
                        "This workspace belongs to your Rocky Branches account, so it has "
                        "no browser key. Make a command-line key with POST /api/workspace/key."
                    )
                return _json({**self.described(session, session.workspace), "key": session.key})
            case ("POST", ["workspace", "key"]):
                return _json(await self.new_tenant_key(session), 201)
            case ("POST", ["analyses"]):
                return _json(await self.create_analysis(await self.body(request), session), 201)
            case ("GET", ["analyses"]):
                return _json({"analyses": await self.list_analyses(w)})
            case ("GET", ["analyses", aid]):
                return _json(await self.record(aid, w))
            case ("GET", ["analyses", aid, "report.tex"]):
                record = await self.record(aid, w)
                if not record["result"]:
                    raise NotFound
                return _text(to_latex(record["result"]["report"]))
            case ("GET", ["analyses", aid, "area.geojson"]):
                return _text(json.dumps(await self.area(aid, w)), "application/geo+json")
            case ("POST", ["analyses", aid, "detail"]):
                records = [await self.record(aid, w)]
                return _json(await self.request_details(records, session), 202)
            case ("GET", ["analyses", aid, "detail"]):
                record = await self.record(aid, w)
                return _json({"id": record["id"], "detail": record["detail"]})
            case ("GET", ["analyses", aid, "detail.geojson"]):
                return await self.detail_file(await self.record(aid, w))
            case ("POST", ["analyses", aid, "run"]):
                return _json(await self.run_analysis(aid, session))
            case ("DELETE", ["analyses", aid]):
                record = await self.record(aid, w)
                await self.mark_changed(session)
                await self.execute(
                    "DELETE FROM analyses WHERE id = ?1 AND workspace_id = ?2",
                    record["id"],
                    w,
                )
                await self.delete_details([record])
                return _json({"deleted": record["id"]})
            case ("POST", ["batches"]):
                return _json(await self.create_batch(await self.body(request), session), 201)
            case ("GET", ["batches"]):
                return _json({"batches": await self.list_batches(w)})
            case ("GET", ["batches", bid]):
                return _json(await self.batch(bid, w))
            case ("GET", ["batches", bid, "summary.csv"]):
                batch = await self.batch(bid, w)
                return _text(summary_csv(batch["analyses"]), "text/csv; charset=utf-8")
            case ("POST", ["batches", bid, "detail"]):
                batch = await self.batch(bid, w)
                done = [a for a in batch["analyses"] if a["status"] == "done"]
                if not done:
                    raise Conflict("no site in this batch has finished yet")
                return _json(await self.request_details(done, session), 202)
            case ("DELETE", ["batches", bid]):
                batch = await self.batch(bid, w)
                await self.mark_changed(session)
                await self.execute(
                    "DELETE FROM analyses WHERE batch_id = ?1 AND workspace_id = ?2",
                    batch["id"],
                    w,
                )
                await self.execute(
                    "DELETE FROM batches WHERE id = ?1 AND workspace_id = ?2",
                    batch["id"],
                    w,
                )
                await self.delete_details(batch["analyses"])
                return _json({"deleted": batch["id"]})
            case ("GET", ["platform", "datasets"]):
                return _json(await self.storage_list(session))
            case ("POST", ["platform", "datasets"]):
                data = await self.body(request)
                text = data.get("csv")
                if not isinstance(text, str):
                    raise AnalysisError("missing required field: csv")
                defaults = parse_params({**data, "lat": 0, "lon": 0, "label": ""})
                parse_sites_csv(text, defaults)  # only a usable sites CSV is saved
                name = str(data.get("name") or "").strip() or f"Sites {_now()[:10]}"
                return _json({"saved": await self.storage_save(session, name, text)}, 201)
        raise NotFound

    # -- workspaces --------------------------------------------------------

    async def find_workspace(self, key):
        """The workspace a key opens, or None."""
        if not ws.valid_key(key):
            return None
        sample_key = getattr(self.env, "SAMPLE_WORKSPACE_KEY", None)
        if sample_key and ws.valid_key(str(sample_key)) and ws.same_key(key, str(sample_key)):
            found = await self.rows(WORKSPACE + "WHERE id = ?1", ws.SAMPLE_ID)
        else:
            found = await self.rows(
                WORKSPACE + "WHERE key_hash = ?1 AND id <> ?2",
                ws.key_hash(key),
                ws.SAMPLE_ID,
            )
        return found[0] if found else None

    async def create_workspace(self, key):
        """Make a guest workspace opened by `key`, holding a copy of the sample data.

        The row is written before the copies. If copying fails the request
        fails and the key is never handed out, so the half-made workspace
        is unreachable and `purge` removes it later.
        """
        now = _now()
        wid = _new_id()
        await self.execute(
            "INSERT INTO workspaces (id, key_hash, created_at, last_seen_at) "
            "VALUES (?1, ?2, ?3, ?3)",
            wid,
            ws.key_hash(key),
            now,
        )
        await self.seed(wid)
        return {
            "id": wid,
            "tenant_id": None,
            "created_at": now,
            "last_seen_at": now,
            "changed_at": None,
        }

    async def seed(self, wid):
        """Give workspace `wid` its copy of the sample data."""
        analyses = await self.rows(SAMPLE_PLAN_SQL, ws.SAMPLE_ID)
        batch_copies, copies = ws.plan_seed(analyses, _new_id)
        if copies:
            await self.execute(COPY_ANALYSES_SQL, wid, json.dumps(copies))
        if batch_copies:
            await self.execute(COPY_BATCHES_SQL, wid, json.dumps(batch_copies))
            await self.execute(DROP_ROWS_WITHOUT_BATCH_SQL, wid)

    async def tenant_workspace(self, tenant_id):
        """The tenant's workspace, made (with its sample copy) if this is
        their first visit.

        The unique index on tenant_id keeps requests arriving together from
        making two: each tries to write a row, one wins, and only the one
        whose row won copies the sample data.
        """
        found = await self.rows(WORKSPACE + "WHERE tenant_id = ?1", tenant_id)
        if found:
            return found[0]
        wid = _new_id()
        await self.execute(
            "INSERT OR IGNORE INTO workspaces (id, key_hash, tenant_id, created_at, "
            "last_seen_at) VALUES (?1, NULL, ?2, ?3, ?3)",
            wid,
            tenant_id,
            _now(),
        )
        found = await self.rows(WORKSPACE + "WHERE tenant_id = ?1", tenant_id)
        if found[0]["id"] == wid:
            await self.seed(wid)
        return found[0]

    # -- the platform's say ------------------------------------------------

    def platform(self):
        """The PLATFORM binding, or None where there is none (local runs)."""
        return getattr(self.env, "PLATFORM", None)

    def links(self):
        return {
            "login_url": str(getattr(self.env, "LOGIN_URL", None) or tn.LOGIN_URL),
            "platform_url": str(getattr(self.env, "PLATFORM_URL", None) or tn.PLATFORM_URL),
        }

    async def who(self, session):
        """The signed-in platform customer, as tenant.read_session_answer
        gives them, or None. The platform is asked once per request."""
        if session.who_known:
            return session.who
        token = tn.session_token(session.header("cookie"))
        platform = self.platform()
        who = None
        if token is not None and platform is not None:
            try:
                who = tn.read_session_answer(await platform.forSession(token, tn.SERVICE_ID))
            except Exception:
                traceback.print_exc()
                raise Refused(
                    "We couldn't check your Rocky Branches sign-in just now. "
                    "Please try again in a moment.",
                    503,
                ) from None
        session.who, session.who_known = who, True
        return who

    def admit(self, who):
        if who["access"] != "active":
            raise Refused(tn.refusal(who["access"]), 403)

    async def key_holder_may(self, workspace):
        """A key that opens a tenant's workspace works only while the
        platform still gives that tenant access."""
        tenant_id = workspace.get("tenant_id")
        if not tenant_id:
            return
        platform = self.platform()
        try:
            if platform is None:
                raise RuntimeError("no PLATFORM binding")
            access = tn.read_user_answer(await platform.forUser(tenant_id, tn.SERVICE_ID))
        except Exception:
            traceback.print_exc()
            raise Refused(
                "This workspace belongs to a Rocky Branches account, and the platform "
                "couldn't be asked about it just now. Please try again in a moment.",
                503,
            ) from None
        if access != "active":
            raise Refused(tn.refusal(access), 403)

    async def absorb(self, guest, tenant):
        """Move a guest workspace's own work into a tenant's workspace.

        Its own work is what has no `sample_id`: the analyses and batches it
        ran or built. Its sample copies are left behind, as the tenant has
        their own. The rows move first and the guest workspace goes last, so
        a move that stops halfway is simply finished the next time; the
        copies left behind are removed by `purge` once their workspace is
        gone. Ids do not change, so links to the moved work keep working.
        """
        if guest["id"] == ws.SAMPLE_ID or guest.get("tenant_id") is not None:
            return
        for table in ("batches", "analyses"):
            await self.execute(
                f"UPDATE {table} SET workspace_id = ?2 "
                "WHERE workspace_id = ?1 AND sample_id IS NULL",
                guest["id"],
                tenant["id"],
            )
        if guest["changed_at"] is not None and tenant["changed_at"] is None:
            tenant["changed_at"] = _now()
            await self.execute(
                "UPDATE workspaces SET changed_at = ?2 WHERE id = ?1 AND changed_at IS NULL",
                tenant["id"],
                tenant["changed_at"],
            )
        await self.execute(
            "DELETE FROM workspaces WHERE id = ?1 AND tenant_id IS NULL AND id <> ?2",
            guest["id"],
            ws.SAMPLE_ID,
        )

    def described(self, session, workspace):
        """What a client is told about its workspace and who it is."""
        who = session.who
        mine = who is not None and workspace.get("tenant_id") == who["id"]
        return {
            **_public(workspace),
            # Only someone who can change the sample is told they are in it.
            "sample": workspace["id"] == ws.SAMPLE_ID and not session.read_only,
            "read_only": session.read_only,
            "account": {"email": who["email"]} if mine else None,
            "tenant": workspace.get("tenant_id") is not None,
            **self.links(),
        }

    async def new_tenant_key(self, session):
        """A new command-line key for the caller's tenant workspace. The key
        made before it stops working."""
        workspace = session.workspace
        if workspace.get("tenant_id") is None:
            raise Conflict(
                "A guest workspace's key is the one this browser already holds: "
                "GET /api/workspace/key."
            )
        key = ws.new_key()
        await self.execute(
            "UPDATE workspaces SET key_hash = ?2 WHERE id = ?1", workspace["id"], ws.key_hash(key)
        )
        return {**self.described(session, workspace), "key": key}

    async def enter(self, session, create=False):
        """The caller's workspace, looked up once per request.

        In order: a bearer key opens the workspace it names; a signed-in
        platform customer gets their tenant's workspace (made on their
        first visit, whatever `create` says, since there can only be one);
        anyone else uses the guest workspace their cookie opens. A browser
        without one is given a new guest workspace if `create` is true (only
        GET /api/workspace asks for that); otherwise the answer is None.
        """
        if session.workspace is not None:
            return session.workspace
        bearer = ws.bearer_key(session.header("authorization"))
        if bearer is not None:
            found = await self.find_workspace(bearer)
            if found is None:
                raise Refused("unknown workspace key", 401)
            await self.key_holder_may(found)
            key = bearer
            session.read_only = self.guest_read_only(found)
        else:
            key = ws.cookie_key(session.header("cookie"))
            by_key = await self.find_workspace(key) if key else None
            who = await self.who(session)
            if who is not None and not (by_key and by_key["id"] == ws.SAMPLE_ID):
                self.admit(who)
                found = await self.tenant_workspace(who["id"])
                if create and by_key is not None and by_key.get("tenant_id") is None:
                    await self.absorb(by_key, found)
                    session.clear_cookie = True
                key = None
            else:
                found = by_key
                if found is not None:
                    # A browser can hold a tenant's command-line key too.
                    await self.key_holder_may(found)
                    session.read_only = self.guest_read_only(found)
                elif not self.guests_allowed():
                    # Not signed in: the sample data, to look at only.
                    found = (await self.rows(WORKSPACE + "WHERE id = ?1", ws.SAMPLE_ID))[0]
                    session.read_only = True
                    key = None
                else:
                    if not create:
                        return None
                    key = ws.new_key()
                    found = await self.create_workspace(key)
                    self.give_cookie(session, key)
        if not session.read_only and _age_s(found["last_seen_at"]) > SEEN_EVERY_S:
            await self.execute(
                "UPDATE workspaces SET last_seen_at = ?2 WHERE id = ?1", found["id"], _now()
            )
            # `purge` removes only guest workspaces not seen for a month, so
            # one it could remove always comes through here, and may have gone
            # between the lookup and the line above. Look again: a row that
            # is still there now carries today's date and is safe from it.
            still = await self.rows(WORKSPACE + "WHERE id = ?1", found["id"])
            if still:
                found = still[0]
            elif bearer is not None:
                raise Refused("unknown workspace key", 401)
            elif not create:
                return None
            else:
                key = ws.new_key()
                found = await self.create_workspace(key)
                self.give_cookie(session, key)
        session.workspace, session.key = found, key
        session.by_cookie = bearer is None and key is not None
        return found

    def guests_allowed(self):
        """Whether visitors who are not signed in get guest workspaces they
        can save in (GUEST_WORKSPACES="true"). By default they don't: saving
        needs a Rocky Branches account."""
        return str(getattr(self.env, "GUEST_WORKSPACES", "") or "").lower() in ("true", "1", "yes")

    def guest_read_only(self, workspace):
        """A guest workspace can be looked at but not changed, unless guest
        workspaces are allowed. Tenants' workspaces and the sample (opened
        with its secret) are never read-only."""
        if workspace.get("tenant_id") is not None or workspace["id"] == ws.SAMPLE_ID:
            return False
        return not self.guests_allowed()

    def give_cookie(self, session, key):
        session.cookie = ws.set_cookie(key, ws.is_https(session.request.url))

    async def mark_changed(self, session):
        """Note that the workspace is in use, so `purge` leaves it alone.

        Called once a request is known to be valid and about its own rows,
        just before the statement that changes them: a request that is
        refused leaves the workspace untouched, and one that fails halfway
        has already marked it.
        """
        workspace = session.workspace
        if workspace["changed_at"] is None and workspace["id"] != ws.SAMPLE_ID:
            workspace["changed_at"] = _now()
            await self.execute(
                "UPDATE workspaces SET changed_at = ?2 WHERE id = ?1 AND changed_at IS NULL",
                workspace["id"],
                workspace["changed_at"],
            )

    async def switch(self, data, session):
        """Point this browser at the workspace that `key` opens.

        A signed-in customer always works in their tenant's workspace, so for
        them a guest key moves that workspace's work in instead (see
        `absorb`). The sample's key still switches, for the owner.
        """
        key = data.get("key")
        found = await self.find_workspace(key.strip()) if isinstance(key, str) else None
        if found is None:
            raise AnalysisError("no workspace has that key")
        who = await self.who(session)
        if who is not None and found["id"] != ws.SAMPLE_ID:
            self.admit(who)
            tenant = await self.tenant_workspace(who["id"])
            if found.get("tenant_id") is not None and found["id"] != tenant["id"]:
                raise Conflict(
                    "That key opens another Rocky Branches account's workspace. You are "
                    "signed in, so this browser uses your own account's workspace."
                )
            await self.absorb(found, tenant)
            return {**self.described(session, tenant), "moved": found["id"] != tenant["id"]}
        await self.key_holder_may(found)
        self.give_cookie(session, key.strip())
        return self.described(session, found)

    async def purge(self):
        """Remove guest workspaces that never did anything and are not coming back.

        A workspace with no `changed_at` holds only its untouched copy of
        the sample data, so removing it loses nothing: a browser that
        returns with its key is simply given a new one with a fresh copy.
        A workspace that has run, deleted or built anything is never removed,
        and neither is a tenant's.
        """
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=UNTOUCHED_DAYS)
        ).isoformat(timespec="seconds")
        untouched = "changed_at IS NULL AND last_seen_at < ?1 AND id <> ?2 AND tenant_id IS NULL"
        stale = await self.rows(
            "SELECT json_object('id', id) AS j FROM workspaces "
            f"WHERE {untouched} ORDER BY last_seen_at LIMIT {PURGE_LIMIT}",
            cutoff,
            ws.SAMPLE_ID,
        )
        ids = json.dumps([w["id"] for w in stale])
        # The workspace rows go first, with the test repeated, and the
        # copies only where the workspace is really gone: one that came back
        # to life in between keeps everything.
        await self.execute(
            f"DELETE FROM workspaces WHERE {untouched} "
            "AND id IN (SELECT value FROM json_each(?3))",
            cutoff,
            ws.SAMPLE_ID,
            ids,
        )
        # The copies are found by their workspace being gone, not from the
        # list above. If this run stops here, or one of these statements
        # fails, the next run finds whatever is left. A row that was never
        # given a workspace (see the migration) is not touched.
        left_behind = (
            "workspace_id IS NOT NULL AND workspace_id NOT IN (SELECT id FROM workspaces)"
        )
        for table in ("analyses", "batches"):
            found = await self.rows(
                f"SELECT json_object('n', count(*)) AS j FROM {table} WHERE {left_behind}"
            )
            passes = min(-(-found[0]["n"] // ORPHAN_CHUNK), ORPHAN_PASSES)
            for _ in range(passes):
                await self.execute(
                    f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} "
                    f"WHERE {left_behind} LIMIT {ORPHAN_CHUNK})"
                )
        return len(stale)

    async def scheduled(self, controller, env=None, ctx=None):
        """Cron trigger (see wrangler.jsonc)."""
        removed = await self.purge()
        print(f"purge: {removed} untouched workspace(s) considered")

    # -- storage helpers ---------------------------------------------------

    async def rows(self, sql, *args):
        """Run a query whose single column `j` is a JSON document per row."""
        stmt = self.env.DB.prepare(sql)
        res = await (stmt.bind(*args) if args else stmt).all()
        return [json.loads(r.j) for r in res.results]

    async def execute(self, sql, *args):
        stmt = self.env.DB.prepare(sql)
        await (stmt.bind(*args) if args else stmt).run()

    # -- the customer's platform storage ---------------------------------

    def storage_subject(self, session):
        """Whose storage this request may use: the owner of its workspace.

        Signed in as that owner, the platform is shown their session; a
        tenant workspace opened by a command-line key is named by its tenant
        id, as the access checks do (`key_holder_may`). Anyone else, which is
        a visitor who is not signed in, has none and is asked to sign in.
        """
        workspace = session.workspace or {}
        tenant_id = workspace.get("tenant_id")
        who = session.who
        token = tn.session_token(session.header("cookie"))
        if tenant_id:
            if who is not None and who["id"] == tenant_id and token is not None:
                return st.subject_for_session(token)
            return st.subject_for_user(tenant_id)
        if who is not None and token is not None and not session.read_only:
            # The sample's editor, signed in: their own storage.
            return st.subject_for_session(token)
        raise Refused(SIGN_IN_FOR_STORAGE, 401)

    async def storage_call(self, session, method, read, *args):
        """Ask the platform's storage, as `storage_subject` says, and read
        its answer. What the customer can fix is passed on with its status;
        anything else is refused with 503 rather than guessed at."""
        subject = self.storage_subject(session)
        platform = self.platform()
        try:
            if platform is None:
                raise RuntimeError("no PLATFORM binding")
            return read(await getattr(platform, method)(subject, tn.SERVICE_ID, *args))
        except st.StorageRefused as exc:
            raise Refused(str(exc), exc.status) from None
        except Exception:
            traceback.print_exc()
            raise Refused(
                "We couldn't reach your Rocky Branches storage just now. "
                "Please try again in a moment.",
                503,
            ) from None

    async def storage_list(self, session):
        listed = await self.storage_call(session, "datasets", st.read_list)
        # The platform's Data page, where the customer's datasets are listed.
        return {**listed, "datasets_url": self.links()["platform_url"] + "/data"}

    async def storage_read(self, session, dataset_id, file_id):
        return await self.storage_call(session, "readDataset", st.read_file, dataset_id, file_id)

    async def storage_save(self, session, name, text):
        if len(text.encode("utf-8")) > st.MAX_SAVE_BYTES:
            raise AnalysisError("that CSV is too large to save to your storage (5 MB at most)")
        return await self.storage_call(
            session, "saveDataset", st.read_saved, name[:120], st.filename_for(name), text
        )

    async def body(self, request):
        text = await request.text()
        if len(text) > MAX_BODY_BYTES:
            raise AnalysisError("request body is too large")
        try:
            data = json.loads(text)
        except ValueError:
            raise AnalysisError("request body must be JSON") from None
        if not isinstance(data, dict):
            raise AnalysisError("request body must be a JSON object")
        return data

    async def record(self, aid, w):
        """A stored analysis of workspace `w`, by its id or its sample's id."""
        found = await self.rows(FULL_RECORD_SQL, aid, w)
        if not found:
            raise NotFound
        return found[0]

    # -- routes ------------------------------------------------------------

    async def status(self, session):
        tiles = await self.env.DB.prepare(
            "SELECT dataset, layer, count(*) AS tiles FROM raster_tiles "
            "GROUP BY dataset, layer"
        ).all()
        counts = await self.env.DB.prepare(
            "SELECT (SELECT count(*) FROM counties) AS counties, "
            "(SELECT count(DISTINCT geoid) FROM county_population) AS with_population"
        ).first()
        # Reported, never made: opening the page alone creates nothing. Who
        # is signed in is shown even when the workspace cannot be.
        account, problem, workspace = None, None, None
        try:
            who = await self.who(session)
            if who is None:
                workspace = await self.enter(session)
            else:
                account = {"email": who["email"], "access": who["access"]}
        except Refused as exc:
            problem = str(exc)
        return {
            "ok": True,
            "workspace": self.described(session, workspace) if workspace else None,
            "account": account,
            "account_problem": problem,
            **self.links(),
            "active": {
                "roads": self.env.ROADS_DATASET,
                "counties": self.env.COUNTIES_DATASET,
            },
            "raster_tiles": [
                {"dataset": r.dataset, "layer": r.layer, "tiles": r.tiles}
                for r in tiles.results
            ],
            "counties": counts.counties,
            "counties_with_population": counts.with_population,
        }

    async def create_analysis(self, data, session):
        w = session.workspace["id"]
        params = parse_params(data)
        result, area = await self.compute(params)
        await self.mark_changed(session)
        row = {
            "id": _new_id(),
            "workspace_id": w,
            "batch_id": None,
            "seq": 0,
            "created_at": _now(),
            **params.to_dict(),
            **_stored_fields(result, area),
        }
        await self.execute(INSERT_SQL, json.dumps([row]))
        return await self.record(row["id"], w)

    async def list_analyses(self, w):
        return await self.rows(
            RECORD_SQL + "WHERE workspace_id = ?1 AND batch_id IS NULL "
            f"ORDER BY created_at DESC, id LIMIT {LIST_LIMIT}",
            w,
        )

    async def area(self, aid, w):
        found = await self.rows(
            "SELECT json_object('h', hex(area), 'radius_m', radius_m) AS j "
            f"FROM analyses WHERE id = {OWN_ANALYSIS} AND area IS NOT NULL",
            aid,
            w,
        )
        if not found:
            raise NotFound
        stored = ar.decode(bytes.fromhex(found[0]["h"]))
        return ar.to_geojson(stored, found[0]["radius_m"])

    async def run_analysis(self, aid, session):
        w = session.workspace["id"]
        record = await self.record(aid, w)
        aid = record["id"]
        if record["status"] == "done":
            return record
        await self.mark_changed(session)
        try:
            result, area = await self.compute(parse_params(record["request"]))
            fields = _stored_fields(result, area)
        except AnalysisError as exc:
            # A site that cannot be analysed (no road nearby, no data loaded)
            # is a result for that row, not a failure of the request.
            fields = {"status": "failed", "error": str(exc), "completed_at": _now()}
        await self.execute(FINISH_SQL, aid, json.dumps(fields))
        return await self.record(aid, w)

    async def create_batch(self, data, session):
        """A new batch, every row pending. The sites come from `csv` (text)
        or from a CSV in the customer's platform storage (`dataset_id`, and
        `file_id` for a dataset with several). With `save_to_platform`, text
        given as `csv` is also saved there, as `dataset_name`, once it has
        been checked; the batch is made only if that worked."""
        w = session.workspace["id"]
        defaults = parse_params({**data, "lat": 0, "lon": 0, "label": ""})
        try:
            ref = st.dataset_ref(data)
        except ValueError as exc:
            raise AnalysisError(str(exc)) from None
        source = saved = None
        if ref is not None:
            if data.get("csv") is not None:
                raise AnalysisError("give the sites as csv or as dataset_id, not both")
            found = await self.storage_read(session, *ref)
            csv_text, source = found["text"], found["source"]
        else:
            csv_text = data.get("csv")
            if not isinstance(csv_text, str):
                raise AnalysisError(
                    "missing required field: csv (or dataset_id, for a CSV in your "
                    "Rocky Branches storage)"
                )
        sites = parse_sites_csv(csv_text, defaults)
        created = _now()
        label = str(data.get("label") or "").strip()
        if ref is None and data.get("save_to_platform") in (True, 1, "true", "1", "yes"):
            name = str(data.get("dataset_name") or "").strip() or label or f"Sites {created[:10]}"
            saved = await self.storage_save(session, name, csv_text)
        if not label and source is not None:
            label = source["name"]
        label = label or f"Batch {created[:10]}"
        batch_id = _new_id()
        await self.mark_changed(session)
        rows = [
            {
                "id": _new_id(),
                "workspace_id": w,
                "batch_id": batch_id,
                "seq": seq,
                "status": "pending",
                "created_at": created,
                **site.to_dict(),
            }
            for seq, site in enumerate(sites)
        ]
        await self.execute(
            "INSERT INTO batches (id, workspace_id, label, created_at) "
            "VALUES (?1, ?2, ?3, ?4)",
            batch_id,
            w,
            label[:120],
            created,
        )
        await self.execute(INSERT_SQL, json.dumps(rows))
        made = await self.batch(batch_id, w)
        if source is not None:
            made["source"] = source
        if saved is not None:
            made["saved"] = saved
        return made

    async def list_batches(self, w):
        return await self.rows(
            BATCHES_SQL + "WHERE b.workspace_id = ?1 "
            f"GROUP BY b.id ORDER BY b.created_at DESC, b.id LIMIT {LIST_LIMIT}",
            w,
        )

    async def batch(self, bid, w):
        """A batch of workspace `w` and its rows, by its id or its sample's id."""
        found = await self.rows(
            BATCHES_SQL + f"WHERE b.id = {OWN_BATCH} GROUP BY b.id", bid, w
        )
        if not found:
            raise NotFound
        batch = found[0]
        batch["analyses"] = await self.rows(
            RECORD_SQL + "WHERE batch_id = ?1 AND workspace_id = ?2 ORDER BY seq",
            batch["id"],
            w,
        )
        return batch

    async def load_tiles(self, window, roads_dataset, counties_dataset):
        """The decompressed road and county tiles inside `window`."""
        res = (
            await self.env.DB.prepare(TILES_SQL)
            .bind(
                roads_dataset,
                counties_dataset,
                window.ty0,
                window.ty1,
                window.tx0,
                window.tx1,
            )
            .all()
        )
        tiles = {"roads": {}, "counties": {}}
        for r in res.results:
            tiles[r.layer][(int(r.tx), int(r.ty))] = zlib.decompress(
                bytes.fromhex(r.h)
            )
        return tiles

    async def compute(self, params):
        """Run one analysis. Returns (API result, reachable-area grid)."""
        p = params
        window = plan_window(p.lat, p.lon, p.radius_m)
        db = self.env.DB

        t0 = time.perf_counter()
        tiles = await self.load_tiles(
            window, self.env.ROADS_DATASET, self.env.COUNTIES_DATASET
        )
        t1 = time.perf_counter()

        found = analyze(window, p.radius_m, tiles["roads"], tiles["counties"])
        t2 = time.perf_counter()

        kept = {
            geoid: cells
            for geoid, cells in found.county_cells.items()
            if cells * CELL_KM2 >= p.min_km2
        }
        ids = json.dumps(sorted(kept))
        county_rows = await db.prepare(COUNTIES_SQL).bind(ids).all()
        pop_rows = (
            await db.prepare(POPULATION_SQL)
            .bind(ids, json.dumps(list(REPORT_YEARS)))
            .all()
        )
        population = {}
        for r in pop_rows.results:
            population.setdefault(int(r.geoid), {})[int(r.year)] = int(r.population)
        counties = [
            {
                "geoid": int(r.geoid),
                "name": r.name,
                "state": r.stusps,
                "reached_km2": round(kept[int(r.geoid)] * CELL_KM2, 2),
                "population": population.get(int(r.geoid)),
            }
            for r in county_rows.results
        ]
        t3 = time.perf_counter()

        warnings = []
        if found.uncovered_tiles:
            warnings.append(
                "Road data is not loaded for part of the search area "
                f"({found.uncovered_tiles} land tiles within the radius), "
                "so the reachable area is cut off there."
            )

        result = {
            "request": p.to_dict(),
            "datasets": {
                "roads": self.env.ROADS_DATASET,
                "counties": self.env.COUNTIES_DATASET,
            },
            "start": {
                "lat": round(found.start_lat, 5),
                "lon": round(found.start_lon, 5),
                "moved_to_nearest_road": found.snapped,
            },
            "reachable": {
                "km2": round(found.reached_km2, 1),
                "bbox": [round(v, 4) for v in found.bbox],
                "counties_reached": len(found.county_cells),
                "counties_below_min_km2": len(found.county_cells) - len(kept),
            },
            "warnings": warnings,
            "report": build_report(counties, p.tons_per_person),
            "timing_ms": {
                "load_tiles": round((t1 - t0) * 1000, 1),
                "search": round((t2 - t1) * 1000, 1),
                "counties": round((t3 - t2) * 1000, 1),
            },
        }
        return result, found.area

    # -- detailed results --------------------------------------------------

    async def request_details(self, records, session):
        """Queue a detailed result for each finished record that has none.

        Records already queued, running or done are left alone, except a
        job that has been queued or running for longer than DETAIL_STALE_S,
        which is taken to be lost and queued again. A failed one is retried.
        """
        for record in records:
            if record["status"] != "done":
                raise Conflict(
                    "the analysis has not finished, so it has no detailed result yet"
                )
        wanted = []
        for record in records:
            d = record["detail"]
            if d is None or d["status"] == "failed":
                wanted.append(record["id"])
            elif d["status"] in ("queued", "running") and (
                _age_s(d["requested_at"]) > DETAIL_STALE_S
            ):
                wanted.append(record["id"])
        if wanted:
            await self.mark_changed(session)
            await self.execute(DETAIL_QUEUED_SQL, json.dumps(wanted), _now())
            for i in range(0, len(wanted), QUEUE_SEND_LIMIT):
                await self.env.DETAIL_QUEUE.sendBatch(
                    [{"body": json.dumps({"id": aid})} for aid in wanted[i : i + QUEUE_SEND_LIMIT]]
                )
        ids = json.dumps([r["id"] for r in records])
        found = await self.rows(
            "SELECT json_object('id', id, 'detail', " + DETAIL_JSON + ") AS j "
            "FROM analyses WHERE id IN (SELECT value FROM json_each(?1)) "
            "ORDER BY batch_id, seq",
            ids,
        )
        return {"queued": len(wanted), "analyses": found}

    async def detail_file(self, record):
        aid = record["id"]
        d = record["detail"]
        if d is None:
            raise Conflict(
                f"no detailed result has been asked for; POST /api/analyses/{aid}/detail"
            )
        if d["status"] == "failed":
            raise Conflict(f"the detailed result failed: {d['error']}")
        if d["status"] != "done":
            raise Conflict(f"the detailed result is not ready yet ({d['status']})")
        obj = await self.env.DETAILS.get(dt.object_key(aid))
        if obj is None:
            raise NotFound
        stem = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in record["request"]["label"])
        filename = f"{stem or aid}-detail.geojson"
        return Reply(
            obj.body,
            headers={
                "content-type": "application/geo+json",
                "content-disposition": f'attachment; filename="{filename}"',
            },
        )

    async def delete_details(self, records):
        keys = [dt.object_key(r["id"]) for r in records if r["detail"] is not None]
        # R2 deletes at most 1000 keys per call.
        for i in range(0, len(keys), 1000):
            await self.env.DETAILS.delete(keys[i : i + 1000])

    async def finish_detail(self, aid, **fields):
        fields.setdefault("completed_at", _now())
        await self.execute(DETAIL_FINISH_SQL, aid, json.dumps(fields))

    async def build_detail(self, aid):
        """Run an analysis's search again and store the detailed result.

        Uses the datasets the stored result was computed from, so the file
        matches the report even if the Worker has since moved to new data.
        """
        found = await self.rows(QUEUED_RECORD_SQL, aid)
        if not found:
            return  # deleted while it waited in the queue
        record = found[0]
        if record["status"] != "done" or record["detail"] is None:
            return
        await self.execute(
            "UPDATE analyses SET detail_status = 'running' WHERE id = ?1", aid
        )
        request = record["request"]
        datasets = record["result"]["datasets"]
        try:
            params = parse_params(request)
            window = plan_window(params.lat, params.lon, params.radius_m)
            tiles = await self.load_tiles(window, datasets["roads"], datasets["counties"])
            analysis = analyze(
                window, params.radius_m, tiles["roads"], tiles["counties"], keep_cells=True
            )
        except AnalysisError as exc:
            await self.finish_detail(aid, status="failed", error=str(exc))
            return
        text = dt.to_geojson(analysis, params.to_dict(), datasets, aid)
        points = len(analysis.cells)
        del analysis, tiles
        await self.env.DETAILS.put(
            dt.object_key(aid),
            text,
            {"httpMetadata": {"contentType": "application/geo+json"}},
        )
        await self.finish_detail(
            aid, status="done", error=None, points=points, bytes=len(text)
        )

    async def queue(self, batch, env=None, ctx=None):
        """Queue consumer: build the detailed results named in `batch`.

        The Workers runtime calls this as `queue(batch, env, ctx)`; `env` and
        `ctx` are already on `self`, so they are accepted and ignored.
        """
        for message in batch.messages:
            try:
                aid = str(json.loads(message.body)["id"])
            except (TypeError, ValueError, KeyError):
                print(f"detail queue: ignoring malformed message {message.body!r}")
                message.ack()
                continue
            try:
                await self.build_detail(aid)
                message.ack()
            except Exception:
                traceback.print_exc()
                if message.attempts >= DETAIL_ATTEMPTS:
                    await self.finish_detail(
                        aid,
                        status="failed",
                        error=f"internal error after {message.attempts} attempts",
                    )
                    message.ack()
                else:
                    message.retry()
