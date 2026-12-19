"""Tests for the command-line client, run against a stand-in for the Worker."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from click.testing import CliRunner

from rb_road_network import cli as cli_module
from rb_road_network.cli import _stem, cli
from rb_road_network.client import ApiError, Client, KeyStore

YEARS = [2010, 2015, 2020, 2025, 2030]


def _result(label):
    return {
        "request": {"label": label},
        "start": {"lat": 33.732, "lon": -84.4166, "moved_to_nearest_road": True},
        "reachable": {"km2": 1234.5},
        "warnings": ["Road data is not loaded for part of the search area."],
        "report": {
            "years": YEARS,
            "base_year": 2015,
            "target_year": 2030,
            "counties": [
                {"name": "Fulton", "state": "GA", "population": [1, 2000, 3, 4, 2500]},
                {"name": "DeKalb", "state": "GA", "population": [1, 1000, 3, 4, 1100]},
            ],
            "missing_population": [{"name": "Lost", "state": "VA"}],
            "totals": [2, 3000, 6, 8, 3600],
            "population_increase": 600,
            "percent_increase": 20.0,
            "tons_per_person": 4.5,
            "tons_base": 13500.0,
            "tons_target": 16200.0,
            "tons_increase": 2700.0,
        },
    }


class FakeWorker:
    """The parts of the API the client uses, held in memory."""

    def __init__(self):
        self.analyses = {}
        self.batches = {}
        self.requests = []  # (method, path, headers, body)
        self.fail_sites = set()  # labels whose run ends as 'failed'
        self.redirect_to = None
        self.details = {}  # analysis id -> polls left before it is done
        self.detail_polls = 1  # polls that answer 'running' before 'done'
        self.fail_details = set()  # labels whose detailed result fails
        self.has_workspaces = True  # False: a Worker from before workspaces
        self.keys = {}  # workspace key -> workspace id
        self.caller = None  # workspace of the request being handled
        self.read_only = set()  # workspaces that can be read but not changed
        self.fail_deletes = set()  # analysis ids whose delete fails
        self.gone_before_delete = set()  # ids deleted elsewhere after the lookup
        self.storage = {}  # dataset id -> a CSV in the platform storage

    def own(self, aid):
        return aid in self.analyses and self.analyses[aid]["workspace"] == self.caller

    def resolve(self, aid):
        """As the real Worker: a sample's id names the caller's copy of it."""
        if self.own(aid):
            return aid
        copies = [k for k, a in self.analyses.items() if a.get("sample_id") == aid and self.own(k)]
        return copies[0] if copies else aid

    def own_batch(self, bid):
        return bid in self.batches and self.batches[bid]["workspace"] == self.caller

    def record(self, aid, full=False):
        a = self.analyses[aid]
        out = {
            "id": aid,
            "status": a["status"],
            "error": a.get("error"),
            "request": a["request"],
            "summary": None,
            "batch_id": next((b for b, v in self.batches.items() if aid in v["ids"]), None),
            "sample_id": a.get("sample_id"),
            "created_at": "2026-12-10T15:42:00Z",
        }
        if a["status"] == "done":
            out["summary"] = {
                "counties": 2,
                "reached_km2": 1234.5,
                "population_base": 3000,
                "population_target": 3600,
            }
        if full:
            out["result"] = _result(a["request"]["label"]) if a["status"] == "done" else None
        return out

    def handle(self, method, path, body, headers=None):
        parts = [p for p in path.split("/") if p]
        self.caller = None
        if self.has_workspaces and parts[:2] != ["api", "status"]:
            if (method, parts) == ("POST", ["api", "workspace"]):
                key = f"rbw_{len(self.keys) + 1:064d}"
                self.keys[key] = f"w{len(self.keys) + 1}"
                return 201, {"id": self.keys[key], "sample": False, "key": key}
            sent = {k.lower(): v for k, v in (headers or {}).items()}.get("authorization", "")
            self.caller = self.keys.get(sent.removeprefix("Bearer "))
            if self.caller is None:
                return 401, {"error": "unknown workspace key"}
            if (method, parts) == ("GET", ["api", "workspace"]):
                return 200, {
                    "id": self.caller,
                    "sample": False,
                    "read_only": self.caller in self.read_only,
                }
            if self.caller in self.read_only and method != "GET":
                return 401, {"error": "Sign in with your Rocky Branches account to save."}
        if parts[:2] == ["api", "analyses"] and len(parts) == 3:
            parts[2] = self.resolve(parts[2])
        match (method, parts):
            case ("GET", ["api", "status"]):
                # As the real Worker: one with workspaces always says so.
                return 200, {
                    **({"workspace": None} if self.has_workspaces else {}),
                    "ok": True,
                    "active": {"roads": "osm-test", "counties": "tl-test"},
                    "raster_tiles": [{"dataset": "osm-test", "layer": "roads", "tiles": 1500}],
                    "counties": 3108,
                    "counties_with_population": 3069,
                }
            case ("POST", ["api", "analyses"]):
                if not -90 < body["lat"] < 90:
                    return 400, {"error": "lat/lon out of range"}
                aid = f"a{len(self.analyses) + 1}"
                self.analyses[aid] = {"status": "done", "request": body, "workspace": self.caller}
                return 201, self.record(aid, full=True)
            case ("GET", ["api", "analyses"]):
                # As the real Worker: newest first, without the sites of batches.
                in_batches = {a for b in self.batches.values() for a in b["ids"]}
                mine = [a for a in self.analyses if self.own(a) and a not in in_batches]
                return 200, {"analyses": [self.record(a) for a in reversed(mine)]}
            case ("GET", ["api", "analyses", aid]) if self.own(aid):
                return 200, self.record(aid, full=True)
            case ("DELETE", ["api", "analyses", aid]) if self.own(aid):
                if aid in self.fail_deletes:
                    return 500, {"error": "internal error"}
                if aid in self.gone_before_delete:
                    del self.analyses[aid]
                    return 404, {"error": "not found"}
                del self.analyses[aid]
                return 200, {"deleted": aid}
            case ("GET", ["api", "analyses", aid, "report.tex"]) if self.own(aid):
                return 200, "\\begin{tabular}\n"
            case ("GET", ["api", "analyses", aid, "area.geojson"]) if self.own(aid):
                return 200, '{"type": "FeatureCollection", "features": []}'
            case ("POST", ["api", "analyses", aid, "run"]) if self.own(aid):
                a = self.analyses[aid]
                if a["request"]["label"] in self.fail_sites:
                    a.update(status="failed", error="no road within reach of the start point")
                else:
                    a.update(status="done", error=None)
                return 200, self.record(aid)
            case ("POST", ["api", "analyses", aid, "detail"]) if self.own(aid):
                self.details.setdefault(aid, self.detail_polls)
                return 202, {"queued": 1, "analyses": [{"id": aid}]}
            case ("POST", ["api", "batches", bid, "detail"]) if self.own_batch(bid):
                done = [a for a in self.batches[bid]["ids"] if self.analyses[a]["status"] == "done"]
                for aid in done:
                    self.details.setdefault(aid, self.detail_polls)
                return 202, {"queued": len(done), "analyses": [{"id": a} for a in done]}
            case ("GET", ["api", "analyses", aid, "detail"]) if self.own(aid):
                if aid not in self.details:
                    return 200, {"id": aid, "detail": None}
                if self.analyses[aid]["request"]["label"] in self.fail_details:
                    return 200, {"id": aid, "detail": {"status": "failed", "error": "boom"}}
                if self.details[aid] > 0:
                    self.details[aid] -= 1
                    return 200, {"id": aid, "detail": {"status": "running"}}
                return 200, {"id": aid, "detail": {"status": "done", "points": 6211}}
            case ("GET", ["api", "analyses", aid, "detail.geojson"]) if self.own(aid):
                return 200, '{"type": "FeatureCollection", "features": ["detail"]}'
            case ("GET", ["api", "platform", "datasets"]):
                return 200, {"sources": list(self.storage.values()), "truncated": False}
            case ("POST", ["api", "platform", "datasets"]):
                return 201, {"saved": self.store(body["name"], body["csv"])}
            case ("POST", ["api", "batches"]):
                saved = source = None
                if body.get("dataset_id"):
                    source = self.storage.get(body["dataset_id"])
                    if source is None:
                        return 404, {"error": "We couldn't find that dataset."}
                    body = {**body, "csv": source["text"], "label": body.get("label") or source["name"]}
                elif body.get("save_to_platform"):
                    saved = self.store(body["dataset_name"], body["csv"])
                lines = [ln for ln in body["csv"].splitlines()[1:] if ln.strip()]
                bid = f"b{len(self.batches) + 1}"
                ids = []
                for line in lines:
                    site, lat, lon = line.split(",")
                    aid = f"a{len(self.analyses) + 1}"
                    self.analyses[aid] = {
                        "status": "pending",
                        "request": {"label": site, "lat": float(lat), "lon": float(lon)},
                        "workspace": self.caller,
                    }
                    ids.append(aid)
                self.batches[bid] = {"label": body["label"], "ids": ids, "workspace": self.caller}
                made = self.batch(bid)
                if source:
                    made["source"] = source
                if saved:
                    made["saved"] = saved
                return 201, made
            case ("GET", ["api", "batches", bid]) if self.own_batch(bid):
                return 200, self.batch(bid)
            case ("GET", ["api", "batches", bid, "summary.csv"]) if self.own_batch(bid):
                return 200, "site,lat,lon\n"
        return 404, {"error": "not found"}

    def store(self, name, text):
        n = len(self.storage) + 1
        entry = {
            "datasetId": f"d{n}", "fileId": f"f{n}", "name": name,
            "filename": f"{name}.csv", "status": "processing", "text": text,
        }  # fmt: skip
        self.storage[entry["datasetId"]] = entry
        return entry

    def batch(self, bid):
        b = self.batches[bid]
        return {"id": bid, "label": b["label"], "analyses": [self.record(a) for a in b["ids"]]}


@pytest.fixture
def worker():
    fake = FakeWorker()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            length = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            fake.requests.append((self.command, self.path, dict(self.headers), body))
            if fake.redirect_to:
                self.send_response(302)
                self.send_header("location", fake.redirect_to)
                self.end_headers()
                return
            status, payload = fake.handle(self.command, self.path, body, dict(self.headers))
            data = (payload if isinstance(payload, str) else json.dumps(payload)).encode()
            self.send_response(status)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = _serve

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    fake.url = f"http://127.0.0.1:{server.server_port}"
    yield fake
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def no_poll_wait(monkeypatch):
    monkeypatch.setattr(cli_module, "POLL_S", 0)


@pytest.fixture(autouse=True)
def config_dir(tmp_path_factory, monkeypatch):
    """Keep saved workspace keys out of the real configuration directory."""
    path = tmp_path_factory.mktemp("config")
    monkeypatch.setenv("RB_CONFIG_DIR", str(path))
    monkeypatch.delenv("RB_WORKSPACE_KEY", raising=False)
    return path


def sent(worker, method, path):
    """Bodies of the requests the client made to one route."""
    return [r[3] for r in worker.requests if (r[0], r[1]) == (method, path)]


def invoke(worker, *args):
    return CliRunner().invoke(cli, ["--url", worker.url, *args])


def test_status(worker):
    result = invoke(worker, "status")
    assert result.exit_code == 0, result.output
    assert "osm-test / roads: 1,500 tiles" in result.output
    assert "3,069 with population figures" in result.output


def test_run_prints_the_table_and_saves_three_files(worker, tmp_path):
    out = tmp_path / "reports" / "atlanta.tex"
    result = invoke(
        worker, "run", "--lat", "33.732", "--lon", "-84.4166", "-r", "50000",
        "-t", "5", "--name", "Atlanta", "-f", str(out),
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert sent(worker, "POST", "/api/analyses") == [{
        "lat": 33.732, "lon": -84.4166, "radius_m": 50000.0,
        "tons_per_person": 5.0, "min_km2": 0.0, "label": "Atlanta",
    }]  # fmt: skip
    assert "Fulton" in result.output and "3,600" in result.output
    assert "600 more people (20.0%)" in result.output
    assert "Start point moved to the nearest road" in result.output
    assert "Road data is not loaded" in result.output
    assert "Lost, VA" in result.output
    assert f"Map: {worker.url}/#a/a1" in result.output
    assert out.read_text().startswith("\\begin{tabular}")
    assert json.loads(out.with_suffix(".json").read_text())["id"] == "a1"
    assert json.loads(out.with_suffix(".geojson").read_text())["type"] == "FeatureCollection"


def test_run_default_output_is_named_after_the_site(worker, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = invoke(worker, "run", "--lat", "33", "--lon", "-84", "--name", "Pigeon Point/2")
    assert result.exit_code == 0, result.output
    assert (tmp_path / "output" / "Pigeon_Point_2.tex").exists()


def test_run_reports_the_workers_error(worker, tmp_path):
    result = invoke(worker, "run", "--lat", "95", "--lon", "-84", "-f", str(tmp_path / "x.tex"))
    assert result.exit_code == 1
    assert "Error: lat/lon out of range" in result.output
    assert not (tmp_path / "x.tex").exists()


def test_batch_runs_every_site_and_writes_the_summary(worker, tmp_path):
    sites = tmp_path / "sites.csv"
    sites.write_text("site,lat,lon\nSavannah,32.07,-81.10\nNowhere,30.0,-80.0\nAtlanta,33.7,-84.4\n")
    worker.fail_sites.add("Nowhere")
    out = tmp_path / "out"
    result = invoke(worker, "batch", "--csv", str(sites), "-o", str(out))
    assert result.exit_code == 1  # one site failed
    assert "Batch b1 (sites): 3 site(s)" in result.output
    assert "[1/3] Savannah: 2 counties, 3,000 to 3,600 people" in result.output
    assert "[2/3] Nowhere: failed: no road within reach" in result.output
    assert "1 site(s) failed." in result.output
    assert sorted(p.name for p in out.iterdir()) == [
        "Atlanta.geojson", "Atlanta.json", "Atlanta.tex",
        "Savannah.geojson", "Savannah.json", "Savannah.tex",
        "batch_b1_summary.csv",
    ]  # fmt: skip
    # The saved result is the full record, not the summary the run returns.
    assert "report" in json.loads((out / "Savannah.json").read_text())["result"]
    [created] = sent(worker, "POST", "/api/batches")
    assert created["radius_m"] == 75000 and created["csv"].startswith("site,lat,lon")


def test_batch_resume_runs_only_what_is_left(worker, tmp_path):
    sites = tmp_path / "sites.csv"
    sites.write_text("site,lat,lon\nA,32,-81\nB,33,-84\n")
    worker.fail_sites.add("B")
    assert invoke(worker, "batch", "--csv", str(sites), "-o", str(tmp_path)).exit_code == 1

    def runs():
        return [path for method, path, _, _ in worker.requests if path.endswith("/run")]

    worker.requests.clear()
    result = invoke(worker, "batch", "--resume", "b1", "-o", str(tmp_path))
    assert result.exit_code == 1 and runs() == []  # failed sites are left alone

    worker.fail_sites.clear()
    result = invoke(worker, "batch", "--resume", "b1", "--retry-failed", "-o", str(tmp_path))
    assert result.exit_code == 0, result.output
    assert runs() == ["/api/analyses/a2/run"]
    assert (tmp_path / "B.tex").exists()


def test_batch_gives_sites_with_the_same_name_separate_files(worker, tmp_path):
    sites = tmp_path / "sites.csv"
    sites.write_text("site,lat,lon\nPit,32,-81\nPit,33,-84\n,34,-85\n")
    result = invoke(worker, "batch", "--csv", str(sites), "-o", str(tmp_path / "out"))
    assert result.exit_code == 0, result.output
    names = {p.stem for p in (tmp_path / "out").glob("*.tex")}
    assert names == {"Pit", "Pit_2", "site_3"}


def test_batch_needs_exactly_one_of_csv_and_resume(worker, tmp_path):
    assert invoke(worker, "batch").exit_code == 2
    sites = tmp_path / "sites.csv"
    sites.write_text("site,lat,lon\n")
    assert invoke(worker, "batch", "--csv", str(sites), "--resume", "b1").exit_code == 2
    assert invoke(worker, "batch", "--csv", str(sites), "--dataset", "d1").exit_code == 2
    assert invoke(worker, "batch", "--resume", "b1", "--file", "f1").exit_code == 2
    assert invoke(worker, "batch", "--dataset", "d1", "--save-to-platform", "x").exit_code == 2


def test_batch_from_a_csv_in_platform_storage(worker, tmp_path):
    worker.store("Georgia sites", "site,lat,lon\nSavannah,32.07,-81.10\n")
    result = invoke(worker, "batch", "--dataset", "d1", "-o", str(tmp_path / "out"))
    assert result.exit_code == 0, result.output
    assert "Sites from your storage: Georgia sites (Georgia sites.csv)" in result.output
    assert "Batch b1 (Georgia sites): 1 site(s)" in result.output
    [created] = sent(worker, "POST", "/api/batches")
    assert created["dataset_id"] == "d1" and "csv" not in created and "label" not in created
    assert (tmp_path / "out" / "Savannah.tex").exists()


def test_batch_saves_its_csv_to_platform_storage(worker, tmp_path):
    sites = tmp_path / "georgia.csv"
    sites.write_text("site,lat,lon\nSavannah,32.07,-81.10\n")
    result = invoke(worker, "batch", "--csv", str(sites), "--save-to-platform", "", "-o", str(tmp_path))
    assert result.exit_code == 0, result.output
    assert "Saved to your Rocky Branches storage as georgia" in result.output
    [created] = sent(worker, "POST", "/api/batches")
    assert created["save_to_platform"] is True and created["dataset_name"] == "georgia"


def test_datasets_lists_and_saves(worker, tmp_path):
    result = invoke(worker, "datasets")
    assert result.exit_code == 0 and "No CSV files in your storage yet." in result.output
    sites = tmp_path / "later.csv"
    sites.write_text("site,lat,lon\nA,32,-81\n")
    saved = invoke(worker, "datasets", "save", str(sites), "--name", "For later")
    assert saved.exit_code == 0, saved.output
    assert "Saved as For later: dataset d1, file f1" in saved.output
    listed = invoke(worker, "datasets")
    assert "d1  f1  For later  (For later.csv, processing)" in listed.output
    [body] = sent(worker, "POST", "/api/platform/datasets")
    assert body == {"name": "For later", "csv": "site,lat,lon\nA,32,-81\n"}


def test_unknown_batch(worker):
    result = invoke(worker, "batch", "--resume", "nope")
    assert result.exit_code == 1 and "not found" in result.output


def test_access_service_token_is_sent(worker, monkeypatch):
    monkeypatch.setenv("RB_ACCESS_CLIENT_ID", "abc.access")
    monkeypatch.setenv("RB_ACCESS_CLIENT_SECRET", "s3cret")
    assert invoke(worker, "status").exit_code == 0
    headers = {k.lower(): v for k, v in worker.requests[0][2].items()}
    assert headers["cf-access-client-id"] == "abc.access"
    assert headers["cf-access-client-secret"] == "s3cret"
    assert headers["user-agent"] == "rb-road-network-cli"


def test_access_login_redirect_is_explained(worker):
    worker.redirect_to = "https://team.cloudflareaccess.com/cdn-cgi/access/login/x"
    result = invoke(worker, "status")
    assert result.exit_code == 1
    assert "behind Cloudflare Access" in result.output
    assert "RB_ACCESS_CLIENT_ID" in result.output


def test_unreachable_worker():
    result = CliRunner().invoke(cli, ["--url", "http://127.0.0.1:9", "status"])
    assert result.exit_code == 1 and "could not reach http://127.0.0.1:9" in result.output


def test_url_from_environment(worker, monkeypatch):
    monkeypatch.setenv("RB_API_URL", worker.url + "/")
    result = CliRunner().invoke(cli, ["status"])
    assert result.exit_code == 0 and f"Worker: {worker.url}\n" in result.output


def test_non_json_answer():
    client = Client("http://127.0.0.1:9")
    client._request = lambda *a: "<html>"
    with pytest.raises(ApiError, match="did not answer with JSON"):
        client.status()


@pytest.mark.parametrize(
    "label, expected",
    [("Diggs South Sand", "Diggs_South_Sand"), ("../../etc/passwd", "etc_passwd"), ("", "x"), ("...", "x")],
)
def test_stem(label, expected):
    assert _stem(label, "x") == expected


def test_run_with_detail_waits_for_it_and_saves_it(worker, tmp_path):
    out = tmp_path / "Columbus.tex"
    worker.detail_polls = 2
    result = invoke(
        worker, "run", "--lat", "32.59", "--lon", "-84.92", "--name", "Columbus",
        "--detail", "-f", str(out),
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    detail = tmp_path / "Columbus-detail.geojson"
    assert json.loads(detail.read_text())["features"] == ["detail"]
    assert f"Columbus: 6,211 points saved to {detail}" in result.output
    polls = [p for m, p, _, _ in worker.requests if p == "/api/analyses/a1/detail"]
    assert len(polls) == 4  # the request, two 'running' answers, then 'done'


def test_detail_command_names_the_file_after_the_site(worker, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert invoke(worker, "run", "--lat", "33", "--lon", "-84", "--name", "Diggs South").exit_code == 0
    result = invoke(worker, "detail", "a1")
    assert result.exit_code == 0, result.output
    assert (tmp_path / "output" / "Diggs_South-detail.geojson").exists()


def test_detail_failure_is_reported(worker, tmp_path):
    assert invoke(worker, "run", "--lat", "33", "--lon", "-84", "--name", "X",
                  "-f", str(tmp_path / "x.tex")).exit_code == 0  # fmt: skip
    worker.fail_details.add("X")
    result = invoke(worker, "detail", "a1", "-o", str(tmp_path / "d.geojson"))
    assert result.exit_code == 1
    assert "detailed result failed: boom" in result.output
    assert not (tmp_path / "d.geojson").exists()


def test_detail_timeout_says_how_to_fetch_it_later(worker, tmp_path):
    assert invoke(worker, "run", "--lat", "33", "--lon", "-84",
                  "-f", str(tmp_path / "x.tex")).exit_code == 0  # fmt: skip
    worker.detail_polls = 10**6
    result = invoke(worker, "detail", "a1", "--timeout", "0", "-o", str(tmp_path / "x.geojson"))
    assert result.exit_code == 1
    assert "rb-road-network detail a1" in result.output


def test_detail_of_unknown_analysis(worker):
    result = invoke(worker, "detail", "nope")
    assert result.exit_code == 1 and "not found" in result.output


def test_batch_with_detail_saves_one_per_finished_site(worker, tmp_path):
    sites = tmp_path / "sites.csv"
    sites.write_text("site,lat,lon\nA,32,-81\nB,33,-84\n")
    worker.fail_sites.add("B")
    out = tmp_path / "out"
    result = invoke(worker, "batch", "--csv", str(sites), "-o", str(out), "--detail")
    assert result.exit_code == 1  # B failed
    assert (out / "A-detail.geojson").exists()
    assert not (out / "B-detail.geojson").exists()
    assert ("POST", "/api/batches/b1/detail") in [(m, p) for m, p, _, _ in worker.requests]


# -- workspaces --------------------------------------------------------------


def _auth(request):
    return {k.lower(): v for k, v in request[2].items()}.get("authorization")


def test_first_use_starts_a_workspace_and_saves_its_key(worker, tmp_path, config_dir):
    result = invoke(worker, "run", "--lat", "33", "--lon", "-84", "-f", str(tmp_path / "a.tex"))
    assert result.exit_code == 0, result.output
    assert f"Started workspace w1 on {worker.url}" in result.output
    [key] = worker.keys
    saved = config_dir / "workspaces.json"
    assert json.loads(saved.read_text()) == {worker.url: key}
    assert saved.stat().st_mode & 0o777 == 0o600
    # Making the workspace is the only request without the key.
    assert [_auth(r) for r in worker.requests][0] is None
    assert {_auth(r) for r in worker.requests[1:]} == {f"Bearer {key}"}

    # The next command uses the saved key and makes nothing new.
    again = invoke(worker, "detail", "a1", "-o", str(tmp_path / "d.geojson"))
    assert again.exit_code == 0, again.output
    assert "Started workspace" not in again.output
    assert list(worker.keys) == [key]


def test_status_needs_and_makes_no_workspace(worker, config_dir):
    assert invoke(worker, "status").exit_code == 0
    assert worker.keys == {}
    assert not (config_dir / "workspaces.json").exists()
    assert _auth(worker.requests[0]) is None


def test_a_given_key_is_used_and_not_saved(worker, tmp_path, config_dir, monkeypatch):
    browser_key = "rbw_from_the_map_page"
    worker.keys[browser_key] = "w-browser"
    result = invoke(
        worker, "--workspace-key", browser_key, "run", "--lat", "33", "--lon", "-84",
        "-f", str(tmp_path / "a.tex"),
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert worker.analyses["a1"]["workspace"] == "w-browser"
    assert not (config_dir / "workspaces.json").exists()

    monkeypatch.setenv("RB_WORKSPACE_KEY", browser_key)
    shown = invoke(worker, "workspace")
    assert shown.exit_code == 0, shown.output
    assert "Workspace: w-browser" in shown.output
    assert "Key: given with --workspace-key or RB_WORKSPACE_KEY" in shown.output
    assert browser_key not in shown.output


def test_one_workspace_does_not_see_anothers_analysis(worker, tmp_path):
    assert invoke(worker, "run", "--lat", "33", "--lon", "-84", "-f", str(tmp_path / "a.tex")).exit_code == 0
    worker.keys["rbw_someone_else"] = "w-else"
    other = invoke(worker, "--workspace-key", "rbw_someone_else", "detail", "a1")
    assert other.exit_code == 1 and "not found" in other.output


def test_workspace_command_shows_and_replaces_the_workspace(worker, config_dir):
    first = invoke(worker, "workspace")
    assert first.exit_code == 0, first.output
    assert "Workspace: w1" in first.output
    assert f"Key: saved in {config_dir / 'workspaces.json'} (new)" in first.output
    assert "Started workspace" not in first.output  # the command already says so
    [key] = worker.keys
    assert key not in first.output

    shown = invoke(worker, "workspace", "--show-key")
    assert shown.output.splitlines()[-1] == key
    assert "(new)" not in shown.output

    replaced = invoke(worker, "workspace", "--new")
    assert "Workspace: w2" in replaced.output
    assert json.loads((config_dir / "workspaces.json").read_text()) == {worker.url: list(worker.keys)[1]}

    refused = invoke(worker, "--workspace-key", key, "workspace", "--new")
    assert refused.exit_code == 2 and "--new replaces the saved key" in refused.output


def test_keys_are_kept_per_worker_address(config_dir):
    store = KeyStore()
    store.put("https://one.example", "rbw_one")
    store.put("https://two.example", "rbw_two")
    assert KeyStore().get("https://one.example") == "rbw_one"
    assert KeyStore().get("https://two.example") == "rbw_two"
    assert KeyStore().get("https://three.example") is None


@pytest.mark.parametrize("damaged", ["not json", "[]", '"a string"', ""])
def test_a_store_that_cannot_be_understood_is_never_overwritten(config_dir, damaged):
    """Reading it as empty would let the next save replace it, and lose the
    keys of every other Worker address with it."""
    path = config_dir / "workspaces.json"
    path.write_text(damaged)
    store = KeyStore()
    for use in (
        lambda: store.get("https://one.example"),
        lambda: store.put("https://one.example", "rbw_one"),
        lambda: store.claim("https://one.example", "rbw_one"),
    ):
        with pytest.raises(ApiError, match="does not hold saved workspace keys"):
            use()
    assert path.read_text() == damaged


def test_a_store_that_cannot_be_read_is_never_overwritten(config_dir, monkeypatch):
    path = config_dir / "workspaces.json"
    KeyStore().put("https://one.example", "rbw_one")
    before = path.read_text()
    real = type(path).read_bytes

    def unreadable(self, *args, **kwargs):
        if self == path:
            raise PermissionError(13, "Permission denied")
        return real(self, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(type(path), "read_bytes", unreadable)
        store = KeyStore()
        for use in (
            lambda: store.get("https://two.example"),
            lambda: store.put("https://two.example", "rbw_two"),
            lambda: store.claim("https://two.example", "rbw_two"),
        ):
            with pytest.raises(ApiError, match="could not read the saved workspace keys"):
                use()
    assert path.read_text() == before
    assert KeyStore().get("https://one.example") == "rbw_one"


def test_an_unreadable_store_stops_the_command_before_it_makes_a_workspace(worker, tmp_path, config_dir):
    (config_dir / "workspaces.json").write_text("not json")
    result = invoke(worker, "run", "--lat", "33", "--lon", "-84", "-f", str(tmp_path / "a.tex"))
    assert result.exit_code == 1
    assert "does not hold saved workspace keys" in result.output
    assert worker.keys == {} and worker.analyses == {}
    assert (config_dir / "workspaces.json").read_text() == "not json"
    # A key given outright does not need the store.
    worker.keys["rbw_given"] = "w-given"
    given = invoke(
        worker, "--workspace-key", "rbw_given", "run", "--lat", "33", "--lon", "-84",
        "-f", str(tmp_path / "b.tex"),
    )  # fmt: skip
    assert given.exit_code == 0, given.output


def test_a_store_that_is_not_text_is_never_overwritten(config_dir):
    path = config_dir / "workspaces.json"
    path.write_bytes(b"\xff\xfe\x00 not text")
    store = KeyStore()
    for use in (
        lambda: store.get("https://one.example"),
        lambda: store.put("https://one.example", "rbw_one"),
        lambda: store.claim("https://one.example", "rbw_one"),
    ):
        with pytest.raises(ApiError, match="does not hold saved workspace keys"):
            use()
    assert path.read_bytes() == b"\xff\xfe\x00 not text"


def test_a_store_that_cannot_be_written_stops_the_command_before_it_makes_a_workspace(
    worker, tmp_path, monkeypatch
):
    """Otherwise every command would leave a new workspace on the Worker
    whose key was never kept."""
    in_the_way = tmp_path / "a-file"
    in_the_way.write_text("")
    monkeypatch.setenv("RB_CONFIG_DIR", str(in_the_way / "config"))  # cannot be made
    result = invoke(worker, "run", "--lat", "33", "--lon", "-84", "-f", str(tmp_path / "a.tex"))
    assert result.exit_code == 1
    assert "could not save a workspace key" in result.output
    assert "RB_CONFIG_DIR" in result.output and "Traceback" not in result.output
    assert worker.keys == {} and worker.analyses == {}
    new = invoke(worker, "workspace", "--new")
    assert new.exit_code == 1 and "could not save a workspace key" in new.output
    assert worker.keys == {}
    # A key given outright does not need the store.
    worker.keys["rbw_given"] = "w-given"
    given = invoke(
        worker, "--workspace-key", "rbw_given", "run", "--lat", "33", "--lon", "-84",
        "-f", str(tmp_path / "b.tex"),
    )  # fmt: skip
    assert given.exit_code == 0, given.output


def test_a_worker_from_before_workspaces_needs_no_store(worker, tmp_path, monkeypatch):
    """It has no key to save, so a store that cannot be written is no
    reason to stop."""
    in_the_way = tmp_path / "a-file"
    in_the_way.write_text("")
    monkeypatch.setenv("RB_CONFIG_DIR", str(in_the_way / "config"))  # cannot be made
    worker.has_workspaces = False
    result = invoke(worker, "run", "--lat", "33", "--lon", "-84", "-f", str(tmp_path / "a.tex"))
    assert result.exit_code == 0, result.output
    assert all(_auth(r) is None for r in worker.requests)
    shown = invoke(worker, "workspace")
    assert shown.exit_code == 0 and "has no workspaces" in shown.output


def test_a_directory_that_takes_no_new_file_stops_the_command_too(worker, tmp_path, config_dir, monkeypatch):
    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("rb_road_network.client.tempfile.mkstemp", full)
    result = invoke(worker, "run", "--lat", "33", "--lon", "-84", "-f", str(tmp_path / "a.tex"))
    assert result.exit_code == 1
    assert "could not save a workspace key" in result.output
    assert "No space left on device" in result.output
    assert worker.keys == {} and worker.analyses == {}


def test_commands_running_at_once_do_not_lose_each_others_keys(config_dir):
    """Each save reads the file, adds a key and writes it back; without a
    lock, two at once would each write a file missing the other's key."""
    names = [f"https://worker{n}.example" for n in range(24)]
    start = threading.Barrier(len(names))

    def save(name):
        start.wait()
        KeyStore().put(name, "rbw_" + name)

    threads = [threading.Thread(target=save, args=(name,)) for name in names]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    saved = json.loads((config_dir / "workspaces.json").read_text())
    assert saved == {name: "rbw_" + name for name in names}
    # Nothing but the store and its lock is left behind.
    assert sorted(p.name for p in config_dir.iterdir()) == ["workspaces.json", "workspaces.json.lock"]
    assert (config_dir / "workspaces.json").stat().st_mode & 0o777 == 0o600


