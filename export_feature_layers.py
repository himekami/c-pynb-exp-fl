"""
Export the feature layers of an ArcGIS Enterprise portal to shapefiles.

Target: ArcGIS Enterprise 11.2 portals, run from the ArcGIS Pro 3.2 Python
environment (arcgispro-py3, Python 3.9), which includes arcpy. Signs in with a
portal token (--token, or the PORTAL_TOKEN env var).

Steps
  1. Query the portal for all feature layers (Feature Service items) and save
     them to a local CSV file: item name, item id, URL, owner, created date
     and last modified date, one row per layer. --max-items limits how many
     items the query returns.
  2. Iterate through the CSV and export the feature layers to shapefiles, one
     layer at a time. --sleep pauses between exports to throttle the run.
  3. After each layer, save its export status in the same CSV, in the status
     column (DONE, FAILED, ...).
  4. Later runs refer to the CSV for the next layer to export and skip the
     layers already exported. Step 1 runs again only with --refresh (to pick
     up new layers), or when the CSV does not exist yet.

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
from dataclasses import dataclass, fields as dc_fields
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

log = logging.getLogger("export_feature_layers")

#: Columns of the CSV file, in order
CSV_COLUMNS = [
    "progress", "status",
    # step 1: from the portal query
    "item_name", "item_id", "item_url", "owner", "created", "modified",
    "layer_name", "layer_id", "layer_url",
    # step 2: the export
    "filename", "path", "feature_count", "message", "updated_at",
]
#: Columns a CSV must have for step 2 to work from it
REQUIRED_COLUMNS = ("status", "item_id", "layer_id", "layer_url", "filename", "path")
DEFAULT_CSV = "feature_layers.csv"

PENDING = "PENDING"        # not exported yet
EXPORTING = "EXPORTING"    # being exported now (left behind if the run was interrupted)
DONE = "DONE"              # exported
FAILED = "FAILED"
SKIPPED = "SKIPPED"        # cannot be a shapefile (e.g. a table without geometry)

#: Token lifetime assumed when --token-expiry is not given
DEFAULT_TOKEN_MINUTES = 60
#: Longest shapefile base name the script makes (Windows paths stay short)
MAX_NAME = 60


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def now_text() -> str:
    return _dt.datetime.now().isoformat(timespec="seconds")


def portal_time(ms: Any) -> str:
    """A portal timestamp (milliseconds since the epoch) as local ISO date and time."""
    try:
        return _dt.datetime.fromtimestamp(int(ms) / 1000.0).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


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
                                max_items: Optional[int] = None, page_size: int = 100) -> Iterator[Dict[str, Any]]:
        """Feature Service items, sorted by title; at most max_items of them when it is set."""
        q = 'type:"Feature Service"'
        if owner:
            q += ' AND owner:"{}"'.format(owner)
        if extra_query:
            q += " AND ({})".format(extra_query)
        start, count = 1, 0
        while True:
            num = page_size if not max_items else max(1, min(page_size, max_items - count))
            res = self.get_json(self.portal_url + "/sharing/rest/search", {
                "q": q, "num": num, "start": start, "sortField": "title", "sortOrder": "asc"})
            for item in res.get("results") or []:
                if item.get("type") != "Feature Service":  # search on type is not exact
                    continue
                yield item
                count += 1
                if max_items and count >= max_items:
                    return
            nxt = res.get("nextStart", -1)
            if not nxt or nxt <= start:
                return
            start = nxt


# ---------------------------------------------------------------------------
# One row of the CSV per layer
# ---------------------------------------------------------------------------

@dataclass
class Job:
    item_id: str = ""
    item_name: str = ""
    item_url: str = ""
    owner: str = ""
    created: str = ""
    modified: str = ""
    layer_id: str = ""
    layer_name: str = ""
    layer_url: str = ""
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

    @classmethod
    def from_row(cls, row: Dict[str, str]) -> "Job":
        return cls(**{f.name: row.get(f.name, "") or "" for f in dc_fields(cls)})


_LAYER_URL = re.compile(r"/(FeatureServer|MapServer)/(\d+)$", re.IGNORECASE)


def item_info(item: Dict[str, Any]) -> Dict[str, str]:
    """The item fields saved in the CSV."""
    return {
        "item_id": item.get("id", ""),
        "item_name": item.get("title") or item.get("name") or item.get("id", ""),
        "item_url": (item.get("url") or "").split("?")[0].rstrip("/"),
        "owner": item.get("owner", ""),
        "created": portal_time(item.get("created")),
        "modified": portal_time(item.get("modified")),
    }


def layers_of_item(client: PortalClient, item: Dict[str, Any]) -> List[Job]:
    """One Job per layer of a Feature Service item. Tables become SKIPPED jobs; group layers are left out."""
    info = item_info(item)
    url = info["item_url"]
    if not url:
        return [Job(status=SKIPPED, message="item has no service URL", **info)]

    m = _LAYER_URL.search(url)
    service = client.get_json(url)
    if m:  # the item points at a single layer
        base = url[:m.start(2) - 1]
        entry = dict(service, id=int(m.group(2)))
        layers, tables = ([], [entry]) if service.get("type") == "Table" else ([entry], [])
    else:
        base = url
        layers, tables = list(service.get("layers") or []), list(service.get("tables") or [])

    jobs = []
    for layer in layers:
        if layer.get("subLayerIds") or layer.get("type") == "Group Layer":
            continue  # its sublayers are listed on their own
        lid = str(layer.get("id", ""))
        jobs.append(Job(layer_id=lid, layer_name=layer.get("name") or "layer_" + lid,
                        layer_url="{}/{}".format(base, lid), **info))
    for table in tables:
        lid = str(table.get("id", ""))
        jobs.append(Job(layer_id=lid, layer_name=table.get("name") or "table_" + lid,
                        layer_url="{}/{}".format(base, lid), status=SKIPPED,
                        message="table without geometry; a shapefile needs geometry", **info))
    return jobs


def assign_filenames(jobs: List[Job], out_dir: str) -> None:
    """Give each job without one a unique shapefile name: <item name>_<layer name>.shp (or just the item name)."""
    taken = {j.filename.lower() for j in jobs if j.filename}
    per_item: Dict[str, int] = {}
    for j in jobs:
        if j.status in (PENDING, DONE):
            per_item[j.item_id] = per_item.get(j.item_id, 0) + 1
    for j in jobs:
        if j.filename or j.status not in (PENDING, DONE):
            continue
        if per_item.get(j.item_id, 0) == 1 and safe_name(j.layer_name).lower() == safe_name(j.item_name).lower():
            base = safe_name(j.item_name)
        else:
            base = safe_name("{}_{}".format(j.item_name, j.layer_name))
        name, n = base + ".shp", 2
        while name.lower() in taken:
            suffix = "_{}".format(n)
            name = base[:MAX_NAME - len(suffix)] + suffix + ".shp"
            n += 1
        taken.add(name.lower())
        j.filename = name
    for j in jobs:
        if j.filename and not j.path:
            j.path = os.path.join(out_dir, j.filename)


# ---------------------------------------------------------------------------
# The CSV file
# ---------------------------------------------------------------------------

class CsvError(RuntimeError):
    pass


def read_csv(path: str) -> List[Job]:
    """The rows of the CSV ([] when there is none)."""
    if not os.path.isfile(path):
        return []
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            missing = [c for c in REQUIRED_COLUMNS if c not in (reader.fieldnames or [])]
            if reader.fieldnames and missing:
                raise CsvError("{} is missing the column(s) {}".format(path, ", ".join(missing)))
            return [Job.from_row({k: (v or "").strip() for k, v in r.items() if k}) for r in reader]
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise CsvError("cannot read {}: {}".format(path, exc))


class CsvFile:
    """The CSV, rewritten in full (atomically) on every save."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._warned = False

    def save(self, jobs: List[Job]) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", newline="", encoding="utf-8-sig") as fh:  # BOM: Excel shows non-ASCII names
            writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
            writer.writeheader()
            for j in jobs:
                writer.writerow(j.row())
        try:
            os.replace(tmp, self.path)
            self._warned = False
        except PermissionError:  # Windows: the CSV is open in Excel; try again at the next save
            if not self._warned:
                log.warning("%s is locked (open in Excel?). The statuses are in %s until it is closed.",
                            self.path, tmp)
                self._warned = True


