"""
Export every feature layer in an ArcGIS Enterprise portal to shapefiles.

Target: ArcGIS Enterprise 11.2 portals, run from the ArcGIS Pro 3.2 Python
environment (arcgispro-py3, Python 3.9), which includes arcpy.

Workflow
  1. Sign in to the portal with a token (--token, or the PORTAL_TOKEN env var).
  2. Search the portal for Feature Service items the token's user can see, and
     list each service's layers. Every layer gets a row in the progress CSV.
  3. Export the layers one at a time with arcpy.conversion.ExportFeatures, one
     shapefile per layer, into the output folder. A failing layer is recorded
     and the script moves on to the next one.

Progress CSV (default: export_progress.csv in the output folder) has the
columns progress, status, layer_name, item_id, filename, path and more. It is
rewritten after every layer, so it shows how far the run has got. Run the
script again to resume: layers already DONE (with their shapefile on disk)
are skipped, the rest are exported.

Run `python export_feature_layers.py --help` for options.
"""
from __future__ import annotations

import argparse
import csv
import datetime as _dt
import getpass
import json
import logging
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

log = logging.getLogger("export_feature_layers")

#: Columns of the progress CSV, in order
CSV_COLUMNS = [
    "progress", "status", "layer_name", "item_id", "filename", "path",
    "item_title", "layer_id", "layer_url", "feature_count", "message", "updated_at",
]

PENDING = "PENDING"        # found, not exported yet
EXPORTING = "EXPORTING"    # being exported now (left behind if the run was interrupted)
DONE = "DONE"
FAILED = "FAILED"
SKIPPED = "SKIPPED"        # not exportable to a shapefile (e.g. a table)

#: Token lifetime assumed when --token-expiry is not given
DEFAULT_TOKEN_MINUTES = 60
#: Longest shapefile base name the script makes (Windows paths stay short)
MAX_NAME = 60


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def now_text() -> str:
    return _dt.datetime.now().isoformat(timespec="seconds")


def safe_name(text: str, fallback: str = "layer") -> str:
    """A file-system-safe shapefile base name."""
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", text or "").strip("_")
    cleaned = re.sub(r"_+", "_", cleaned)
    return cleaned[:MAX_NAME].rstrip("_") or fallback


def token_expiry_seconds(value: Optional[str], now: Optional[float] = None) -> int:
    """
    The token expiry as seconds since the epoch, as SignInToPortal expects.
    Accepts seconds or milliseconds (generateToken returns milliseconds), or a
    number of minutes from now written as "+90". Blank = DEFAULT_TOKEN_MINUTES from now.
    """
    now = _dt.datetime.now().timestamp() if now is None else now
    text = (value or "").strip()
    if not text:
        return int(now + DEFAULT_TOKEN_MINUTES * 60)
    if text.startswith("+"):
        return int(now + float(text[1:]) * 60)
    number = float(text)
    if number > 1e11:  # milliseconds
        number /= 1000.0
    if number <= now:
        raise ValueError("the token expiry {} is in the past".format(value))
    return int(number)


# ---------------------------------------------------------------------------
# Portal REST access
# ---------------------------------------------------------------------------

class PortalError(RuntimeError):
    pass


#: (url, form fields) -> parsed JSON response
Transport = Callable[[str, Dict[str, Any]], Dict[str, Any]]


