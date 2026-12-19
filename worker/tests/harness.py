"""Run entry.py without the Workers runtime.

entry.py needs the Workers runtime, so this replaces the `workers` module
with a stub and runs the Worker against fakes: D1 on sqlite3 with the real
migrations (so the SQL is checked for real), and in-memory R2 and Queue.

A `Client` is one caller with its own cookie jar, like a browser; the
`Harness` is the first of them and can make more that share its Worker.
"""

import asyncio
import json
import sqlite3
import struct
import sys
import types
import zlib
from pathlib import Path
from types import SimpleNamespace

from rbnet import grid as g

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
T = g.TILE
TX, TY = 60, 40  # a tile near Columbus, Georgia
ORIGIN = "https://roads.test"


# -- stubs and fakes ---------------------------------------------------------


class _Response:
    def __init__(self, body=None, status=200, headers=None):
        self.body, self.status, self.headers = body, status, headers or {}

    def json(self):
        return json.loads(self.body)


class _Entrypoint:
    def __init__(self, ctx, env):
        self.ctx, self.env = ctx, env


def load_entry():
    """Import entry.py against the stub; returns (module, restore)."""
    stub = types.ModuleType("workers")
    stub.Response = _Response
    stub.WorkerEntrypoint = _Entrypoint
    saved = sys.modules.get("workers")
    sys.modules["workers"] = stub
    sys.modules.pop("entry", None)

    def restore():
        sys.modules.pop("entry", None)
        if saved is None:
            sys.modules.pop("workers", None)
        else:
            sys.modules["workers"] = saved

    try:
        import entry as module
    except BaseException:
        restore()
        raise
    return module, restore


class _Stmt:
    def __init__(self, db, sql, args=()):
        self.db, self.sql, self.args = db, sql, args

    def bind(self, *args):
        return _Stmt(self.db, self.sql, args)

    def _execute(self):
        cur = self.db.execute(self.sql, self.args)
        names = [d[0] for d in cur.description or ()]
        return [SimpleNamespace(**dict(zip(names, row))) for row in cur.fetchall()]

    async def all(self):
        return SimpleNamespace(results=self._execute())

    async def first(self):
        rows = self._execute()
        return rows[0] if rows else None

    async def run(self):
        self._execute()
        self.db.commit()


class FakeD1:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        for path in sorted(MIGRATIONS.glob("*.sql")):
            self.db.executescript(path.read_text())

    def prepare(self, sql):
        return _Stmt(self.db, sql)


class FakeQueue:
    def __init__(self):
        self.sent = []

    async def sendBatch(self, messages):
        self.sent.extend(json.loads(m["body"]) for m in messages)


class FakeR2:
    def __init__(self):
        self.objects = {}

    async def put(self, key, value, options=None):
        self.objects[key] = value

    async def get(self, key):
        if key not in self.objects:
            return None
        return SimpleNamespace(body=self.objects[key])

    async def delete(self, keys):
        for key in keys:
            self.objects.pop(key, None)


class FakeMessage:
    def __init__(self, body, attempts=1):
        self.body, self.attempts = body, attempts
        self.outcome = None

    def ack(self):
        self.outcome = "ack"

    def retry(self):
        self.outcome = "retry"


class FakePlatform:
    """Stands in for rb-platform's ServiceAccess entrypoint (see
    rbnet/tenant.py). A session token is the name of a user below."""

    def __init__(self):
        self.users = {
            "alice": {"id": "u-alice", "email": "alice@example.com"},
            "bob": {"id": "u-bob", "email": "bob@example.com"},
        }
        self.access = {}  # user id -> access, if not "active"
        self.down = False
        self.calls = []
        self.files = []  # stored files, as add_file makes them
        self.full = False  # saving answers "storage full"

    def _access(self, uid):
        return self.access.get(uid, "active")

    async def forSession(self, token, service):
        self.calls.append(("forSession", token, service))
        if self.down:
            raise RuntimeError("platform unreachable")
        user = self.users.get(token)
        if user is None:
            return json.dumps({"user": None, "access": None})
        return json.dumps({"user": user, "access": self._access(user["id"])})

    async def forUser(self, uid, service):
        self.calls.append(("forUser", uid, service))
        if self.down:
            raise RuntimeError("platform unreachable")
        return json.dumps({"access": self._access(uid)})

    # -- the customer's stored datasets (rb-platform's service-datasets.ts) --

    def add_file(self, uid, name, filename, text):
        """A file in a user's platform storage; returns its source entry."""
        n = len(self.files) + 1
        entry = {
            "datasetId": f"d{n}",
            "fileId": f"f{n}",
            "name": name,
            "filename": filename,
            "sizeBytes": len(text.encode()),
            "status": "ready",
            "createdAt": n,
            "owner": uid,
            "text": text,
        }
        self.files.append(entry)
        return {k: v for k, v in entry.items() if k not in ("owner", "text")}

    def _customer(self, subject):
        if self.down:
            raise RuntimeError("platform unreachable")
        who = json.loads(subject)
        if "session" in who:
            user = self.users.get(who["session"])
            if user is None:
                return None, {"error": "Sign in first.", "status": 401}
            uid = user["id"]
        else:
            uid = who["user"]
        if self._access(uid) != "active":
            return None, {"error": "No access.", "status": 403}
        return uid, None

    @staticmethod
    def _public(entry):
        return {k: v for k, v in entry.items() if k not in ("owner", "text")}

    async def datasets(self, subject, service):
        self.calls.append(("datasets", subject, service))
        uid, fail = self._customer(subject)
        if fail:
            return json.dumps(fail)
        mine = [self._public(f) for f in reversed(self.files) if f["owner"] == uid]
        return json.dumps({"sources": mine, "truncated": False})

    async def readDataset(self, subject, service, dataset_id, file_id=None):
        self.calls.append(("readDataset", subject, service, dataset_id, file_id))
        uid, fail = self._customer(subject)
        if fail:
            return json.dumps(fail)
        for f in self.files:
            if f["owner"] == uid and f["datasetId"] == dataset_id and file_id in (None, f["fileId"]):
                return json.dumps({"source": self._public(f), "text": f["text"]})
        return json.dumps({"error": "We couldn't find that dataset.", "status": 404})

    async def saveDataset(self, subject, service, name, filename, text):
        self.calls.append(("saveDataset", subject, service, name, filename))
        uid, fail = self._customer(subject)
        if fail:
            return json.dumps(fail)
        if self.full:
            return json.dumps({"error": "Your storage is full.", "status": 413})
        saved = self.add_file(uid, name, filename, text)
        return json.dumps({"dataset": {"id": saved["datasetId"]}, "source": saved})