# ---------------------------------------------------------------------------
# Settings, sign-in
# ---------------------------------------------------------------------------

@dataclass
class Settings:
    out_dir: str
    csv_path: str
    max_items: Optional[int] = None
    sleep_seconds: float = 0.0
    force: bool = False
    query_only: bool = False
    refresh: bool = False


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


def totals_of(jobs: List[Job]) -> Dict[str, int]:
    totals = {s: 0 for s in (PENDING, DONE, FAILED, SKIPPED)}
    for j in jobs:
        totals[j.status] = totals.get(j.status, 0) + 1
    return totals


# ---------------------------------------------------------------------------
# Step 1: query the portal into the CSV
# ---------------------------------------------------------------------------

def query_portal(client: PortalClient, settings: Settings, query: Optional[str] = None,
                 owner: Optional[str] = None, previous: Optional[List[Job]] = None) -> List[Job]:
    """
    Query the portal for feature layers and save them to the CSV, one row per
    layer. With `previous` (an earlier CSV, on --refresh), layers already DONE
    keep their status and file name.
    """
    log.info("Step 1: querying %s for feature layers%s", client.portal_url,
             " (at most {} items)".format(settings.max_items) if settings.max_items else "")
    jobs: List[Job] = []
    items = 0
    for item in client.search_feature_services(query, owner, settings.max_items):
        items += 1
        try:
            found = layers_of_item(client, item)
        except Exception as exc:  # an unreadable service is recorded, the rest go on
            log.warning("Cannot list the layers of %s (%s): %s", item.get("title"), item.get("id"), exc)
            found = [Job(status=FAILED, message="cannot list layers: {}".format(exc)[:1000], **item_info(item))]
        jobs.extend(found)
        log.debug("Item %d: %s -> %d layer(s)", items, item.get("title"), len(found))

    old = {j.key: j for j in previous or []}
    for j in jobs:
        before = old.get(j.key)
        if before and j.status == PENDING and before.filename:
            j.filename, j.path = before.filename, before.path  # a re-export overwrites the same shapefile
            if before.status == DONE:
                j.status, j.feature_count = DONE, before.feature_count
                j.message, j.updated_at = before.message, before.updated_at
    assign_filenames(jobs, settings.out_dir)
    for n, j in enumerate(jobs, start=1):
        j.progress = "{}/{}".format(n, len(jobs))
    CsvFile(settings.csv_path).save(jobs)
    log.info("Step 1: %d layer(s) in %d item(s) saved to %s", len(jobs), items, settings.csv_path)
    return jobs