class PortalClient:
    """Minimal portal/server REST client that sends the token with every request."""

    def __init__(self, portal_url: str, token: str, referer: Optional[str] = None,
                 verify_ssl: bool = True, timeout: int = 120, transport: Optional[Transport] = None) -> None:
        self.portal_url = portal_url.rstrip("/")
        self.token = token
        self.referer = referer or self.portal_url
        self.timeout = timeout
        self._context = None if verify_ssl else ssl._create_unverified_context()  # noqa: S323 (opt-in)
        self._transport = transport or self._post

    def _post(self, url: str, fields: Dict[str, Any]) -> Dict[str, Any]:
        body = urllib.parse.urlencode(fields).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={
            "Referer": self.referer, "Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=self.timeout, context=self._context) as resp:  # noqa: S310
            return json.loads(resp.read().decode("utf-8"))

    def get_json(self, url: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        fields = dict(params or {}, f="json", token=self.token)
        payload = self._transport(url, fields)
        if isinstance(payload, dict) and "error" in payload:
            err = payload["error"] or {}
            details = "; ".join(str(d) for d in err.get("details") or [] if d)
            raise PortalError("{} (code {}){}".format(err.get("message", "error"), err.get("code", "?"),
                                                      ": " + details if details else ""))
        return payload

    def whoami(self) -> str:
        """The signed-in username; fails when the token is not valid for this portal."""
        info = self.get_json(self.portal_url + "/sharing/rest/community/self")
        if not info.get("username"):
            raise PortalError("the token is not signed in to {}".format(self.portal_url))
        return info["username"]

    def search_feature_services(self, extra_query: Optional[str] = None, owner: Optional[str] = None,
                                page_size: int = 100) -> Iterator[Dict[str, Any]]:
        q = 'type:"Feature Service"'
        if owner:
            q += ' AND owner:"{}"'.format(owner)
        if extra_query:
            q += " AND ({})".format(extra_query)
        start = 1
        while True:
            res = self.get_json(self.portal_url + "/sharing/rest/search", {
                "q": q, "num": page_size, "start": start, "sortField": "title", "sortOrder": "asc"})
            for item in res.get("results") or []:
                if item.get("type") == "Feature Service":  # search on type is not exact
                    yield item
            nxt = res.get("nextStart", -1)
            if not nxt or nxt <= start:
                return
            start = nxt


# ---------------------------------------------------------------------------
# Jobs (one per layer) and the progress CSV
# ---------------------------------------------------------------------------

@dataclass
class Job:
    item_id: str
    item_title: str
    layer_id: str
    layer_name: str
    layer_url: str
    status: str = PENDING
    filename: str = ""
    path: str = ""
    feature_count: str = ""
    message: str = ""
    updated_at: str = ""
    progress: str = ""

    @property
    def key(self) -> Tuple[str, str]:
        return (self.item_id, self.layer_id)

    def row(self) -> Dict[str, str]:
        return {c: str(getattr(self, c) or "") for c in CSV_COLUMNS}


_LAYER_URL = re.compile(r"/(FeatureServer|MapServer)/(\d+)$", re.IGNORECASE)


def layers_of_item(client: PortalClient, item: Dict[str, Any]) -> List[Job]:
    """One Job per layer of a Feature Service item. Tables and group layers become SKIPPED jobs."""
    item_id, title = item.get("id", ""), item.get("title") or item.get("name") or item.get("id", "")
    url = (item.get("url") or "").split("?")[0].rstrip("/")
    if not url:
        return [Job(item_id, title, "", title, "", status=SKIPPED, message="item has no service URL")]

    m = _LAYER_URL.search(url)
    if m:  # the item points at a single layer
        info = client.get_json(url)
        base = url[:m.start(2) - 1]
        entries = [dict(info, id=int(m.group(2)))]
        tables: List[Dict[str, Any]] = [entries.pop()] if info.get("type") == "Table" else []
    else:
        info = client.get_json(url)
        base = url
        entries, tables = list(info.get("layers") or []), list(info.get("tables") or [])

    jobs = []
    for layer in entries:
        lid = str(layer.get("id", ""))
        job = Job(item_id, title, lid, layer.get("name") or "layer_" + lid, "{}/{}".format(base, lid))
        if layer.get("subLayerIds") or layer.get("type") == "Group Layer":
            continue  # its sublayers are listed on their own
        jobs.append(job)
    for table in tables:
        lid = str(table.get("id", ""))
        jobs.append(Job(item_id, title, lid, table.get("name") or "table_" + lid, "{}/{}".format(base, lid),
                        status=SKIPPED, message="table without geometry; a shapefile needs geometry"))
    return jobs


def assign_filenames(jobs: List[Job], out_dir: str) -> None:
    """Give each new job a unique shapefile name: <item title>_<layer name>.shp (or just the title)."""
    taken = {j.filename.lower() for j in jobs if j.filename}
    per_item: Dict[str, int] = {}
    for j in jobs:
        if j.status in (PENDING, DONE):
            per_item[j.item_id] = per_item.get(j.item_id, 0) + 1
    for j in jobs:
        if j.filename or j.status not in (PENDING, DONE):
            continue
        if per_item.get(j.item_id, 0) == 1 and safe_name(j.layer_name).lower() == safe_name(j.item_title).lower():
            base = safe_name(j.item_title)
        else:
            base = safe_name("{}_{}".format(j.item_title, j.layer_name))
        name, n = base + ".shp", 2
        while name.lower() in taken:
            suffix = "_{}".format(n)
            name = base[:MAX_NAME - len(suffix)] + suffix + ".shp"
            n += 1
        taken.add(name.lower())
        j.filename = name
    for j in jobs:
        if j.filename:
            j.path = os.path.join(out_dir, j.filename)


def read_progress(path: str) -> Dict[Tuple[str, str], Dict[str, str]]:
    if not os.path.isfile(path):
        return {}
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return {(r.get("item_id", ""), r.get("layer_id", "")): r for r in csv.DictReader(fh)}


class ProgressFile:
    """The progress CSV, rewritten in full (atomically) on every save."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._warned = False

    def save(self, jobs: List[Job]) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", newline="", encoding="utf-8-sig") as fh:  # BOM: Excel shows non-ASCII titles
            writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
            writer.writeheader()
            for j in jobs:
                writer.writerow(j.row())
        try:
            os.replace(tmp, self.path)
            self._warned = False
        except PermissionError:  # Windows: the CSV is open in Excel; try again at the next save
            if not self._warned:
                log.warning("%s is locked (open in Excel?). Progress is in %s until it is closed.", self.path, tmp)
                self._warned = True


def merge_previous(jobs: List[Job], previous: Dict[Tuple[str, str], Dict[str, str]], force: bool) -> None:
    """Carry filenames and DONE results over from an earlier run."""
    for j in jobs:
        old = previous.get(j.key)
        if not old:
            continue
        if j.status == PENDING and old.get("filename"):
            j.filename = old["filename"]  # keep the name, so a re-run overwrites the same shapefile
        if old.get("status") == DONE and not force and j.status == PENDING:
            j.status, j.feature_count = DONE, old.get("feature_count", "")
            j.message, j.updated_at = old.get("message", ""), old.get("updated_at", "")


# ---------------------------------------------------------------------------
# Sign-in and export
# ---------------------------------------------------------------------------

def sign_in(arcpy: Any, portal_url: str, token: str, referer: Optional[str], expiry: Optional[str]) -> None:
    """Sign arcpy in with the token, so ExportFeatures can read secured layers."""
    expires = token_expiry_seconds(expiry)
    log.info("Signing arcpy in to %s with the token (referer %s, expires %s)", portal_url, referer or portal_url,
             _dt.datetime.fromtimestamp(expires).isoformat(timespec="minutes"))
    arcpy.SignInToPortal(portal_url, token=token, token_referer=referer or portal_url, token_expiry=expires)


def arcpy_error(arcpy: Any, exc: Exception) -> str:
    if isinstance(exc, getattr(arcpy, "ExecuteError", ())):
        return (arcpy.GetMessages(2) or str(exc)).strip()
    return str(exc).strip() or exc.__class__.__name__


def export_job(arcpy: Any, job: Job) -> int:
    """Export one layer to its shapefile; returns the feature count."""
    arcpy.conversion.ExportFeatures(job.layer_url, job.path)
    return int(arcpy.management.GetCount(job.path).getOutput(0))


@dataclass
class Settings:
    out_dir: str
    csv_path: str
    sleep_seconds: float = 0.0
    force: bool = False
    list_only: bool = False


def discover(client: PortalClient, query: Optional[str], owner: Optional[str]) -> List[Job]:
    jobs: List[Job] = []
    for n, item in enumerate(client.search_feature_services(query, owner), start=1):
        try:
            found = layers_of_item(client, item)
        except Exception as exc:  # an unreadable service is recorded, the rest go on
            log.warning("Cannot list layers of %s (%s): %s", item.get("title"), item.get("id"), exc)
            found = [Job(item.get("id", ""), item.get("title", ""), "", item.get("title", ""),
                         item.get("url") or "", status=FAILED, message="cannot list layers: {}".format(exc)[:1000])]
        jobs.extend(found)
        log.debug("Item %d: %s -> %d layer(s)", n, item.get("title"), len(found))
    return jobs


def run(arcpy: Any, client: PortalClient, settings: Settings, query: Optional[str] = None,
        owner: Optional[str] = None, sleep: Callable[[float], None] = time.sleep) -> Dict[str, int]:
    os.makedirs(settings.out_dir, exist_ok=True)
    log.info("Searching %s for feature services", client.portal_url)
    jobs = discover(client, query, owner)
    merge_previous(jobs, read_progress(settings.csv_path), settings.force)
    assign_filenames(jobs, settings.out_dir)
    for j in jobs:  # a DONE layer whose shapefile is gone is exported again
        if j.status == DONE and not os.path.isfile(j.path):
            j.status, j.message = PENDING, "shapefile missing; exporting again"

    total = len(jobs)
    for n, j in enumerate(jobs, start=1):
        j.progress = "{}/{}".format(n, total)
    progress = ProgressFile(settings.csv_path)
    progress.save(jobs)
    todo = [j for j in jobs if j.status == PENDING]
    log.info("Found %d layer(s) in %d item(s): %d to export, %d already done, %d skipped",
             total, len({j.item_id for j in jobs}), len(todo),
             sum(j.status == DONE for j in jobs), sum(j.status == SKIPPED for j in jobs))
    if settings.list_only:
        log.info("--list-only: nothing exported. The layer list is in %s", settings.csv_path)
        return totals_of(jobs)

    for n, j in enumerate(todo, start=1):
        if n > 1 and settings.sleep_seconds > 0:  # throttle: pause between exports, not before the first
            log.info("Sleeping %g s before the next export", settings.sleep_seconds)
            sleep(settings.sleep_seconds)
        log.info("[%d/%d] %s / %s -> %s", n, len(todo), j.item_title, j.layer_name, j.filename)
        j.status, j.message, j.updated_at = EXPORTING, "", now_text()
        progress.save(jobs)
        try:
            count = export_job(arcpy, j)
            j.status, j.feature_count = DONE, str(count)
        except Exception as exc:  # any failure is recorded; continue with the next layer
            j.status, j.message = FAILED, arcpy_error(arcpy, exc)[:1000]
            log.error("Export failed for %s: %s", j.layer_url, j.message)
        j.updated_at = now_text()
        progress.save(jobs)

    totals = totals_of(jobs)
    log.info("Done: %(DONE)d exported, %(FAILED)d failed, %(SKIPPED)d skipped. Progress: %(csv)s",
             dict(totals, csv=settings.csv_path))
    return totals


def totals_of(jobs: List[Job]) -> Dict[str, int]:
    totals = {s: 0 for s in (PENDING, DONE, FAILED, SKIPPED)}
    for j in jobs:
        totals[j.status] = totals.get(j.status, 0) + 1
    return totals


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def _non_negative_seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("not a number: {!r}".format(text))
    if value < 0 or value != value or value == float("inf"):
        raise argparse.ArgumentTypeError("must be a finite number of seconds >= 0")
    return value


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Export every feature layer in an ArcGIS Enterprise portal to shapefiles.")
    p.add_argument("--portal-url", required=True, help="Portal URL, e.g. https://gis.example.com/portal")
    p.add_argument("--out-dir", required=True, help="Folder for the shapefiles (created if missing)")
    p.add_argument("--token", nargs="?", const="PROMPT",
                   help="Portal token. Use --token alone to be prompted for it (keeps it out of the shell "
                        "history). Default: the PORTAL_TOKEN env var, else a prompt.")
    p.add_argument("--token-referer", help="Referer the token was generated for (default: the portal URL)")
    p.add_argument("--token-expiry",
                   help="Token expiry: epoch seconds or milliseconds (as generateToken returns), or '+MIN' "
                        "minutes from now. Default: +{} (PORTAL_TOKEN_EXPIRY env var if set)".format(
                            DEFAULT_TOKEN_MINUTES))
    p.add_argument("--csv", help="Progress CSV (default: export_progress.csv in --out-dir)")
    p.add_argument("--owner", help="Only items owned by this user")
    p.add_argument("--query", help='Extra portal search terms, e.g. \'tags:"parcels"\'')
    p.add_argument("--sleep", type=_non_negative_seconds, default=0.0, metavar="SECONDS",
                   help="Pause this many seconds between exports to throttle portal access (default: 0)")
    p.add_argument("--force", action="store_true", help="Export again layers an earlier run already exported")
    p.add_argument("--list-only", action="store_true",
                   help="Only list the layers into the progress CSV; export nothing")
    p.add_argument("--no-verify-ssl", action="store_true",
                   help="Do not verify the portal's HTTPS certificate (self-signed certificates only)")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None, transport: Optional[Transport] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        import arcpy  # ArcGIS Pro 3.2 Python
    except ImportError:
        log.error("arcpy is not available. Run this with ArcGIS Pro's Python (arcgispro-py3).")
        return 2
    arcpy.env.overwriteOutput = True  # re-runs replace earlier shapefiles

    token = args.token or os.environ.get("PORTAL_TOKEN") or "PROMPT"
    if token == "PROMPT":
        token = getpass.getpass("Portal token for {}: ".format(args.portal_url))
    token = token.strip()
    if not token:
        log.error("No token given. Use --token, or set PORTAL_TOKEN.")
        return 3

    portal_url = args.portal_url.rstrip("/")
    client = PortalClient(portal_url, token, args.token_referer, verify_ssl=not args.no_verify_ssl,
                          transport=transport)
    try:
        log.info("Signed in to %s as %s", portal_url, client.whoami())
        sign_in(arcpy, portal_url, token, args.token_referer,
                args.token_expiry or os.environ.get("PORTAL_TOKEN_EXPIRY"))
    except Exception as exc:
        log.error("Sign-in failed: %s", arcpy_error(arcpy, exc))
        return 3

    out_dir = os.path.abspath(args.out_dir)
    settings = Settings(out_dir=out_dir, csv_path=os.path.abspath(args.csv or os.path.join(out_dir, "export_progress.csv")),
                        sleep_seconds=args.sleep, force=args.force, list_only=args.list_only)
    try:
        totals = run(arcpy, client, settings, args.query, args.owner)
    except PortalError as exc:
        log.error("Portal search failed: %s", exc)
        return 4
    return 1 if totals.get(FAILED) else 0


if __name__ == "__main__":
    sys.exit(main())