def make_env():
    db = FakeD1()
    # A road along row 50 of one tile, all of it in one county.
    roads = bytearray(T * T)
    for c in range(T):
        roads[50 * T + c] = 1
    counties = struct.pack(f"<{T * T}H", *([13215] * (T * T)))
    db.db.executemany(
        "INSERT INTO raster_tiles VALUES (?, ?, ?, ?, ?)",
        [
            ("osm-test", "roads", TY, TX, zlib.compress(bytes(roads))),
            ("tl-test", "counties", TY, TX, zlib.compress(counties)),
        ],
    )
    db.db.execute(
        "INSERT INTO counties VALUES (13215, 1, 'Muscogee', 'Muscogee County', "
        "'13', 'GA', 32.5, -84.9)"
    )
    db.db.executemany(
        "INSERT INTO county_population VALUES (13215, ?, ?, 'test')",
        [(y, 190000 + y) for y in range(2010, 2031, 5)],
    )
    db.db.commit()
    return SimpleNamespace(
        DB=db,
        ROADS_DATASET="osm-test",
        COUNTIES_DATASET="tl-test",
        DETAIL_QUEUE=FakeQueue(),
        DETAILS=FakeR2(),
        PLATFORM=FakePlatform(),
        # The guest-workspace tests run with guests allowed; the tests of
        # "sign in to save" (the default) turn it off.
        GUEST_WORKSPACES="true",
    )


def start():
    """A start point on the road, 60 cells into the tile."""
    lon, lat = g.xy_to_lonlat(*g.cell_center_xy(TX * T + 60, TY * T + 50))
    return {"lat": lat, "lon": lon, "radius_m": 2500, "label": "Columbus ext"}


class Client:
    """One caller of the Worker. It keeps the cookie it is given, as a
    browser does, and sends it back.

    Like the map page, it asks for its workspace before its first request
    that needs one (`page=False` leaves that out, as a bare client would).
    """

    def __init__(self, worker, env, page=True):
        self.worker, self.env, self.page = worker, env, page
        self.cookie = None  # "name=value", as sent in the Cookie header
        self.set_cookie = None  # the last Set-Cookie header received, whole
        # rockybranches-auth's cookie, which this Worker never sets: the
        # name of a FakePlatform user, or a whole "rb_session=..." string.
        self.session = None

    def call(self, method, path, body=None, headers=None):
        async def text():
            return json.dumps(body)

        sent = {k.lower(): v for k, v in (headers or {}).items()}
        stored = path.startswith(
            ("/api/analyses", "/api/batches", "/api/workspace/key", "/api/platform")
        )
        if self.page and stored and self.cookie is None and "authorization" not in sent:
            self.call("GET", "/api/workspace")
        if "cookie" not in sent:
            jar = [self.cookie] if self.cookie else []
            if self.session:
                jar.append(self.session if "=" in self.session else f"rb_session={self.session}")
            if jar:
                sent["cookie"] = "; ".join(jar)
        request = SimpleNamespace(
            url=ORIGIN + path, method=method, text=text, headers=sent
        )
        response = asyncio.run(self.worker.fetch(request))
        given = response.headers.get("set-cookie")
        if given:
            self.set_cookie = given
            self.cookie = None if "Max-Age=0" in given else given.split(";")[0]
        return response


class Harness(Client):
    def __init__(self, entry):
        env = make_env()
        super().__init__(entry.Default(None, env), env)

    def browser(self, page=True):
        """Another caller of the same Worker, with no cookie yet."""
        return Client(self.worker, self.env, page)

    def deliver(self, attempts=1):
        """Run the queue consumer on everything sent so far."""
        messages = [
            FakeMessage(json.dumps(job), attempts) for job in self.env.DETAIL_QUEUE.sent
        ]
        self.env.DETAIL_QUEUE.sent.clear()
        asyncio.run(self.worker.queue(SimpleNamespace(messages=messages)))
        return messages

    def sql(self, statement, *args):
        cur = self.env.DB.db.execute(statement, args)
        rows = cur.fetchall()
        self.env.DB.db.commit()
        return rows
