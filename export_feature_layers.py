"""
Export the feature layers of an ArcGIS Enterprise portal to file geodatabases.

Target: ArcGIS Enterprise 11.2 portals, run from the ArcGIS Pro 3.2 Python
environment (arcgispro-py3, Python 3.9), which includes arcpy.

Sign-in, either:
  - a portal token: --token, or the PORTAL_TOKEN env var
  - a portal administrator account such as portaladmin: --username with
    --password (or PORTAL_PASSWORD, or a prompt). The script gets a token
    from the portal's generateToken and renews it before it expires.

Steps
  1. Query the portal for the non-Esri feature layers (Feature Service items)
     and save them to a local CSV file: item name, item id, URL, owner,
     created date and last modified date, one row per layer. Left out:
       - items owned by Esri accounts (owner "esri" or "esri_...")
       - feature layers served by Esri (*.arcgis.com, *.arcgisonline.com,
         *.esri.com), e.g. Living Atlas layers
     --owner keeps only the items of the given owners, --exclude-owner leaves
     owners out, and --max-items limits how many items are saved.
  2. Iterate through the CSV and export the layers one at a time, each to its
     own file geodatabase in its own folder inside the CSV's folder:
     <csv folder>/<name>/<name>.gdb/<name>. Feature layers go through
     ExportFeatures, tables (no geometry) through ExportTable. --sleep pauses
     between exports to throttle the run. --timeout limits how long one layer
     may take: the export is stopped, the layer marked FAILED, and the run
     moves on to the next layer.
  3. After each layer, save its export status in the same CSV, in the status
     column (DONE, FAILED, ...).
  4. Later runs refer to the CSV for the next layer to export and skip the
     layers already exported. --status and --item-id export only the rows
     with the given statuses and/or item ids; other rows are left as they are. Step 1 runs again only with --refresh (to pick
     up new layers), or when the CSV does not exist yet.

Log file: everything the script writes to stdout and stderr is also appended
to a log file, by default next to the CSV with the extension .log (--log-file
to choose another). Tokens and passwords are never written to it.

Run `python export_feature_layers.py --help` for options.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import datetime as _dt
import getpass
import io
import json
import logging
import multiprocessing
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, fields as dc_fields
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, TextIO, Tuple

log = logging.getLogger("export_feature_layers")

#: Columns of the CSV file, in order
CSV_COLUMNS = [
    "progress", "status",
    # step 1: from the portal query
    "item_name", "item_id", "item_url", "owner", "created", "modified",
    "layer_name", "layer_id", "layer_type", "layer_url",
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
SKIPPED = "SKIPPED"        # nothing to export (e.g. an item without a service URL)
TABLE = "Table"

#: Token lifetime assumed when --token-expiry is not given
DEFAULT_TOKEN_MINUTES = 60
#: Lifetime asked for when generating a token from a username and password
DEFAULT_GENERATED_TOKEN_MINUTES = 120
#: A generated token is renewed when it has less than this many seconds left
RENEW_MARGIN_SECONDS = 10 * 60

#: Hosts of Esri's own services; feature layers served from them are left out
ESRI_HOST_SUFFIXES = ("arcgis.com", "arcgisonline.com", "esri.com")
#: Longest geodatabase / feature class base name the script makes (Windows paths stay short)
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


def is_esri_owner(owner: Any) -> bool:
    """Esri's built-in accounts: "esri" and "esri_..." (esri_livingatlas, esri_boundaries, esri_nav, ...)."""
    name = str(owner or "").strip().lower()
    return name == "esri" or name.startswith("esri_")


def is_esri_service(url: Any) -> bool:
    """A service hosted by Esri, e.g. services.arcgis.com or services.arcgisonline.com."""
    host = (urllib.parse.urlsplit(str(url or "").strip()).hostname or "").lower()
    return any(host == suffix or host.endswith("." + suffix) for suffix in ESRI_HOST_SUFFIXES)