# ---------------------------------------------------------------------------
# Steps 2-4: export from the CSV, saving each status in it
# ---------------------------------------------------------------------------

def next_layers(jobs: List[Job], force: bool) -> Dict[str, int]:
    """
    Step 4: decide from the CSV statuses which layers to export. Sets those to
    PENDING and returns the statuses as they were found.
      DONE, shapefile on disk       skipped (exported again only with --force)
      DONE, shapefile missing       exported again
      PENDING                       exported
      EXPORTING                     exported again (the run was interrupted during it)
      FAILED                        retried
      SKIPPED                       left alone
    """
    found: Dict[str, int] = {}
    for j in jobs:
        j.status = (j.status or PENDING).upper()
        found[j.status] = found.get(j.status, 0) + 1
        if j.status == SKIPPED:
            continue
        if not (j.layer_url and j.path):  # e.g. a service whose layers could not be listed
            if j.status != DONE:
                j.status = FAILED
            continue
        if j.status == EXPORTING:
            j.status, j.message = PENDING, "interrupted during export; exporting again"
        elif j.status == FAILED:
            j.status = PENDING  # the old message stays until the retry replaces it
        elif j.status == DONE and (force or not os.path.isfile(j.path)):
            j.status, j.message = PENDING, "" if force else "shapefile missing; exporting again"
        elif j.status not in (DONE, PENDING):
            j.status = PENDING  # an unknown status, e.g. edited by hand
    return found


def export_layer(arcpy: Any, job: Job) -> int:
    """Export one layer to its shapefile; returns the feature count."""
    arcpy.conversion.ExportFeatures(job.layer_url, job.path)
    return int(arcpy.management.GetCount(job.path).getOutput(0))


