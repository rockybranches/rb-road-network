"""HTTP client for the rb-road-network Worker API.

Standard library only. Every failure is raised as ApiError with a message
meant to be shown to the person running the command.

Stored analyses and batches belong to a workspace, which the Worker
identifies by a key sent with each request. The key comes from, in order:
the `workspace_key` argument, RB_WORKSPACE_KEY, or the key this client
saved for the same Worker address. If there is none, the client asks the
Worker for a new workspace and saves its key (see `KeyStore`).
"""

import contextlib
import json
import os
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

try:  # POSIX
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

DEFAULT_URL = "http://localhost:8787"
# One analysis is a single request; the Worker allows up to 60 s of CPU.
TIMEOUT_S = 120

URL_ENV = "RB_API_URL"
ACCESS_ID_ENV = "RB_ACCESS_CLIENT_ID"
ACCESS_SECRET_ENV = "RB_ACCESS_CLIENT_SECRET"
KEY_ENV = "RB_WORKSPACE_KEY"
CONFIG_DIR_ENV = "RB_CONFIG_DIR"


class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class KeyStore:
    """Workspace keys this client was given, one per Worker address.

    A JSON file, readable only by its owner, in RB_CONFIG_DIR or the user's
    configuration directory. A key is the whole of the access to a
    workspace, so it is kept like a password, and a lost key is a lost
    workspace: every change to the file is made under a lock that other
    commands wait for, and replaces the file in one step, so two commands
    running at once cannot drop each other's key and a command that is
    killed cannot leave half a file.
    """

    def __init__(self, path=None):
        if path is None:
            base = os.environ.get(CONFIG_DIR_ENV)
            if base:
                root = Path(base)
            else:
                root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
                root = root / "rb-road-network"
            path = root / "workspaces.json"
        self.path = Path(path)

    def _read(self):
        """The saved keys. Only a store that is not there yet reads as empty.

        One that is there but cannot be read, or does not hold what this
        client wrote, stops the command: carrying on would replace it, and
        with it the keys of every other Worker address.
        """
        try:
            raw = self.path.read_bytes()
        except (FileNotFoundError, NotADirectoryError):  # nothing there
            return {}
        except OSError as exc:
            raise ApiError(
                f"could not read the saved workspace keys in {self.path}: "
                f"{exc.strerror or exc}. Nothing was changed."
            ) from None
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:  # not text, or not JSON
            data = None
        if not isinstance(data, dict):
            raise ApiError(
                f"{self.path} does not hold saved workspace keys any more, so it was "
                "left as it is. Mend it or move it aside, or give a key with "
                f"--workspace-key or {KEY_ENV}."
            )
        return data

    def get(self, base_url):
        key = self._read().get(base_url)
        return key if isinstance(key, str) and key else None

    def _cannot_save(self, exc):
        """What to tell the user when the store cannot be written."""
        return ApiError(
            f"could not save a workspace key in {self.path}: {exc.strerror or exc}. "
            f"The saved keys were left as they were. Point {CONFIG_DIR_ENV} at a "
            "directory this command can write to, or give a key with "
            f"--workspace-key or {KEY_ENV}."
        )

    @contextlib.contextmanager
    def _locked(self):
        """Hold the store for one read-change-write, across processes.

        The lock is on a file of its own beside the store, because the
        store itself is replaced on every write. The system drops it if the
        command dies, so it cannot be left behind.
        """
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(
                self.path.with_name(self.path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600
            )
        except OSError as exc:
            raise self._cannot_save(exc) from None
        try:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                else:
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            except OSError as exc:
                raise self._cannot_save(exc) from None
            yield
        finally:
            os.close(fd)  # closing releases the lock

    def _write(self, data):
        # A new file, private from the start, moved over the old one whole.
        try:
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name + ".")
        except OSError as exc:
            raise self._cannot_save(exc) from None
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException as exc:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            if isinstance(exc, OSError):
                raise self._cannot_save(exc) from None
            raise

    def check(self):
        """Stop now if a key could not be saved here.

        Asked before the Worker is told to make a workspace, so that a
        store that cannot be written does not leave a new workspace behind
        on every command.
        """
        with self._locked():
            self._read()
            try:
                fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name + ".")
            except OSError as exc:
                raise self._cannot_save(exc) from None
            os.close(fd)
            with contextlib.suppress(OSError):
                os.unlink(tmp)

    def put(self, base_url, key):
        """Save `key` for a Worker address, in place of any saved one."""
        with self._locked():
            data = self._read()
            data[base_url] = key
            self._write(data)

    def claim(self, base_url, key):
        """Save `key` for a Worker address unless one is saved already.

        Returns the key that is saved afterwards. When two commands start
        on a new Worker at once, both end up using the workspace of
        whichever saved its key first.
        """
        with self._locked():
            data = self._read()
            saved = data.get(base_url)
            if isinstance(saved, str) and saved:
                return saved
            data[base_url] = key
            self._write(data)
            return key


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Report redirects instead of following them.

    The API never redirects. A redirect means something in front of it, most
    likely the Cloudflare Access login page, answered instead.
    """

    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    def __init__(
        self,
        base_url=None,
        access_id=None,
        access_secret=None,
        workspace_key=None,
        key_store=None,
    ):
        self.base_url = (base_url or os.environ.get(URL_ENV) or DEFAULT_URL).rstrip("/")
        self.key_store = key_store or KeyStore()
        # A key given outright is used as it is and never saved.
        self._key = workspace_key or os.environ.get(KEY_ENV) or None
        self.key_source = "given" if self._key else None
        # Set when this client had the Worker make a workspace.
        self.new_workspace = None
        access_id = access_id or os.environ.get(ACCESS_ID_ENV)
        access_secret = access_secret or os.environ.get(ACCESS_SECRET_ENV)
        # Some Cloudflare settings reject Python's default user agent.
        self._headers = {"user-agent": "rb-road-network-cli"}
        if access_id and access_secret:
            # A Cloudflare Access service token; see the README.
            self._headers["CF-Access-Client-Id"] = access_id
            self._headers["CF-Access-Client-Secret"] = access_secret
        self._opener = urllib.request.build_opener(_NoRedirect)

    def page_url(self, fragment=""):
        return f"{self.base_url}/{fragment}"

    # -- workspace -----------------------------------------------------------

    def workspace_key(self):
        """The key sent with requests, making a workspace if there is none.

        None means the Worker has no workspaces (an older one): its routes
        then need no key.
        """
        if self.key_source is None:
            saved = self.key_store.get(self.base_url)
            if saved:
                self._key, self.key_source = saved, "saved"
            else:
                self.new_workspace_key(replace=False)
        return self._key

    def new_workspace_key(self, replace=True):
        """Have the Worker make a workspace, and save its key.

        With `replace` false, a key that another command saved for this
        Worker in the meantime is kept and used instead: the workspace just
        made is then left unused, and the Worker removes it in time.
        """
        try:
            self.key_store.check()
        except ApiError:
            # A Worker from before workspaces has no key to save, so it does
            # not need the store. Its status says which kind it is.
            if "workspace" in self.status():
                raise
            self._key, self.key_source = None, "none"
            return None
        try:
            made = self._json("POST", "/api/workspace", workspace=False)
        except ApiError as exc:
            if exc.status != 404:
                raise
            self._key, self.key_source = None, "none"
            return None
        if replace:
            self.key_store.put(self.base_url, made["key"])
            kept = made["key"]
        else:
            kept = self.key_store.claim(self.base_url, made["key"])
        self._key, self.key_source = kept, "saved"
        self.new_workspace = made if kept == made["key"] else None
        return made

    def workspace(self):
        """The workspace the key opens: its id, and whether it is the sample."""
        return self._json("GET", "/api/workspace")

    # -- transport -----------------------------------------------------------

    def _request(self, method, path, payload=None, workspace=True):
        headers = dict(self._headers)
        if workspace:
            key = self.workspace_key()
            if key:
                headers["authorization"] = f"Bearer {key}"
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["content-type"] = "application/json"
        req = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method
        )
        try:
            with self._opener.open(req, timeout=TIMEOUT_S) as resp:
                return resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raise self._error(exc) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            reason = getattr(exc, "reason", exc)
            raise ApiError(f"could not reach {self.base_url}: {reason}") from None

    def _error(self, exc):
        body = exc.read().decode("utf-8", "replace")
        if 300 <= exc.code < 400:
            target = exc.headers.get("location", "")
            if "cloudflareaccess.com" in target:
                return ApiError(
                    f"{self.base_url} is behind Cloudflare Access. Set "
                    f"{ACCESS_ID_ENV} and {ACCESS_SECRET_ENV} to a service token "
                    "that is allowed to reach it.",
                    exc.code,
                )
            return ApiError(
                f"{self.base_url} redirected to {target or 'another address'}; "
                "check the address.",
                exc.code,
            )
        if exc.code == 401 and self._key:
            if self.key_source == "saved":
                how = (
                    f"the key saved in {self.key_store.path} is not known there any "
                    "more. A workspace that was never used is removed after a month. "
                    "Start a new one with: rb-road-network workspace --new"
                )
            else:
                how = f"check the key given with --workspace-key or {KEY_ENV}."
            return ApiError(f"{self.base_url} does not know this workspace key: {how}", 401)
        try:
            message = json.loads(body)["error"]
        except (ValueError, KeyError, TypeError):
            message = f"HTTP {exc.code} {exc.reason}"
            if exc.code == 403:
                message += " (if this is behind Cloudflare Access, check the service token)"
        return ApiError(str(message), exc.code)

    def _json(self, method, path, payload=None, workspace=True):
        text = self._request(method, path, payload, workspace)
        try:
            return json.loads(text)
        except ValueError:
            raise ApiError(
                f"{self.base_url} did not answer with JSON; check the address."
            ) from None

    # -- API -----------------------------------------------------------------

    def status(self):
        # Needs no workspace, and so must not make one.
        return self._json("GET", "/api/status", workspace=False)

    def create_analysis(self, params):
        return self._json("POST", "/api/analyses", params)

    def analyses(self):
        """The workspace's saved stand-alone analyses, newest first."""
        return self._json("GET", "/api/analyses")["analyses"]

    def analysis(self, analysis_id):
        return self._json("GET", f"/api/analyses/{quote(analysis_id, safe='')}")

    def delete_analysis(self, analysis_id):
        """Delete a saved analysis of this workspace; returns the id deleted."""
        return self._json("DELETE", f"/api/analyses/{quote(analysis_id, safe='')}")["deleted"]

    def run_pending(self, analysis_id):
        return self._json("POST", f"/api/analyses/{quote(analysis_id, safe='')}/run")

    def report_tex(self, analysis_id):
        return self._request("GET", f"/api/analyses/{quote(analysis_id, safe='')}/report.tex")

    def area_geojson(self, analysis_id):
        return self._request("GET", f"/api/analyses/{quote(analysis_id, safe='')}/area.geojson")

    def request_detail(self, analysis_id):
        """Ask the Worker to build the detailed result in the background."""
        return self._json("POST", f"/api/analyses/{quote(analysis_id, safe='')}/detail")

    def detail_state(self, analysis_id):
        return self._json("GET", f"/api/analyses/{quote(analysis_id, safe='')}/detail")

    def detail_geojson(self, analysis_id):
        return self._request(
            "GET", f"/api/analyses/{quote(analysis_id, safe='')}/detail.geojson"
        )

    def request_batch_detail(self, batch_id):
        return self._json("POST", f"/api/batches/{quote(batch_id, safe='')}/detail")

    def create_batch(self, payload):
        return self._json("POST", "/api/batches", payload)

    def batch(self, batch_id):
        return self._json("GET", f"/api/batches/{quote(batch_id, safe='')}")

    def platform_datasets(self):
        """CSVs in the workspace owner's Rocky Branches platform storage."""
        return self._json("GET", "/api/platform/datasets")

    def save_platform_dataset(self, name, csv_text):
        """Save a sites CSV to the workspace owner's platform storage."""
        return self._json("POST", "/api/platform/datasets", {"name": name, "csv": csv_text})

    def batch_summary_csv(self, batch_id):
        return self._request("GET", f"/api/batches/{quote(batch_id, safe='')}/summary.csv")
