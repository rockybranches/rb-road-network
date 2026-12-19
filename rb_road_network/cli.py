"""Command-line client for the rb-road-network Worker.

The analysis runs in the Worker; these commands send it a start point (or a
CSV of sites), print the result and save the report files.

    rb-road-network status
    rb-road-network run --lat 33.732 --lon -84.4166 --name Atlanta
    rb-road-network batch --csv batch_inputs.csv
    rb-road-network batch --resume BATCH_ID
    rb-road-network detail ANALYSIS_ID
    rb-road-network list
    rb-road-network delete ANALYSIS_ID

    rb-road-network workspace

The Worker address comes from --url or RB_API_URL (default
http://localhost:8787, the local development server).

What is stored belongs to a workspace. The first command that stores or
reads anything has the Worker make one and saves its key; see the
`workspace` command.
"""

import json
import re
import sys
import time
from pathlib import Path

import click

from .client import DEFAULT_URL, KEY_ENV, URL_ENV, ApiError, Client

DEFAULT_OUTPUT_DIR = "output"
DETAIL_SUFFIX = "-detail.geojson"
DEFAULT_DETAIL_TIMEOUT_S = 1800
POLL_S = 5.0
LIST_LIMIT = 100  # the most saved analyses the Worker lists


def _stem(label, fallback):
    """A file name stem from a site name; anything unusual becomes '_'."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", label or "").strip("._")
    return stem[:80] or fallback


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _save_outputs(client, record, tex_path):
    """Save the LaTeX table, the full result and the reachable area.

    The three files share a name: the given path plus .json and .geojson
    beside it. Returns the paths written.
    """
    aid = record["id"]
    paths = [tex_path, tex_path.with_suffix(".json"), tex_path.with_suffix(".geojson")]
    _write(paths[0], client.report_tex(aid))
    _write(paths[1], json.dumps(record, indent=2) + "\n")
    _write(paths[2], client.area_geojson(aid))
    return paths


def _detail_path(tex_path):
    """Where the detailed result goes, beside the other files of a site."""
    return tex_path.with_name(tex_path.stem + DETAIL_SUFFIX)


def _fetch_details(client, jobs, timeout_s, batch_id=None):
    """Request detailed results, wait for them and save each one.

    `jobs` maps analysis id -> (label, path). The Worker builds the files in
    the background, so this polls until each is done or failed, or until
    `timeout_s` passes. Returns the number that did not finish.
    """
    if batch_id is not None:
        client.request_batch_detail(batch_id)
    else:
        for aid in jobs:
            client.request_detail(aid)
    click.echo(f"Building {len(jobs)} detailed result(s) in the background...")
    deadline = time.monotonic() + timeout_s
    waiting = dict(jobs)
    problems = 0
    while waiting:
        for aid, (label, path) in list(waiting.items()):
            detail = client.detail_state(aid)["detail"] or {}
            status = detail.get("status")
            if status == "done":
                _write(path, client.detail_geojson(aid))
                click.echo(f"{label}: {detail['points']:,} points saved to {path}")
                del waiting[aid]
            elif status == "failed":
                click.secho(f"{label}: detailed result failed: {detail['error']}", fg="red", err=True)
                problems += 1
                del waiting[aid]
        if not waiting:
            break
        if time.monotonic() >= deadline:
            for aid, (label, _) in waiting.items():
                click.secho(
                    f"{label}: still being built; fetch it later with "
                    f"rb-road-network detail {aid}",
                    fg="yellow",
                    err=True,
                )
            return problems + len(waiting)
        time.sleep(POLL_S)
    return problems


def _people(n):
    return f"{n:,.0f}"


def _print_result(record):
    result = record["result"]
    report = result["report"]
    years = report["years"]
    reachable = result["reachable"]
    for warning in result["warnings"]:
        click.secho(f"Warning: {warning}", fg="yellow", err=True)
    if result["start"]["moved_to_nearest_road"]:
        click.echo(
            "Start point moved to the nearest road: "
            f"{result['start']['lat']}, {result['start']['lon']}"
        )

    rows = [
        [c["name"], c["state"]] + [_people(p) for p in c["population"]]
        for c in report["counties"]
    ]
    rows.append(["Total", ""] + [_people(t) for t in report["totals"]])
    header = ["County", "State"] + [str(y) for y in years]
    widths = [max(len(r[i]) for r in [header] + rows) for i in range(len(header))]

    def line(cells):
        left = [cells[0].ljust(widths[0]), cells[1].ljust(widths[1])]
        return "  ".join(left + [c.rjust(w) for c, w in zip(cells[2:], widths[2:])])

    click.echo()
    click.echo(line(header))
    click.echo("  ".join("-" * w for w in widths))
    for row in rows[:-1]:
        click.echo(line(row))
    click.echo("  ".join("-" * w for w in widths))
    click.echo(line(rows[-1]))
    click.echo()

    base, target = report["base_year"], report["target_year"]
    pct = report["percent_increase"]
    growth = f" ({pct:.1f}%)" if pct is not None else ""
    click.echo(f"Reachable area: {reachable['km2']:,.0f} km² in {len(report['counties'])} counties")
    click.echo(
        f"Population {base} to {target}: "
        f"{_people(report['population_increase'])} more people{growth}"
    )
    click.echo(
        f"Tons at {report['tons_per_person']:g} per person: "
        f"{_people(report['tons_base'])} in {base}, "
        f"{_people(report['tons_target'])} in {target}, "
        f"{_people(report['tons_increase'])} more"
    )
    missing = report["missing_population"]
    if missing:
        names = ", ".join(f"{c['name']}, {c['state']}" for c in missing)
        click.secho(
            f"Left out of the totals (no population figures): {names}",
            fg="yellow",
            err=True,
        )


@click.group()
@click.option(
    "--url",
    envvar=URL_ENV,
    default=DEFAULT_URL,
    show_default=True,
    help=f"Address of the Worker. Also read from {URL_ENV}.",
)
@click.option(
    "--workspace-key",
    envvar=KEY_ENV,
    default=None,
    help="Key of the workspace to use, for example one copied from the map "
    f"page. Also read from {KEY_ENV}. [default: the key saved for this "
    "Worker, or a new workspace]",
)
@click.pass_context
def cli(ctx, url, workspace_key):
    """Road-distance market area analysis.

    Stored analyses and batches are private to a workspace; see the
    workspace command.

    If the Worker is behind Cloudflare Access, put a service token in
    RB_ACCESS_CLIENT_ID and RB_ACCESS_CLIENT_SECRET.
    """
    ctx.obj = client = Client(url, workspace_key=workspace_key)

    @ctx.call_on_close
    def _say_if_a_workspace_was_made():
        if client.new_workspace and ctx.invoked_subcommand != "workspace":
            click.secho(
                f"Started workspace {client.new_workspace['id']} on {client.base_url}; "
                f"its key is saved in {client.key_store.path}. "
                "See: rb-road-network workspace",
                fg="yellow",
                err=True,
            )


@cli.command()
@click.pass_obj
def status(client):
    """Show which datasets the Worker has loaded."""
    try:
        s = client.status()
    except ApiError as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(f"Worker: {client.base_url}")
    click.echo(f"Roads dataset: {s['active']['roads']}")
    click.echo(f"Counties dataset: {s['active']['counties']}")
    for layer in s["raster_tiles"]:
        click.echo(f"  {layer['dataset']} / {layer['layer']}: {layer['tiles']:,} tiles")
    click.echo(
        f"Counties: {s['counties']:,} "
        f"({s['counties_with_population']:,} with population figures)"
    )


@cli.command()
@click.option(
    "--new", "make_new", is_flag=True,
    help="Start a new workspace and save its key in place of the saved one.",
)  # fmt: skip
@click.option("--show-key", is_flag=True, help="Print the workspace key.")
@click.pass_obj
def workspace(client, make_new, show_key):
    """Show which workspace the commands use.

    Analyses and batches are stored in a workspace, and only whoever holds
    its key sees them. The first time it is needed, the client has the
    Worker make a workspace and saves the key; a new workspace starts with a
    copy of the sample analyses.

    To use the workspace of the map page here, copy its key from the page
    ("Your workspace") and pass it with --workspace-key or RB_WORKSPACE_KEY.
    To open this workspace on the map page, print its key with --show-key
    and enter it there under "Use another key". The links the other
    commands print open in a browser that uses the same workspace.
    """
    try:
        if make_new:
            if client.key_source == "given":
                raise click.UsageError(
                    f"--new replaces the saved key; leave out --workspace-key and {KEY_ENV}"
                )
            if client.new_workspace_key() is None:
                raise click.ClickException(f"{client.base_url} has no workspaces")
        key = client.workspace_key()
        if key is None:
            click.echo(f"Worker: {client.base_url}")
            click.echo("This Worker has no workspaces: everything stored there is shared.")
            return
        info = client.workspace()
    except ApiError as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(f"Worker: {client.base_url}")
    click.echo(f"Workspace: {info['id']}" + (" (the sample data)" if info.get("sample") else ""))
    if client.key_source == "given":
        click.echo(f"Key: given with --workspace-key or {KEY_ENV}")
    else:
        new = " (new)" if client.new_workspace else ""
        click.echo(f"Key: saved in {client.key_store.path}{new}")
    if show_key:
        click.echo(key)


@cli.command()
@click.option("--lat", type=float, required=True, help="Latitude in decimal degrees.")
@click.option("--lon", type=float, required=True, help="Longitude in decimal degrees.")
@click.option(
    "-r", "--radius", type=float, default=75000, show_default=True,
    help="Distance by road, in metres.",
)  # fmt: skip
@click.option(
    "-t", "--tons-per-person", type=float, default=4.5, show_default=True,
    help="Tons per person.",
)  # fmt: skip
@click.option(
    "--min-km2", type=float, default=0, show_default=True,
    help="Leave out counties with less reachable area than this.",
)  # fmt: skip
@click.option("--name", default="", help="Name for the stored analysis.")
@click.option(
    "--detail", is_flag=True,
    help="Also save the fully detailed result: every reached 250 m road cell "
    f"as GeoJSON, in the legacy layout (<name>{DETAIL_SUFFIX}). It is built "
    "in the background and can take a few minutes.",
)  # fmt: skip
@click.option(
    "-f", "--output", type=click.Path(dir_okay=False, path_type=Path), default=None,
    help="Where to save the LaTeX table; the full result (.json) and the "
    "reachable area (.geojson) are saved beside it. "
    f"[default: {DEFAULT_OUTPUT_DIR}/<name or id>.tex]",
)  # fmt: skip
@click.pass_obj
def run(client, lat, lon, radius, tons_per_person, min_km2, name, detail, output):
    """Analyse one start point and save the results."""
    try:
        record = client.create_analysis(
            {
                "lat": lat,
                "lon": lon,
                "radius_m": radius,
                "tons_per_person": tons_per_person,
                "min_km2": min_km2,
                "label": name,
            }
        )
        _print_result(record)
        if output is None:
            output = Path(DEFAULT_OUTPUT_DIR) / f"{_stem(name, record['id'])}.tex"
        paths = _save_outputs(client, record, output)
        click.echo()
        click.echo("Saved: " + ", ".join(str(p) for p in paths))
        click.echo(f"Map: {client.page_url('#a/' + record['id'])}")
        if detail:
            label = name or record["id"]
            jobs = {record["id"]: (label, _detail_path(output))}
            if _fetch_details(client, jobs, DEFAULT_DETAIL_TIMEOUT_S):
                sys.exit(1)
    except ApiError as exc:
        raise click.ClickException(str(exc)) from None


@cli.command()
@click.option(
    "--csv", "csv_file", type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Sites CSV with a header row: site, lat, lon.",
)  # fmt: skip
@click.option(
    "--dataset", "dataset_id",
    help="Take the sites from a CSV in your Rocky Branches storage, by its "
    "dataset id (see `datasets`).",
)  # fmt: skip
@click.option("--file", "file_id", help="With --dataset, which file, for a dataset with several.")
@click.option(
    "--save-to-platform", "save_name", default=None, metavar="NAME",
    help="With --csv, also save the CSV to your Rocky Branches storage under NAME.",
)  # fmt: skip
@click.option("--resume", "batch_id", help="Continue an existing batch by its id.")
@click.option("--name", default="", help="Name for the batch.")
@click.option(
    "-r", "--radius", type=float, default=75000, show_default=True,
    help="Distance by road, in metres.",
)  # fmt: skip
@click.option(
    "-t", "--tons-per-person", type=float, default=4.5, show_default=True,
    help="Tons per person.",
)  # fmt: skip
@click.option(
    "--min-km2", type=float, default=0, show_default=True,
    help="Leave out counties with less reachable area than this.",
)  # fmt: skip
@click.option(
    "-o", "--output-dir", type=click.Path(file_okay=False, path_type=Path),
    default=DEFAULT_OUTPUT_DIR, show_default=True,
    help="Directory for the summary CSV and the per-site files.",
)  # fmt: skip
@click.option(
    "--retry-failed", is_flag=True,
    help="With --resume, also run again the sites that failed.",
)  # fmt: skip
@click.option(
    "--detail", is_flag=True,
    help=f"Also save each site's fully detailed result (<site>{DETAIL_SUFFIX}).",
)  # fmt: skip
@click.pass_obj
def batch(client, csv_file, dataset_id, file_id, save_name, batch_id, name, radius,
          tons_per_person, min_km2, output_dir, retry_failed, detail):  # fmt: skip
    """Analyse every site in a CSV.

    The CSV is a file here (--csv) or one in your Rocky Branches storage
    (--dataset). Finished sites are stored by the Worker as they complete,
    so an interrupted batch can be continued with --resume.
    """
    if sum(x is not None for x in (csv_file, dataset_id, batch_id)) != 1:
        raise click.UsageError("give one of --csv, --dataset or --resume")
    if file_id is not None and dataset_id is None:
        raise click.UsageError("--file goes with --dataset")
    if save_name is not None and csv_file is None:
        raise click.UsageError("--save-to-platform goes with --csv")
    settings = {"radius_m": radius, "tons_per_person": tons_per_person, "min_km2": min_km2}
    try:
        if csv_file is not None:
            payload = {
                "label": name or csv_file.stem,
                "csv": csv_file.read_text(encoding="utf-8-sig"),
                **settings,
            }
            if save_name is not None:
                payload["save_to_platform"] = True
                payload["dataset_name"] = save_name or csv_file.stem
            created = client.create_batch(payload)
        elif dataset_id is not None:
            payload = {"dataset_id": dataset_id, **settings}
            if file_id:
                payload["file_id"] = file_id
            if name:
                payload["label"] = name
            created = client.create_batch(payload)
        else:
            created = client.batch(batch_id)
        if created.get("source"):
            src = created["source"]
            click.echo(f"Sites from your storage: {src['name']} ({src['filename']})")
        if created.get("saved"):
            click.echo(f"Saved to your Rocky Branches storage as {created['saved']['name']}")
        batch_id = created["id"]
        sites = created["analyses"]
        click.echo(f"Batch {batch_id} ({created['label']}): {len(sites)} site(s)")
        click.echo(f"Map: {client.page_url('#b/' + batch_id)}")

        wanted = {"pending", "failed"} if retry_failed else {"pending"}
        failed = 0
        used = set()
        detail_jobs = {}
        for n, site in enumerate(sites, start=1):
            label = site["request"]["label"] or f"site {n}"
            stem = _stem(site["request"]["label"], f"site_{n}")
            if stem in used:
                stem = f"{stem}_{n}"
            used.add(stem)
            if site["status"] in wanted:
                site = client.run_pending(site["id"])
            prefix = f"[{n}/{len(sites)}] {label}: "
            if site["status"] == "done":
                # The run and list responses carry only the summary; the
                # saved file gets the full result.
                _save_outputs(client, client.analysis(site["id"]), output_dir / f"{stem}.tex")
                detail_jobs[site["id"]] = (label, output_dir / f"{stem}{DETAIL_SUFFIX}")
                s = site["summary"]
                click.echo(
                    f"{prefix}{s['counties']} counties, "
                    f"{_people(s['population_base'])} to "
                    f"{_people(s['population_target'])} people"
                )
            elif site["status"] == "failed":
                failed += 1
                click.secho(f"{prefix}failed: {site['error']}", fg="red", err=True)
            else:
                click.echo(f"{prefix}not run")

        summary_path = output_dir / f"batch_{batch_id}_summary.csv"
        _write(summary_path, client.batch_summary_csv(batch_id))
        if detail and detail_jobs:
            failed += _fetch_details(
                client, detail_jobs, DEFAULT_DETAIL_TIMEOUT_S, batch_id=batch_id
            )
    except ApiError as exc:
        hint = f". Continue with: rb-road-network batch --resume {batch_id}" if batch_id else ""
        raise click.ClickException(f"{exc}{hint}") from None
    click.echo(f"Summary: {summary_path}")
    if failed:
        click.secho(f"{failed} site(s) failed.", fg="red", err=True)
        sys.exit(1)


@cli.command()
@click.argument("analysis_id")
@click.option(
    "-o", "--output", type=click.Path(dir_okay=False, path_type=Path), default=None,
    help=f"Where to save it. [default: {DEFAULT_OUTPUT_DIR}/<name or id>{DETAIL_SUFFIX}]",
)  # fmt: skip
@click.option(
    "--timeout", type=float, default=DEFAULT_DETAIL_TIMEOUT_S, show_default=True,
    help="Seconds to wait for it to be built.",
)  # fmt: skip
@click.pass_obj
def detail(client, analysis_id, output, timeout):
    """Save the fully detailed result of a stored analysis.

    This is every reached 250 m road cell as GeoJSON, in the layout the
    earlier C++ program wrote (a StartPoint and an AccessibleArea
    MultiPoint). The Worker builds it in the background the first time it is
    asked for; this waits for it and saves it.
    """
    try:
        record = client.analysis(analysis_id)
        label = record["request"]["label"] or analysis_id
        if output is None:
            stem = _stem(record["request"]["label"], analysis_id)
            output = Path(DEFAULT_OUTPUT_DIR) / f"{stem}{DETAIL_SUFFIX}"
        problems = _fetch_details(client, {analysis_id: (label, output)}, timeout)
    except ApiError as exc:
        raise click.ClickException(str(exc)) from None
    if problems:
        sys.exit(1)


def _saved_line(record):
    """One saved analysis on a line: id, day saved, name, and its size."""
    request = record["request"]
    name = request.get("label") or f"{request['lat']:.4f}, {request['lon']:.4f}"
    if record.get("sample_id"):
        name += " (sample)"
    parts = [record["id"], (record.get("created_at") or "")[:10], name]
    if request.get("radius_m") is not None:
        parts.append(f"{request['radius_m'] / 1000:g} km")
    summary = record.get("summary")
    if summary:
        parts.append(
            f"{summary['counties']} counties, {_people(summary['population_target'])} people"
        )
    elif record.get("status") and record["status"] != "done":
        parts.append(record["status"])
    return "  ".join(part for part in parts if part)


@cli.group(invoke_without_command=True)
@click.pass_context
def datasets(ctx):
    """CSVs in your Rocky Branches storage, for batches.

    With no subcommand, lists them: the dataset id to give `batch --dataset`,
    and the file id for a dataset with several CSVs. Needs a workspace that
    belongs to your Rocky Branches account (a command-line key made under
    Your workspace on the map page).
    """
    if ctx.invoked_subcommand is not None:
        return
    client = ctx.obj
    try:
        listed = client.platform_datasets()
    except ApiError as exc:
        raise click.ClickException(str(exc)) from None
    sources = listed["sources"]
    if not sources:
        click.echo("No CSV files in your storage yet.")
    for s in sources:
        click.echo(f"{s['datasetId']}  {s['fileId']}  {s['name']}  ({s['filename']}, {s['status']})")
    if listed.get("truncated"):
        click.echo("(the newest shown)")


@datasets.command("save")
@click.argument("csv_file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--name", default="", help="Its name in your storage. [default: the file's name]")
@click.pass_obj
def datasets_save(client, csv_file, name):
    """Save a sites CSV to your Rocky Branches storage, without running it."""
    try:
        saved = client.save_platform_dataset(
            name or csv_file.stem, csv_file.read_text(encoding="utf-8-sig")
        )["saved"]
    except ApiError as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(f"Saved as {saved['name']}: dataset {saved['datasetId']}, file {saved['fileId']}")


@cli.command("list")
@click.pass_obj
def list_saved(client):
    """List the saved analyses of the workspace, newest first.

    Each line starts with the analysis id, which `detail` and `delete` take.
    The sites of a batch are not listed; see the batch on the map page.
    """
    try:
        saved = client.analyses()
    except ApiError as exc:
        raise click.ClickException(str(exc)) from None
    if not saved:
        click.echo("Nothing saved yet.")
        return
    for record in saved:
        click.echo(_saved_line(record))
    if len(saved) >= LIST_LIMIT:
        click.secho(
            f"These are the {LIST_LIMIT} newest; the Worker lists no more than that.",
            fg="yellow",
            err=True,
        )


@cli.command()
@click.argument("analysis_ids", metavar="ANALYSIS_ID...", nargs=-1, required=True)
@click.option("-y", "--yes", is_flag=True, help="Delete without asking first.")
@click.pass_obj
def delete(client, analysis_ids, yes):
    """Delete saved analyses from the workspace, for good.

    Take the ids from `rb-road-network list`. The command shows what it is
    about to delete and asks first; --yes skips the question, for scripts.
    Only analyses of your own workspace can be deleted, and a deleted one
    cannot be brought back. The sites of a batch are not deleted one by one:
    delete the batch, on the map page.
    """
    # Look every one up first, so that a mistyped id stops the command
    # before anything is deleted.
    found = {}
    try:
        for analysis_id in analysis_ids:
            if not analysis_id.strip():
                raise click.UsageError("an analysis id is empty; nothing was deleted")
            record = client.analysis(analysis_id)
            if record.get("batch_id"):
                raise click.ClickException(
                    f"{analysis_id} is a site of batch {record['batch_id']}, which is deleted "
                    "as a whole on the map page; nothing was deleted."
                )
            found[record["id"]] = record
    except ApiError as exc:
        if exc.status == 404:
            raise click.ClickException(
                f"{analysis_id} is not a saved analysis of this workspace; nothing was deleted. "
                "See: rb-road-network list"
            ) from None
        raise click.ClickException(str(exc)) from None
    try:
        # Older guest keys read their workspace but cannot change it. Say so
        # here, before the question, rather than after a yes.
        if client.workspace_key() is not None and client.workspace().get("read_only"):
            raise click.ClickException(
                "this key opens its workspace to look at only, so nothing can be deleted "
                "with it. Sign in on the map page with your Rocky Branches account and "
                "make a command-line key under Your workspace."
            )
    except ApiError as exc:
        raise click.ClickException(str(exc)) from None
    for record in found.values():
        click.echo(_saved_line(record))
    if not yes:
        what = "this saved analysis" if len(found) == 1 else f"these {len(found)} saved analyses"
        click.confirm(f"Delete {what}? This cannot be undone", abort=True)
    deleted = 0
    try:
        for analysis_id in found:
            try:
                client.delete_analysis(analysis_id)
            except ApiError as exc:
                # Gone since it was looked up (deleted on the map page, say),
                # which is what was asked for.
                if exc.status != 404:
                    raise
            deleted += 1
    except ApiError as exc:
        raise click.ClickException(f"{exc} (deleted {deleted} of {len(found)})") from None
    click.echo(f"Deleted {deleted} saved " + ("analysis." if deleted == 1 else "analyses."))


if __name__ == "__main__":
    cli()