def export_from_csv(arcpy: Any, settings: Settings, sleep: Callable[[float], None] = time.sleep) -> Dict[str, int]:
    """Iterate through the CSV and export its layers one at a time, saving each status in the CSV."""
    jobs = read_csv(settings.csv_path)
    found = next_layers(jobs, settings.force)
    todo = [j for j in jobs if j.status == PENDING]
    log.info("Step 2: %s has %d layer(s) (%s); %d to export", settings.csv_path, len(jobs),
             ", ".join("{} {}".format(n, s) for s, n in sorted(found.items())) or "empty", len(todo))
    if found.get(EXPORTING):
        log.info("The last run was interrupted; carrying on from the CSV")
    stuck = sum(1 for j in jobs if j.status == FAILED)
    if stuck:
        log.warning("%d row(s) have no layer URL to export (their service could not be listed). "
                    "Run with --refresh to query the portal for them again.", stuck)

    out = CsvFile(settings.csv_path)
    out.save(jobs)
    if not todo:
        log.info("Nothing to export. Use --refresh to query the portal for new layers, "
                 "or --force to export everything again.")
    for n, j in enumerate(todo, start=1):
        if n > 1 and settings.sleep_seconds > 0:  # throttle: pause between exports, not before the first
            log.info("Sleeping %g s before the next export", settings.sleep_seconds)
            sleep(settings.sleep_seconds)
        log.info("[%d/%d] %s / %s -> %s", n, len(todo), j.item_name, j.layer_name, j.filename)
        j.status, j.message, j.updated_at = EXPORTING, "", now_text()
        out.save(jobs)  # step 3: the status is in the CSV while the export runs
        try:
            j.feature_count = str(export_layer(arcpy, j))
            j.status = DONE
        except Exception as exc:  # any failure is recorded; continue with the next layer
            j.status, j.message = FAILED, arcpy_error(arcpy, exc)[:1000]
            log.error("Export failed for %s: %s", j.layer_url, j.message)
        j.updated_at = now_text()
        out.save(jobs)  # step 3: save the result

    totals = totals_of(jobs)
    log.info("Done: %(DONE)d exported, %(FAILED)d failed, %(SKIPPED)d skipped. Statuses: %(csv)s",
             dict(totals, csv=settings.csv_path))
    return totals


def run(arcpy: Any, client: PortalClient, settings: Settings, query: Optional[str] = None,
        owner: Optional[str] = None, sleep: Callable[[float], None] = time.sleep) -> Dict[str, int]:
    os.makedirs(settings.out_dir, exist_ok=True)
    os.makedirs(os.path.dirname(settings.csv_path) or ".", exist_ok=True)
    log.info("Reference CSV: %s", settings.csv_path)
    try:
        existing = read_csv(settings.csv_path)
    except CsvError as exc:
        if not settings.refresh:
            raise
        log.warning("%s; --refresh rebuilds it from the portal", exc)
        existing = []

    if existing and not settings.refresh:
        log.info("Step 1 skipped: %s already lists the layers (use --refresh to query the portal again)",
                 settings.csv_path)
    else:
        query_portal(client, settings, query, owner, previous=existing)

    if settings.query_only:
        log.info("--query-only: nothing exported")
        return totals_of(read_csv(settings.csv_path))
    return export_from_csv(arcpy, settings, sleep)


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


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("not a whole number: {!r}".format(text))
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Export the feature layers of an ArcGIS Enterprise portal to shapefiles.")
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
    p.add_argument("--csv-file", "--csv", dest="csv", metavar="PATH",
                   help="Name and path of the reference CSV of layers and statuses, e.g. D:\\work\\layers.csv. "
                        "A name without a folder goes in the current folder. The folder is created if missing. "
                        "Default: {} in --out-dir".format(DEFAULT_CSV))
    p.add_argument("--max-items", type=_positive_int, metavar="N",
                   help="Step 1: query at most N feature layer items (default: all)")
    p.add_argument("--owner", help="Step 1: only items owned by this user")
    p.add_argument("--query", help='Step 1: extra portal search terms, e.g. \'tags:"parcels"\'')
    p.add_argument("--sleep", type=_non_negative_seconds, default=0.0, metavar="SECONDS",
                   help="Step 2: pause this many seconds between exports to throttle the run (default: 0)")
    p.add_argument("--refresh", action="store_true",
                   help="Run step 1 again even though the CSV exists, to pick up new layers. "
                        "Layers already DONE stay done.")
    p.add_argument("--force", action="store_true", help="Export again the layers already exported")
    p.add_argument("--query-only", action="store_true", help="Run step 1 only: save the CSV, export nothing")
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
    arcpy.env.overwriteOutput = True  # re-exports replace earlier shapefiles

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
    settings = Settings(
        out_dir=out_dir,
        csv_path=os.path.abspath(args.csv or os.path.join(out_dir, DEFAULT_CSV)),
        max_items=args.max_items, sleep_seconds=args.sleep, force=args.force,
        query_only=args.query_only, refresh=args.refresh,
    )
    try:
        totals = run(arcpy, client, settings, args.query, args.owner)
    except PortalError as exc:
        log.error("Portal query failed: %s", exc)
        return 4
    except CsvError as exc:
        log.error("%s. Fix or move the file, or pass --refresh to rebuild it from the portal.", exc)
        return 5
    return 1 if totals.get(FAILED) else 0


if __name__ == "__main__":
    sys.exit(main())