def safe_name(text: str, fallback: str = "layer") -> str:
    """A file-system-safe base name for the folder, geodatabase and feature class."""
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

    @staticmethod
    def _check(payload: Any) -> Dict[str, Any]:
        if isinstance(payload, dict) and "error" in payload:
            err = payload["error"] or {}
            details = "; ".join(str(d) for d in err.get("details") or [] if d)
            raise PortalError("{} (code {}){}".format(err.get("message", "error"), err.get("code", "?"),
                                                      ": " + details if details else ""))
        return payload

    def get_json(self, url: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self._check(self._transport(url, dict(params or {}, f="json", token=self.token)))

    def generate_token(self, username: str, password: str, minutes: int) -> Tuple[str, float]:
        """A token for the account from the portal's generateToken; returns (token, expiry in epoch seconds)."""
        if not self.portal_url.lower().startswith("https://"):
            raise PortalError("refusing to send the password over plain HTTP; use the https:// portal URL")
        payload = self._check(self._transport(self.portal_url + "/sharing/rest/generateToken", {
            "username": username, "password": password, "client": "referer", "referer": self.referer,
            "expiration": int(minutes), "f": "json"}))
        token = payload.get("token")
        if not token:
            raise PortalError("generateToken returned no token")
        expires = payload.get("expires")
        return token, (int(expires) / 1000.0 if expires else time.time() + minutes * 60)

    def whoami(self) -> str:
        """The signed-in username; fails when the token is not valid for this portal."""
        info = self.get_json(self.portal_url + "/sharing/rest/community/self")
        if not info.get("username"):
            raise PortalError("the token is not signed in to {}".format(self.portal_url))
        return info["username"]

    def search_feature_services(self, extra_query: Optional[str] = None, owners: Sequence[str] = (),
                                page_size: int = 100) -> Iterator[Dict[str, Any]]:
        """All Feature Service items the signed-in user can see (of the given owners, if any), sorted by title."""
        q = 'type:"Feature Service"'
        if owners:
            q += " AND ({})".format(" OR ".join('owner:"{}"'.format(o) for o in owners))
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
    layer_type: str = ""  # "Feature Layer" or "Table"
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
    """One Job per layer or table of a Feature Service item; group layers are left out."""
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
                        layer_type=layer.get("type") or "Feature Layer",
                        layer_url="{}/{}".format(base, lid), **info))
    for table in tables:
        lid = str(table.get("id", ""))
        jobs.append(Job(layer_id=lid, layer_name=table.get("name") or "table_" + lid,
                        layer_type=TABLE, layer_url="{}/{}".format(base, lid), **info))
    return jobs


def assign_filenames(jobs: List[Job], out_dir: str) -> None:
    """
    Give each job without one a unique geodatabase name, <item name>_<layer name>.gdb
    (or just the item name), and a path in a folder of its own (layer_path).
    """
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
        name, n = base + GDB, 2
        while name.lower() in taken:
            suffix = "_{}".format(n)
            name = base[:MAX_NAME - len(suffix)] + suffix + GDB
            n += 1
        taken.add(name.lower())
        j.filename = name
    for j in jobs:
        if j.filename and not j.path:
            j.path = layer_path(out_dir, j.filename)


GDB = ".gdb"


def layer_path(out_dir: str, filename: str) -> str:
    """
    Each layer in its own folder and file geodatabase, all named alike:
    <out_dir>/<name>/<name>.gdb/<name>. The feature class name may still
    change at export time if the geodatabase does not accept it.
    """
    name = os.path.splitext(filename)[0]
    return os.path.join(out_dir, name, name + GDB, name)


def in_gdb(path: str) -> bool:
    return os.path.splitext(os.path.dirname(path or ""))[1].lower() == GDB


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
    out_dir: str  # where the layers' folders go: the CSV's folder
    csv_path: str
    max_items: Optional[int] = None
    sleep_seconds: float = 0.0
    force: bool = False
    query_only: bool = False
    refresh: bool = False
    owners: Tuple[str, ...] = ()          # step 1: only these owners (empty: all)
    statuses: Tuple[str, ...] = ()        # step 2: only rows with these statuses (empty: all)
    item_ids: Tuple[str, ...] = ()        # step 2: only rows of these items (empty: all)
    exclude_owners: Tuple[str, ...] = ()  # step 1: never these owners


