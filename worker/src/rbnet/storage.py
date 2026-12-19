"""The customer's own storage on the Rocky Branches platform, for batch inputs.

A batch's sites can come from a CSV the customer keeps in their platform
storage (app.rockybranches.com, Datasets), and a sites CSV made here can be
saved there as a new dataset. The platform does the reading and saving, over
the same PLATFORM binding as the access checks (rb-platform's
service-datasets.ts, on its ServiceAccess entrypoint):

  datasets(subject, service)                           -> {"sources": [...], "truncated"}
  readDataset(subject, service, dataset_id, file_id)   -> {"source", "text"}
  saveDataset(subject, service, name, filename, text)  -> {"dataset", "source"}

`subject` says whose storage: {"session": <rb_session token>} for a signed-in
visitor, checked by the platform, or {"user": <tenant id>} for the owner of
the workspace a command-line key opens. The platform also checks that the
customer has this service, and scopes every query to them.

Something the customer can fix comes back as {"error", "status"}; this module
turns that into `StorageRefused`. Any other answer it can't read is
`BadAnswer`, and the caller refuses rather than guesses.

Nothing here imports Cloudflare modules; entry.py makes the calls.
"""

import json

from rbnet.tenant import BadAnswer

# The most of a sites CSV this Worker will save; the platform has its own cap.
MAX_SAVE_BYTES = 5 * 1024 * 1024

_SOURCE_FIELDS = ("datasetId", "fileId", "name", "filename", "sizeBytes", "status", "createdAt")


class StorageRefused(Exception):
    """The platform said no, for a reason the customer can act on."""

    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def subject_for_session(token):
    return json.dumps({"session": token})


def subject_for_user(user_id):
    return json.dumps({"user": user_id})


def _answer(text):
    try:
        data = json.loads(str(text))
    except (TypeError, ValueError):
        raise BadAnswer("not JSON") from None
    if not isinstance(data, dict):
        raise BadAnswer("not a JSON object")
    if "error" in data:
        status = data.get("status")
        if not isinstance(data["error"], str) or not isinstance(status, int) or not 400 <= status < 600:
            raise BadAnswer("an error without a message or status")
        # 5xx from the platform is its trouble, not the customer's request.
        raise StorageRefused(data["error"], status if status < 500 else 502)
    return data


def _source(value):
    if not isinstance(value, dict):
        raise BadAnswer("a source is not an object")
    source = {k: value.get(k) for k in _SOURCE_FIELDS}
    for key in ("datasetId", "fileId", "name", "filename"):
        if not isinstance(source[key], str) or not source[key]:
            raise BadAnswer(f"a source has no {key}")
    return source


def read_list(text):
    """datasets(): {"sources": [source, ...], "truncated": bool}."""
    data = _answer(text)
    sources = data.get("sources")
    if not isinstance(sources, list):
        raise BadAnswer("no sources")
    return {"sources": [_source(s) for s in sources], "truncated": bool(data.get("truncated"))}


def read_file(text):
    """readDataset(): {"source": source, "text": str}."""
    data = _answer(text)
    if not isinstance(data.get("text"), str):
        raise BadAnswer("no text")
    return {"source": _source(data.get("source")), "text": data["text"]}


def read_saved(text):
    """saveDataset(): the saved file, as a source."""
    return _source(_answer(text).get("source"))


def dataset_ref(data):
    """The (dataset_id, file_id) a request names, or None when it names none."""
    dataset_id = data.get("dataset_id")
    if dataset_id is None or dataset_id == "":
        return None
    file_id = data.get("file_id") or None
    if not isinstance(dataset_id, str) or len(dataset_id) > 100:
        raise ValueError("dataset_id must be a dataset's id")
    if file_id is not None and (not isinstance(file_id, str) or len(file_id) > 100):
        raise ValueError("file_id must be a file's id")
    return dataset_id, file_id


def filename_for(name):
    """A file name for a saved CSV, from the name the customer gave it.

    It keeps the name as typed, brackets and all, and leaves out only what
    a file name can't hold (slashes, control characters, and the like)."""
    kept = "".join(c for c in str(name or "") if c.isalnum() or c in "-_ .()[],&'+")
    stem = " ".join(kept.split()).strip(" .")[:80] or "sites"
    return stem if stem.lower().endswith(".csv") else f"{stem}.csv"