def test_a_failed_save_leaves_the_saved_keys_as_they_were(config_dir, monkeypatch):
    store = KeyStore()
    store.put("https://one.example", "rbw_one")

    def fail(*args):
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr("rb_road_network.client.os.replace", fail)
        with pytest.raises(ApiError, match="could not save a workspace key .*disk full"):
            store.put("https://two.example", "rbw_two")
    assert json.loads((config_dir / "workspaces.json").read_text()) == {"https://one.example": "rbw_one"}
    assert sorted(p.name for p in config_dir.iterdir()) == ["workspaces.json", "workspaces.json.lock"]
    # The lock was let go, so the next save goes through.
    store.put("https://two.example", "rbw_two")
    assert KeyStore().get("https://two.example") == "rbw_two"


def test_two_first_runs_at_once_share_one_workspace(worker, config_dir):
    """Both find no saved key and have the Worker make a workspace; the one
    that saves second takes up the first one's key instead of its own."""
    first, second = Client(worker.url), Client(worker.url)
    assert first.key_store.get(worker.url) is None and second.key_store.get(worker.url) is None
    first.new_workspace_key(replace=False)
    second.new_workspace_key(replace=False)
    assert len(worker.keys) == 2
    assert first.workspace_key() == second.workspace_key() == list(worker.keys)[0]
    assert first.new_workspace is not None and second.new_workspace is None
    assert first.workspace()["id"] == second.workspace()["id"] == "w1"
    assert json.loads((config_dir / "workspaces.json").read_text()) == {worker.url: list(worker.keys)[0]}