class Session:
    """
    The sign-in shared by the REST client and arcpy. Signed in with a username
    and password, it renews the token before it expires (keep_fresh).
    """

    def __init__(self, arcpy: Any, client: PortalClient, clock: Callable[[], float] = time.time) -> None:
        self.arcpy = arcpy
        self.client = client
        self.clock = clock
        self.expires = 0.0
        self._username: Optional[str] = None
        self._password: Optional[str] = None
        self._minutes = DEFAULT_GENERATED_TOKEN_MINUTES

    def with_token(self, token: str, expiry: Optional[str]) -> str:
        self.client.token = token
        self.expires = token_expiry_seconds(expiry, self.clock())
        user = self.client.whoami()
        self._sign_in_arcpy()
        return user

    def with_password(self, username: str, password: str, minutes: int = DEFAULT_GENERATED_TOKEN_MINUTES) -> str:
        self._username, self._password, self._minutes = username, password, minutes
        self._generate()
        user = self.client.whoami()
        self._sign_in_arcpy()
        return user

    def _generate(self) -> None:
        self.client.token, self.expires = self.client.generate_token(self._username or "", self._password or "",
                                                                     self._minutes)
        log.info("Got a token for %s, valid until %s", self._username,
                 _dt.datetime.fromtimestamp(self.expires).isoformat(timespec="minutes"))

    def arcpy_sign_in(self) -> Tuple[str, Dict[str, Any]]:
        """The arguments of arcpy.SignInToPortal for the current token (also used by the export worker)."""
        return self.client.portal_url, {"token": self.client.token, "token_referer": self.client.referer,
                                        "token_expiry": int(self.expires)}

    def _sign_in_arcpy(self) -> None:
        """Sign arcpy in with the token, so ExportFeatures can read secured layers."""
        log.info("Signing arcpy in to %s with the token (referer %s)", self.client.portal_url, self.client.referer)
        url, kwargs = self.arcpy_sign_in()
        self.arcpy.SignInToPortal(url, **kwargs)

    def keep_fresh(self) -> None:
        """Before each export: renew a generated token that is about to expire."""
        left = self.expires - self.clock()
        if self._username and left < RENEW_MARGIN_SECONDS:
            log.info("The token expires in %d min; renewing it", max(0, int(left // 60)))
            try:
                self._generate()
                self._sign_in_arcpy()
            except Exception as exc:
                raise PortalError("renewing the token failed: {}".format(arcpy_error(self.arcpy, exc)))
        elif not self._username and left < 0:
            log.warning("The token has expired; exports may fail. Run again with a new token.")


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
                 previous: Optional[List[Job]] = None) -> List[Job]:
    """
    Query the portal for feature layers and save them to the CSV, one row per
    layer. With `previous` (an earlier CSV, on --refresh), layers already DONE
    keep their status and file name.
    """
    log.info("Step 1: querying %s for feature layers%s", client.portal_url,
             " (at most {} items)".format(settings.max_items) if settings.max_items else "")
    if settings.owners:
        log.info("Only items owned by: %s", ", ".join(settings.owners))
    if settings.exclude_owners:
        log.info("Leaving out items owned by: %s", ", ".join(settings.exclude_owners))
    wanted = {o.lower() for o in settings.owners}
    unwanted = {o.lower() for o in settings.exclude_owners}
    jobs: List[Job] = []
    items = esri_owned = esri_served = other_owner = excluded_owner = 0
    for item in client.search_feature_services(query, settings.owners):
        item_owner = str(item.get("owner") or "").lower()
        if wanted and item_owner not in wanted:  # the portal search on owner is not always exact
            other_owner += 1
            continue
        if item_owner in unwanted:
            excluded_owner += 1
            log.debug("Left out (owner %s excluded): %s", item.get("owner"), item.get("title"))
            continue
        if is_esri_owner(item.get("owner")):
            esri_owned += 1
            log.debug("Left out (Esri owner %s): %s", item.get("owner"), item.get("title"))
            continue
        if is_esri_service(item.get("url")):
            esri_served += 1
            log.debug("Left out (served by Esri): %s %s", item.get("title"), item.get("url"))
            continue
        if settings.max_items and items >= settings.max_items:
            break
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
            j.filename = before.filename  # a re-export overwrites the same geodatabase
            if before.status == DONE:
                j.path = before.path  # keep where it was exported
            if before.status == DONE:
                j.status, j.feature_count = DONE, before.feature_count
                j.message, j.updated_at = before.message, before.updated_at
    assign_filenames(jobs, settings.out_dir)
    for n, j in enumerate(jobs, start=1):
        j.progress = "{}/{}".format(n, len(jobs))
    CsvFile(settings.csv_path).save(jobs)
    log.info("Step 1: %d layer(s) in %d item(s) saved to %s", len(jobs), items, settings.csv_path)
    if esri_owned or esri_served:
        log.info("Left out: %d item(s) owned by Esri accounts, %d served by Esri", esri_owned, esri_served)
    if excluded_owner:
        log.info("Left out: %d item(s) of the excluded owners", excluded_owner)
    if other_owner:
        log.debug("Left out: %d item(s) of other owners the search returned", other_owner)
    return jobs


# ---------------------------------------------------------------------------
# Steps 2-4: export from the CSV, saving each status in it
# ---------------------------------------------------------------------------

#: Statuses --status can select
SELECTABLE_STATUSES = (PENDING, EXPORTING, DONE, FAILED)


def next_layers(jobs: List[Job], force: bool, exists: Callable[[str], bool] = os.path.exists,
                statuses: Sequence[str] = (), item_ids: Sequence[str] = ()) -> Tuple[Dict[str, int], List[Job]]:
    """
    Step 4: decide from the CSV statuses which layers to export, and set those
    to PENDING. Returns the statuses as they were found, and the rows selected
    by --status / --item-id (all rows when neither is given). Of those:
      DONE, output exists           skipped (exported again with --force, or --status DONE)
      DONE, output missing          exported again
      PENDING                       exported
      EXPORTING                     exported again (the run was interrupted during it)
      FAILED                        retried
      SKIPPED                       left alone
    Rows not selected keep their status.
    """
    wanted_status = {x.upper() for x in statuses}
    wanted_items = {x.lower() for x in item_ids}
    found: Dict[str, int] = {}
    selected: List[Job] = []
    for j in jobs:
        j.status = (j.status or PENDING).upper()
        found[j.status] = found.get(j.status, 0) + 1
        if wanted_status and j.status not in wanted_status:
            continue
        if wanted_items and j.item_id.lower() not in wanted_items:
            continue
        selected.append(j)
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
        elif j.status == DONE and (force or DONE in wanted_status or not exists(j.path)):
            j.status, j.message = PENDING, "" if force or DONE in wanted_status else "export missing; exporting again"
        elif j.status not in (DONE, PENDING):
            j.status = PENDING  # an unknown status, e.g. edited by hand
    return found, selected


def export_to_gdb(arcpy: Any, layer_url: str, path: str, layer_type: str) -> Tuple[int, str]:
    """
    Export one layer to its own file geodatabase (created if missing), in its
    own folder. Returns the row count and the path of the feature class or
    table written.
    """
    gdb = os.path.dirname(path)
    folder = os.path.dirname(gdb)
    os.makedirs(folder, exist_ok=True)
    if not arcpy.Exists(gdb):
        arcpy.management.CreateFileGDB(folder, os.path.basename(gdb))
    name = arcpy.ValidateTableName(os.path.basename(path), gdb)  # e.g. a name starting with a digit
    out = os.path.join(gdb, name)
    if layer_type == TABLE:
        arcpy.conversion.ExportTable(layer_url, out)
    else:
        arcpy.conversion.ExportFeatures(layer_url, out)
    return int(arcpy.management.GetCount(out).getOutput(0)), out


def export_layer(arcpy: Any, job: Job) -> int:
    """Export one layer in this process (no time limit); updates job.path and returns the row count."""
    count, job.path = export_to_gdb(arcpy, job.layer_url, job.path, job.layer_type)
    return count


# ---------------------------------------------------------------------------
# --timeout: exports in a worker process that can be stopped
# ---------------------------------------------------------------------------

class ExportTimeout(RuntimeError):
    pass


def _worker_main(conn: Any, sign_in: Tuple[str, Dict[str, Any]]) -> None:
    """The worker process: import arcpy, sign in, then export the layers it is sent, one at a time."""
    try:
        import arcpy
        arcpy.env.overwriteOutput = True
        arcpy.SignInToPortal(sign_in[0], **sign_in[1])
        conn.send(("ready",))
    except BaseException as exc:  # noqa: BLE001 (reported to the main process)
        conn.send(("error", "the export process could not start: {}".format(exc)))
        return
    while True:
        try:
            msg = conn.recv()
        except (EOFError, OSError):
            return
        if msg[0] == "stop":
            return
        if msg[0] == "signin":  # a renewed token
            try:
                arcpy.SignInToPortal(msg[1], **msg[2])
            except Exception:  # noqa: BLE001 (the next export reports the problem)
                pass
            continue
        try:
            count, out = export_to_gdb(arcpy, msg[1], msg[2], msg[3])
            conn.send(("ok", count, out))
        except Exception as exc:  # noqa: BLE001
            conn.send(("error", arcpy_error(arcpy, exc)))


class ExportWorker:
    """
    Runs the exports in a separate process, so an export that takes longer
    than `timeout` seconds can be stopped. The process is started on first
    use (importing arcpy and signing in do not count towards the timeout) and
    started again after a timeout.
    """

    #: How long the worker may take to import arcpy and sign in
    START_SECONDS = 600

    def __init__(self, timeout: float, sign_in: Callable[[], Tuple[str, Dict[str, Any]]],
                 context: Any = None) -> None:
        self.timeout = timeout
        self.sign_in = sign_in
        self.ctx = context or multiprocessing.get_context()
        self.proc: Any = None
        self.conn: Any = None
        self.token: Optional[str] = None

    def _start(self) -> None:
        log.info("Starting an export process (timeout %g s per layer)", self.timeout)
        args = self.sign_in()
        self.conn, child = self.ctx.Pipe()
        self.proc = self.ctx.Process(target=_worker_main, args=(child, args), daemon=True)
        self.proc.start()
        child.close()
        self.token = args[1].get("token")
        if not self.conn.poll(self.START_SECONDS):
            self.stop()
            raise RuntimeError("the export process did not start within {} s".format(self.START_SECONDS))
        msg = self._recv()
        if msg[0] != "ready":
            self.stop()
            raise RuntimeError(msg[1])

    def _recv(self) -> Tuple[Any, ...]:
        try:
            return self.conn.recv()
        except (EOFError, OSError):
            self.stop()
            raise RuntimeError("the export process ended unexpectedly")

    def export(self, job: Job) -> int:
        if self.proc is None or not self.proc.is_alive():
            self._start()
        url, kwargs = self.sign_in()
        if kwargs.get("token") != self.token:  # the token was renewed
            self.conn.send(("signin", url, kwargs))
            self.token = kwargs.get("token")
        self.conn.send(("export", job.layer_url, job.path, job.layer_type))
        if not self.conn.poll(self.timeout):
            self.stop()
            raise ExportTimeout("Timed out after {:g} s (--timeout); the export was stopped and the run moved "
                                "on to the next layer".format(self.timeout))
        msg = self._recv()
        if msg[0] == "ok":
            job.path = msg[2]
            return int(msg[1])
        raise RuntimeError(msg[1])

    def stop(self) -> None:
        """Stop the worker at once (after a timeout or a failure)."""
        if self.proc is not None:
            self.proc.terminate()
            self.proc.join(10)
            if self.proc.is_alive():
                self.proc.kill()
                self.proc.join(10)
        if self.conn is not None:
            self.conn.close()
        self.proc = self.conn = None

    def close(self) -> None:
        """Let an idle worker finish, then make sure it has."""
        if self.proc is not None and self.proc.is_alive():
            try:
                self.conn.send(("stop",))
            except (OSError, ValueError):
                pass
            self.proc.join(10)
        self.stop()


def export_from_csv(arcpy: Any, settings: Settings, sleep: Callable[[float], None] = time.sleep,
                    before_export: Callable[[], None] = lambda: None,
                    export: Optional[Callable[[Job], int]] = None) -> Dict[str, int]:
    """Iterate through the CSV and export its layers one at a time, saving each status in the CSV."""
    jobs = read_csv(settings.csv_path)
    found, selected = next_layers(jobs, settings.force, arcpy.Exists, settings.statuses, settings.item_ids)
    todo = [j for j in selected if j.status == PENDING]
    for j in todo:  # a row from an older CSV that pointed at a shapefile
        if not in_gdb(j.path):
            j.filename = os.path.splitext(j.filename)[0] + GDB
            j.path = layer_path(settings.out_dir, j.filename)
    log.info("Step 2: %s has %d layer(s) (%s); %d to export", settings.csv_path, len(jobs),
             ", ".join("{} {}".format(n, s) for s, n in sorted(found.items())) or "empty", len(todo))
    selecting = bool(settings.statuses or settings.item_ids)
    if selecting:
        log.info("Selected %d of %d row(s)%s%s", len(selected), len(jobs),
                 "; status: " + ", ".join(settings.statuses) if settings.statuses else "",
                 "; item id: " + ", ".join(settings.item_ids) if settings.item_ids else "")
        missing = sorted({i.lower() for i in settings.item_ids} - {j.item_id.lower() for j in jobs})
        if missing:
            log.warning("Item id(s) not in the CSV: %s. Run with --refresh if they are new in the portal.",
                        ", ".join(missing))
    elif found.get(EXPORTING):
        log.info("The last run was interrupted; carrying on from the CSV")
    stuck = sum(1 for j in selected if j.status == FAILED)
    if stuck:
        log.warning("%d row(s) have no layer URL to export (their service could not be listed). "
                    "Run with --refresh to query the portal for them again.", stuck)

    out = CsvFile(settings.csv_path)
    out.save(jobs)
    if not todo and selecting:
        log.info("Nothing to export among the selected rows. Rows already DONE are exported again only "
                 "with --force or --status DONE.")
    elif not todo:
        log.info("Nothing to export. Use --refresh to query the portal for new layers, "
                 "or --force to export everything again.")
    for n, j in enumerate(todo, start=1):
        if n > 1 and settings.sleep_seconds > 0:  # throttle: pause between exports, not before the first
            log.info("Sleeping %g s before the next export", settings.sleep_seconds)
            sleep(settings.sleep_seconds)
        before_export()  # e.g. renew the token
        log.info("[%d/%d] %s / %s -> %s", n, len(todo), j.item_name, j.layer_name, j.filename)
        j.status, j.message, j.updated_at = EXPORTING, "", now_text()
        out.save(jobs)  # step 3: the status is in the CSV while the export runs
        try:
            j.feature_count = str(export(j) if export else export_layer(arcpy, j))
            j.status = DONE
        except ExportTimeout as exc:
            j.status, j.message = FAILED, str(exc)
            log.error("Export of %s: %s", j.layer_url, j.message)
        except Exception as exc:  # any failure is recorded; continue with the next layer
            j.status, j.message = FAILED, arcpy_error(arcpy, exc)[:1000]
            log.error("Export failed for %s: %s", j.layer_url, j.message)
        j.updated_at = now_text()
        out.save(jobs)  # step 3: save the result

    totals = totals_of(selected)  # the exit code reflects the selected rows only
    log.info("Done%s: %d DONE, %d FAILED, %d SKIPPED. Statuses: %s", " (selected rows)" if selecting else "",
             totals[DONE], totals[FAILED], totals[SKIPPED], settings.csv_path)
    return totals


def run(arcpy: Any, client: PortalClient, settings: Settings, query: Optional[str] = None,
        sleep: Callable[[float], None] = time.sleep,
        before_export: Callable[[], None] = lambda: None,
        export: Optional[Callable[[Job], int]] = None) -> Dict[str, int]:
    os.makedirs(settings.out_dir, exist_ok=True)
    os.makedirs(os.path.dirname(settings.csv_path) or ".", exist_ok=True)
    log.info("Reference CSV: %s (geodatabases go in %s)", settings.csv_path, settings.out_dir)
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
        if settings.owners or settings.exclude_owners or query or settings.max_items:
            log.warning("--owner, --exclude-owner, --query and --max-items only apply to step 1, which is "
                        "skipped because the CSV exists. Add --refresh to query the portal again with them.")
    else:
        query_portal(client, settings, query, previous=existing)

    if settings.query_only:
        log.info("--query-only: nothing exported")
        return totals_of(read_csv(settings.csv_path))
    return export_from_csv(arcpy, settings, sleep, before_export, export)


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


def _names(text: str) -> List[str]:
    names = [n.strip() for n in text.split(",") if n.strip()]
    if not names:
        raise argparse.ArgumentTypeError("no user name given")
    for n in names:
        if '"' in n or " " in n:
            raise argparse.ArgumentTypeError("not a user name: {!r}".format(n))
    return names


def _statuses(text: str) -> List[str]:
    names = [n.strip().upper() for n in text.split(",") if n.strip()]
    bad = [n for n in names if n not in SELECTABLE_STATUSES]
    if not names or bad:
        raise argparse.ArgumentTypeError("choose from {}".format(", ".join(SELECTABLE_STATUSES)))
    return names


def _unique(groups: Iterable[List[str]]) -> Tuple[str, ...]:
    seen: Dict[str, str] = {}
    for group in groups:
        for name in group:
            seen.setdefault(name.lower(), name)
    return tuple(seen.values())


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
        description="Export the feature layers of an ArcGIS Enterprise portal to file geodatabases.")
    p.add_argument("--portal-url", required=True, help="Portal URL, e.g. https://gis.example.com/portal")
    p.add_argument("--token", nargs="?", const="PROMPT",
                   help="Sign in with a portal token. Use --token alone to be prompted for it (keeps it out of "
                        "the shell history). Default: the PORTAL_TOKEN env var, else a prompt.")
    p.add_argument("--username",
                   help="Sign in with this account instead of a token, e.g. portaladmin (built-in portal "
                        "accounts only, not SAML or IWA). The script gets a token and renews it as needed.")
    p.add_argument("--password", help="Password for --username (default: the PORTAL_PASSWORD env var, else a prompt)")
    p.add_argument("--token-minutes", type=_positive_int, default=DEFAULT_GENERATED_TOKEN_MINUTES, metavar="MIN",
                   help="With --username: lifetime of each generated token (default: %(default)s)")
    p.add_argument("--token-referer", help="Referer the token was (or is) generated for (default: the portal URL)")
    p.add_argument("--token-expiry",
                   help="Token expiry: epoch seconds or milliseconds (as generateToken returns), or '+MIN' "
                        "minutes from now. Default: +{} (PORTAL_TOKEN_EXPIRY env var if set)".format(
                            DEFAULT_TOKEN_MINUTES))
    p.add_argument("--csv-file", "--csv", dest="csv", metavar="PATH",
                   help="Name and path of the reference CSV of layers and statuses, e.g. D:\\work\\layers.csv. "
                        "A name without a folder goes in the current folder. The folder is created if missing. "
                        "The geodatabases are saved in the same folder. Default: {} in the current folder".format(
                            DEFAULT_CSV))
    p.add_argument("--max-items", type=_positive_int, metavar="N",
                   help="Step 1: save at most N non-Esri feature layer items (default: all)")
    p.add_argument("--owner", dest="owners", action="append", type=_names, default=[], metavar="USER[,USER...]",
                   help="Step 1: only items owned by these users. Repeat it or separate names with commas, "
                        "e.g. --owner gis_admin,editor1 (default: every owner)")
    p.add_argument("--exclude-owner", dest="exclude_owners", action="append", type=_names, default=[],
                   metavar="USER[,USER...]",
                   help="Step 1: leave out items owned by these users. Repeat it or separate names with commas")
    p.add_argument("--query", help='Step 1: extra portal search terms, e.g. \'tags:"parcels"\'')
    p.add_argument("--timeout", type=_non_negative_seconds, default=0.0, metavar="SECONDS",
                   help="Step 2: longest time one layer's export may take. When it is exceeded the export is "
                        "stopped, the layer is marked FAILED and the run moves on to the next layer. "
                        "Default: 0, no limit")
    p.add_argument("--sleep", type=_non_negative_seconds, default=0.0, metavar="SECONDS",
                   help="Step 2: pause this many seconds between exports to throttle the run (default: 0)")
    p.add_argument("--status", dest="statuses", action="append", type=_statuses, default=[],
                   metavar="STATUS[,STATUS...]",
                   help="Step 2: export only the rows with these CSV statuses: {}. DONE exports those rows "
                        "again. Other rows are left as they are. Repeat it or separate with commas".format(
                            ", ".join(SELECTABLE_STATUSES)))
    p.add_argument("--item-id", dest="item_ids", action="append", type=_names, default=[], metavar="ID[,ID...]",
                   help="Step 2: export only the rows of these portal item ids. Combined with --status, a row "
                        "must match both. Repeat it or separate with commas")
    p.add_argument("--refresh", action="store_true",
                   help="Run step 1 again even though the CSV exists, to pick up new layers. "
                        "Layers already DONE stay done.")
    p.add_argument("--force", action="store_true", help="Export again the layers already exported")
    p.add_argument("--query-only", action="store_true", help="Run step 1 only: save the CSV, export nothing")
    p.add_argument("--no-verify-ssl", action="store_true",
                   help="Do not verify the portal's HTTPS certificate (self-signed certificates only)")
    p.add_argument("--log-file", metavar="PATH",
                   help="Log file that gets a copy of everything written to stdout and stderr; appended to on "
                        "every run. Default: the CSV's path with the extension .log")
    p.add_argument("-v", "--verbose", action="store_true", help="More detail on the console and in the log file")
    args = p.parse_args(argv)
    if args.username and args.token:
        p.error("use either --token or --username, not both")
    if args.password and not args.username:
        p.error("--password needs --username")
    args.owners = _unique(args.owners)
    args.exclude_owners = _unique(args.exclude_owners)
    args.statuses = _unique(args.statuses)
    args.item_ids = _unique(args.item_ids)
    both = {o.lower() for o in args.owners} & {o.lower() for o in args.exclude_owners}
    if both:
        p.error("an owner cannot be in both --owner and --exclude-owner: {}".format(", ".join(sorted(both))))
    return args


# ---------------------------------------------------------------------------
# Log file: a copy of stdout and stderr
# ---------------------------------------------------------------------------

#: Options whose value is a secret, left out of the command line written to the log
SECRET_OPTIONS = ("--token", "--password")


def redacted_command_line(argv: List[str]) -> str:
    out, hide_next = [], False
    for arg in argv:
        if hide_next and not arg.startswith("--"):
            out.append("***")
        elif "=" in arg and arg.split("=", 1)[0] in SECRET_OPTIONS:
            out.append(arg.split("=", 1)[0] + "=***")
        else:
            out.append(arg)
        hide_next = arg in SECRET_OPTIONS
    return " ".join(out)


class Tee(io.TextIOBase):
    """A text stream that writes to the console stream and to the log file."""

    def __init__(self, stream: Optional[TextIO], logfile: TextIO) -> None:
        self.stream = stream  # None under pythonw (no console)
        self.logfile = logfile

    def write(self, text: str) -> int:
        if self.stream is not None:
            try:
                self.stream.write(text)
            except UnicodeEncodeError:  # a console that cannot show some characters
                enc = getattr(self.stream, "encoding", None) or "ascii"
                self.stream.write(text.encode(enc, "replace").decode(enc))
        self.logfile.write(text)
        return len(text)

    def flush(self) -> None:
        if self.stream is not None:
            self.stream.flush()
        self.logfile.flush()

    def isatty(self) -> bool:
        return bool(self.stream is not None and self.stream.isatty())

    def fileno(self) -> int:
        if self.stream is None:
            raise io.UnsupportedOperation("no console")
        return self.stream.fileno()

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return getattr(self.stream, "encoding", None) or "utf-8"


@contextlib.contextmanager
def log_to_file(path: str, argv: List[str], verbose: bool) -> Iterator[None]:
    """
    Copy stdout and stderr to the log file (appended, so it keeps the history
    of every run) and send the script's log messages there too.
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8", errors="replace", buffering=1) as logfile:
        logfile.write("\n===== {} run started: {}\n".format(
            now_text(), redacted_command_line(["export_feature_layers.py"] + argv)))
        saved = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = Tee(saved[0], logfile), Tee(saved[1], logfile)
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.DEBUG if verbose else logging.INFO)
        log.propagate = False
        try:
            yield
        finally:
            log.removeHandler(handler)
            sys.stdout.flush()
            sys.stderr.flush()
            sys.stdout, sys.stderr = saved
            logfile.write("===== {} run ended\n".format(now_text()))


def main(argv: Optional[List[str]] = None, transport: Optional[Transport] = None,
         worker_context: Any = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parse_args(argv)
    csv_path = os.path.abspath(args.csv or DEFAULT_CSV)
    log_path = os.path.abspath(args.log_file or os.path.splitext(csv_path)[0] + ".log")
    with log_to_file(log_path, argv, args.verbose):
        log.info("Log file: %s", log_path)
        try:
            code = _main(args, csv_path, transport, worker_context)
        except KeyboardInterrupt:
            log.error("Interrupted. Run the same command again to carry on from the CSV.")
            code = 130
        except Exception:  # anything unexpected: keep the traceback in the log file
            log.exception("Unexpected error")
            code = 6
        log.info("Exit code %d", code)
        return code


def _main(args: argparse.Namespace, csv_path: str, transport: Optional[Transport],
          worker_context: Any = None) -> int:
    try:
        import arcpy  # ArcGIS Pro 3.2 Python
    except ImportError:
        log.error("arcpy is not available. Run this with ArcGIS Pro's Python (arcgispro-py3).")
        return 2
    arcpy.env.overwriteOutput = True  # re-exports replace earlier feature classes

    portal_url = args.portal_url.rstrip("/")
    client = PortalClient(portal_url, "", args.token_referer, verify_ssl=not args.no_verify_ssl,
                          transport=transport)
    session = Session(arcpy, client)
    try:
        if args.username:
            password = args.password or os.environ.get("PORTAL_PASSWORD") or getpass.getpass(
                "Password for {} on {}: ".format(args.username, portal_url))
            user = session.with_password(args.username, password, args.token_minutes)
        else:
            token = args.token or os.environ.get("PORTAL_TOKEN") or "PROMPT"
            if token == "PROMPT":
                token = getpass.getpass("Portal token for {}: ".format(portal_url))
            if not token.strip():
                log.error("No token given. Use --token (or PORTAL_TOKEN), or --username.")
                return 3
            user = session.with_token(token.strip(), args.token_expiry or os.environ.get("PORTAL_TOKEN_EXPIRY"))
        log.info("Signed in to %s as %s", portal_url, user)
    except Exception as exc:
        log.error("Sign-in failed: %s", arcpy_error(arcpy, exc))
        return 3

    settings = Settings(
        out_dir=os.path.dirname(csv_path),
        csv_path=csv_path,
        max_items=args.max_items, sleep_seconds=args.sleep, force=args.force,
        query_only=args.query_only, refresh=args.refresh,
        owners=args.owners, exclude_owners=args.exclude_owners,
        statuses=args.statuses, item_ids=args.item_ids,
    )
    try:
        worker = ExportWorker(args.timeout, session.arcpy_sign_in, worker_context) if args.timeout else None
        try:
            totals = run(arcpy, client, settings, args.query, before_export=session.keep_fresh,
                         export=worker.export if worker else None)
        finally:
            if worker:
                worker.close()
    except PortalError as exc:
        log.error("Portal request failed: %s. Run again to carry on from the CSV.", exc)
        return 4
    except CsvError as exc:
        log.error("%s. Fix or move the file, or pass --refresh to rebuild it from the portal.", exc)
        return 5
    return 1 if totals.get(FAILED) else 0


if __name__ == "__main__":
    sys.exit(main())