def test_a_key_the_worker_no_longer_knows_is_explained(worker, tmp_path, config_dir):
    (config_dir / "workspaces.json").write_text(json.dumps({worker.url: "rbw_gone"}))
    result = invoke(worker, "run", "--lat", "33", "--lon", "-84", "-f", str(tmp_path / "a.tex"))
    assert result.exit_code == 1
    assert "does not know this workspace key" in result.output
    assert "rb-road-network workspace --new" in result.output
    assert worker.analyses == {}

    given = invoke(worker, "--workspace-key", "rbw_typo", "workspace")
    assert given.exit_code == 1
    assert "check the key given with --workspace-key or RB_WORKSPACE_KEY" in given.output


def test_a_worker_from_before_workspaces_still_works(worker, tmp_path, config_dir):
    worker.has_workspaces = False
    result = invoke(worker, "run", "--lat", "33", "--lon", "-84", "-f", str(tmp_path / "a.tex"))
    assert result.exit_code == 0, result.output
    assert all(_auth(r) is None for r in worker.requests)
    assert not (config_dir / "workspaces.json").exists()
    shown = invoke(worker, "workspace")
    assert shown.exit_code == 0 and "has no workspaces" in shown.output


def _run(worker, tmp_path, name):
    """Run and save an analysis; returns its id."""
    before = set(worker.analyses)
    result = invoke(
        worker, "run", "--lat", "33.7", "--lon", "-84.4", "--name", name,
        "-f", str(tmp_path / f"{name}.tex"),
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    (aid,) = set(worker.analyses) - before
    return aid


def _someone_elses(worker):
    """Save an analysis in another workspace; returns its id."""
    worker.keys["rbw_someone_else"] = "w-else"
    other = Client(worker.url, workspace_key="rbw_someone_else")
    return other.create_analysis({"lat": 1, "lon": 2, "label": "Theirs"})["id"]


def _deleted(worker):
    return [r[1] for r in worker.requests if r[0] == "DELETE"]


def test_list_shows_the_saved_analyses_newest_first(worker, tmp_path):
    first = _run(worker, tmp_path, "Atlanta")
    second = _run(worker, tmp_path, "Macon")
    worker.analyses[first]["sample_id"] = "s1"
    result = invoke(worker, "list")
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines == [
        f"{second}  2026-12-10  Macon  75 km  2 counties, 3,600 people",
        f"{first}  2026-12-10  Atlanta (sample)  75 km  2 counties, 3,600 people",
    ]


def test_list_leaves_out_the_sites_of_batches_and_other_workspaces(worker, tmp_path):
    mine = _run(worker, tmp_path, "Atlanta")
    csv_file = tmp_path / "sites.csv"
    csv_file.write_text("site,lat,lon\nRome,34.25,-85.16\n", encoding="utf-8")
    assert invoke(worker, "batch", "--csv", str(csv_file), "-o", str(tmp_path)).exit_code == 0
    _someone_elses(worker)
    result = invoke(worker, "list")
    assert [line.split()[0] for line in result.output.splitlines()] == [mine]


def test_list_with_nothing_saved(worker):
    result = invoke(worker, "list")
    assert result.exit_code == 0
    assert "Nothing saved yet." in result.output


def test_delete_asks_first_and_deletes_on_yes(worker, tmp_path):
    aid = _run(worker, tmp_path, "Atlanta")
    kept = _run(worker, tmp_path, "Macon")
    result = CliRunner().invoke(cli, ["--url", worker.url, "delete", aid], input="y\n")
    assert result.exit_code == 0, result.output
    assert f"{aid}  2026-12-10  Atlanta" in result.output
    assert "Delete this saved analysis? This cannot be undone" in result.output
    assert "Deleted 1 saved analysis." in result.output
    assert _deleted(worker) == [f"/api/analyses/{aid}"]
    assert set(worker.analyses) == {kept}


@pytest.mark.parametrize("answer", ["n\n", "\n", ""])
def test_delete_does_nothing_without_a_yes(worker, tmp_path, answer):
    aid = _run(worker, tmp_path, "Atlanta")
    result = CliRunner().invoke(cli, ["--url", worker.url, "delete", aid], input=answer)
    assert result.exit_code == 1
    assert "Deleted" not in result.output
    assert _deleted(worker) == []
    assert aid in worker.analyses


def test_delete_with_yes_does_not_ask_and_takes_several(worker, tmp_path):
    ids = [_run(worker, tmp_path, name) for name in ("Atlanta", "Macon", "Rome")]
    result = invoke(worker, "delete", "--yes", ids[0], ids[2])
    assert result.exit_code == 0, result.output
    assert "cannot be undone" not in result.output
    assert "Deleted 2 saved analyses." in result.output
    assert set(worker.analyses) == {ids[1]}


def test_delete_names_an_id_once_when_it_is_given_twice(worker, tmp_path):
    aid = _run(worker, tmp_path, "Atlanta")
    result = invoke(worker, "delete", "-y", aid, aid)
    assert result.exit_code == 0, result.output
    assert _deleted(worker) == [f"/api/analyses/{aid}"]
    assert "Deleted 1 saved analysis." in result.output


def test_delete_stops_before_deleting_anything_when_an_id_is_unknown(worker, tmp_path):
    aid = _run(worker, tmp_path, "Atlanta")
    result = invoke(worker, "delete", "-y", aid, "nope")
    assert result.exit_code == 1
    assert "nope is not a saved analysis of this workspace; nothing was deleted" in result.output
    assert _deleted(worker) == []
    assert aid in worker.analyses


def test_delete_cannot_reach_another_workspaces_analysis(worker, tmp_path):
    _run(worker, tmp_path, "Mine")
    theirs = _someone_elses(worker)
    result = invoke(worker, "delete", "-y", theirs)
    assert result.exit_code == 1
    assert "not a saved analysis of this workspace" in result.output
    assert _deleted(worker) == []
    assert theirs in worker.analyses


def test_delete_with_a_key_that_only_reads_says_so_before_asking(worker, tmp_path):
    aid = _run(worker, tmp_path, "Atlanta")
    worker.read_only = set(worker.keys.values())
    result = CliRunner().invoke(cli, ["--url", worker.url, "delete", aid], input="y\n")
    assert result.exit_code == 1
    assert "to look at only" in result.output
    assert "cannot be undone" not in result.output
    assert _deleted(worker) == []
    assert aid in worker.analyses


def test_delete_reports_how_far_it_got_when_the_worker_fails(worker, tmp_path):
    ids = [_run(worker, tmp_path, name) for name in ("Atlanta", "Macon")]
    worker.fail_deletes = {ids[1]}
    result = invoke(worker, "delete", "-y", *ids)
    assert result.exit_code == 1
    assert "internal error (deleted 1 of 2)" in result.output
    assert set(worker.analyses) == {ids[1]}


def test_delete_needs_an_id(worker):
    result = invoke(worker, "delete")
    assert result.exit_code == 2
    assert _deleted(worker) == []


def test_delete_by_a_samples_id_deletes_this_workspaces_copy(worker, tmp_path):
    copy = _run(worker, tmp_path, "Atlanta")
    worker.analyses[copy]["sample_id"] = "s1"
    result = invoke(worker, "delete", "-y", "s1", copy)
    assert result.exit_code == 0, result.output
    assert _deleted(worker) == [f"/api/analyses/{copy}"]
    assert "Deleted 1 saved analysis." in result.output


def test_delete_leaves_the_sites_of_a_batch_alone(worker, tmp_path):
    mine = _run(worker, tmp_path, "Atlanta")
    csv_file = tmp_path / "sites.csv"
    csv_file.write_text("site,lat,lon\nRome,34.25,-85.16\n", encoding="utf-8")
    assert invoke(worker, "batch", "--csv", str(csv_file), "-o", str(tmp_path)).exit_code == 0
    (site,) = worker.batches["b1"]["ids"]
    result = invoke(worker, "delete", "-y", mine, site)
    assert result.exit_code == 1
    assert f"{site} is a site of batch b1" in result.output
    assert "nothing was deleted" in result.output
    assert _deleted(worker) == []
    assert {mine, site} <= set(worker.analyses)


@pytest.mark.parametrize("empty", ["", "  "])
def test_delete_refuses_an_empty_id(worker, tmp_path, empty):
    aid = _run(worker, tmp_path, "Atlanta")
    result = invoke(worker, "delete", "-y", aid, empty)
    assert result.exit_code == 2
    assert "an analysis id is empty; nothing was deleted" in result.output
    assert _deleted(worker) == []
    assert aid in worker.analyses


def test_delete_counts_one_that_went_meanwhile_as_deleted(worker, tmp_path):
    ids = [_run(worker, tmp_path, name) for name in ("Atlanta", "Macon")]
    worker.gone_before_delete = {ids[0]}
    result = invoke(worker, "delete", "-y", *ids)
    assert result.exit_code == 0, result.output
    assert "Deleted 2 saved analyses." in result.output
    assert worker.analyses == {}


def test_list_says_when_the_worker_lists_no_more(worker, tmp_path, monkeypatch):
    monkeypatch.setattr(cli_module, "LIST_LIMIT", 2)
    _run(worker, tmp_path, "Atlanta")
    assert "newest" not in invoke(worker, "list").output
    _run(worker, tmp_path, "Macon")
    assert "These are the 2 newest" in invoke(worker, "list").output
