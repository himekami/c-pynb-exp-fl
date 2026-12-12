"""Tests with a fake arcpy and a fake portal: python -m unittest discover -s tests"""
import contextlib
import csv
import io
import os
import sys
import multiprocessing
import tempfile
import time
import types
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import export_feature_layers as efl  # noqa: E402

PORTAL = "https://gis.example.com/portal"
SERVER = "https://gis.example.com/server/rest/services/Hosted"


class ExecuteError(Exception):
    pass


def make_fake_arcpy(counts, fail=(), delay=None, trace=None, signin_error=None):
    """
    `counts` maps a layer URL to its feature count; URLs in `fail` raise
    ExecuteError; `delay` maps URLs to seconds an export takes. `trace` is a
    file that gets a line per sign-in and export (visible across processes).
    """
    calls = []
    written = {}

    def note(*parts):
        if trace:
            with open(trace, "a") as fh:
                fh.write(" ".join(str(p) for p in parts) + "\n")

    def sign_in(*a, **k):
        if signin_error:
            raise ExecuteError(signin_error)
        calls.append(("signin", a, k))
        note("signin", os.getpid(), k.get("token"))

    def exporter(tool):
        def export(src, out):
            calls.append(("export", src, out, tool))
            note("export", os.getpid(), src)
            time.sleep((delay or {}).get(src, 0))
            assert os.path.isdir(os.path.dirname(out)) and out.endswith(".gdb" + os.sep + os.path.basename(out))
            if src in fail:
                raise ExecuteError("boom")
            with open(out, "w") as fh:  # stands in for the feature class
                fh.write(tool)
            written[out] = counts[src]
        return export

    def create_gdb(folder, name):
        calls.append(("gdb", folder, name))
        os.mkdir(os.path.join(folder, name))

    fake = types.ModuleType("arcpy")
    fake.conversion = SimpleNamespace(ExportFeatures=exporter("ExportFeatures"), ExportTable=exporter("ExportTable"))
    fake.management = SimpleNamespace(GetCount=lambda p: SimpleNamespace(getOutput=lambda i: str(written[p])),
                                      CreateFileGDB=create_gdb)
    fake.Exists = os.path.exists
    fake.ValidateTableName = lambda name, ws=None: ("T" + name) if name[:1].isdigit() else name
    fake.env = SimpleNamespace(overwriteOutput=False)
    fake.ExecuteError = ExecuteError
    fake.GetMessages = lambda severity=0: "ERROR 999999: Something unexpected caused the tool to fail."
    fake.SignInToPortal = sign_in
    fake.calls = calls
    return fake


def make_portal(items, services, page_size=2, bad_token=False, password="secret", token_life=7200):
    """A fake REST transport. `services` maps a service/layer URL to its JSON."""
    seen = []
    valid = {"tok"}
    clock = [1_800_000_000.0]  # the fake portal's "now", in epoch seconds

    def transport(url, fields):
        seen.append((url, dict(fields)))
        assert fields["f"] == "json"
        if url == PORTAL + "/sharing/rest/generateToken":
            assert fields["client"] == "referer" and fields["referer"] == PORTAL
            if fields["password"] != password:
                return {"error": {"code": 400, "message": "Unable to generate token.",
                                  "details": ["Invalid username or password."]}}
            token = "gen{}".format(len(valid))
            valid.add(token)
            return {"token": token, "expires": int((clock[0] + token_life) * 1000), "ssl": True}
        assert "password" not in fields, "the password only goes to generateToken"
        assert fields["token"] in valid, fields["token"]
        if bad_token:
            return {"error": {"code": 498, "message": "Invalid token.", "details": []}}
        if url == PORTAL + "/sharing/rest/community/self":
            return {"username": "admin"}
        if url == PORTAL + "/sharing/rest/search":
            start = int(fields["start"])
            page = items[start - 1:start - 1 + page_size]
            nxt = start + page_size if start - 1 + page_size < len(items) else -1
            return {"results": page, "nextStart": nxt, "total": len(items)}
        if url in services:
            return services[url]
        return {"error": {"code": 404, "message": "Service not found"}}

    transport.seen = seen
    transport.clock = clock
    return transport


ITEMS = [
    {"id": "a1", "title": "Parcels", "type": "Feature Service", "url": SERVER + "/Parcels/FeatureServer",
     "owner": "gis_admin", "created": 1700000000000, "modified": 1710000000000},
    {"id": "b2", "title": "Roads & Rails", "type": "Feature Service", "url": SERVER + "/Transport/FeatureServer"},
    {"id": "c3", "title": "A map", "type": "Web Map", "url": ""},  # filtered out: not a Feature Service
    {"id": "d4", "title": "Broken", "type": "Feature Service", "url": SERVER + "/Broken/FeatureServer"},
    {"id": "e5", "title": "Parcels", "type": "Feature Service", "url": SERVER + "/Parcels2/FeatureServer/3"},
]
SERVICES = {
    SERVER + "/Parcels/FeatureServer": {"layers": [{"id": 0, "name": "Parcels"}], "tables": []},
    SERVER + "/Transport/FeatureServer": {
        "layers": [{"id": 0, "name": "Roads"}, {"id": 1, "name": "Rails"},
                   {"id": 2, "name": "Group", "subLayerIds": [0, 1]}],
        "tables": [{"id": 5, "name": "Owners"}]},
    SERVER + "/Parcels2/FeatureServer/3": {"id": 3, "name": "Parcels", "type": "Feature Layer"},
}
COUNTS = {
    SERVER + "/Parcels/FeatureServer/0": 1200,
    SERVER + "/Transport/FeatureServer/0": 50,
    SERVER + "/Transport/FeatureServer/1": 7,
    SERVER + "/Transport/FeatureServer/5": 3,
    SERVER + "/Parcels2/FeatureServer/3": 3,
}


class HelperTests(unittest.TestCase):
    def test_safe_name(self):
        self.assertEqual(efl.safe_name("Roads & Rails / 2024"), "Roads_Rails_2024")
        self.assertEqual(efl.safe_name("مخطط"), "layer")
        self.assertEqual(len(efl.safe_name("x" * 200)), efl.MAX_NAME)

    def test_token_expiry_seconds(self):
        now = 1_700_000_000
        self.assertEqual(efl.token_expiry_seconds(None, now), now + 3600)
        self.assertEqual(efl.token_expiry_seconds("+30", now), now + 1800)
        self.assertEqual(efl.token_expiry_seconds(str((now + 99) * 1000), now), now + 99)
        with self.assertRaises(ValueError):
            efl.token_expiry_seconds(str(now - 1), now)

    def test_portal_error_is_raised(self):
        client = efl.PortalClient(PORTAL, "tok", transport=make_portal([], {}, bad_token=True))
        with self.assertRaisesRegex(efl.PortalError, "Invalid token"):
            client.whoami()

    def test_sleep_option_parsing(self):
        base = ["--portal-url", PORTAL]
        self.assertEqual(efl.parse_args(base).sleep, 0.0)
        self.assertEqual(efl.parse_args(base + ["--sleep", "1.5"]).sleep, 1.5)
        for bad in ("-1", "abc", "nan"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                efl.parse_args(base + ["--sleep", bad])


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "out")
        self.csv = os.path.join(self.out, "feature_layers.csv")

    def tearDown(self):
        self.tmp.cleanup()

    def fc(self, name):
        """Where a layer named `name` is exported: <out>/<name>/<name>.gdb/<name>"""
        return os.path.join(self.out, name, name + ".gdb", name)
        sys.modules.pop("arcpy", None)

    def main(self, fake, transport, *extra, auth=("--token", "tok")):
        sys.modules["arcpy"] = fake
        return efl.main(["--portal-url", PORTAL + "/", "--csv-file", self.csv] + list(auth) + list(extra),
                        transport=transport)

    def rows(self):
        with open(self.csv, newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            self.assertEqual(reader.fieldnames, efl.CSV_COLUMNS)
            return {(r["item_id"], r["layer_id"]): r for r in reader}

    def test_exports_every_layer_and_tracks_progress(self):
        fake = make_fake_arcpy(COUNTS, fail={SERVER + "/Transport/FeatureServer/1"})
        portal = make_portal(ITEMS, SERVICES)
        code = self.main(fake, portal)
        self.assertEqual(code, 1, "exit code 1 when any layer failed")

        signin = [c for c in fake.calls if c[0] == "signin"][0]
        self.assertEqual(signin[1], (PORTAL,))
        self.assertEqual(signin[2]["token"], "tok")
        self.assertEqual(signin[2]["token_referer"], PORTAL)

        rows = self.rows()
        self.assertEqual(len(rows), 6, "4 layers + 1 table + 1 unreadable service; group layer and web map left out")
        self.assertEqual(code, 1)

        parcels = rows[("a1", "0")]
        self.assertEqual(parcels["item_name"], "Parcels")
        self.assertEqual(parcels["item_url"], SERVER + "/Parcels/FeatureServer")
        self.assertEqual(parcels["owner"], "gis_admin")
        self.assertEqual(parcels["created"], efl.portal_time(1700000000000))
        self.assertRegex(parcels["modified"], r"^2024-03-\d\dT")
        self.assertEqual(parcels["status"], "DONE")
        self.assertEqual(parcels["layer_name"], "Parcels")
        self.assertEqual(parcels["filename"], "Parcels.gdb", "single-layer service named after the item")
        self.assertEqual(parcels["path"], self.fc("Parcels"))
        self.assertEqual(parcels["layer_type"], "Feature Layer")
        self.assertEqual(parcels["feature_count"], "1200")
        self.assertTrue(os.path.isfile(parcels["path"]))
        self.assertRegex(parcels["progress"], r"^\d+/6$")

        self.assertEqual(rows[("e5", "3")]["filename"], "Parcels_2.gdb", "duplicate names get a suffix")
        self.assertEqual(rows[("e5", "3")]["path"], self.fc("Parcels_2"))
        roads_path = rows[("b2", "0")]["path"]
        self.assertEqual(roads_path, self.fc("Roads_Rails_Roads"),
                         "each layer of a service gets its own folder")
        self.assertTrue(os.path.isfile(roads_path))
        self.assertFalse(os.path.exists(self.fc("Roads_Rails_Rails")), "the failed layer left no feature class")
        self.assertEqual(rows[("e5", "3")]["layer_url"], SERVER + "/Parcels2/FeatureServer/3")

        roads = rows[("b2", "0")]
        self.assertEqual((roads["status"], roads["filename"]), ("DONE", "Roads_Rails_Roads.gdb"))
        rails = rows[("b2", "1")]
        self.assertEqual(rails["status"], "FAILED")
        self.assertIn("999999", rails["message"])
        owners = rows[("b2", "5")]
        self.assertEqual((owners["status"], owners["layer_type"], owners["feature_count"]), ("DONE", "Table", "3"),
                         "tables are exported too")
        self.assertEqual(owners["path"], self.fc("Roads_Rails_Owners"))
        tools = {c[1]: c[3] for c in fake.calls if c[0] == "export"}
        self.assertEqual(tools[SERVER + "/Transport/FeatureServer/5"], "ExportTable")
        self.assertEqual(tools[SERVER + "/Transport/FeatureServer/0"], "ExportFeatures")
        gdbs = [c[2] for c in fake.calls if c[0] == "gdb"]
        self.assertEqual(len(gdbs), len(set(gdbs)), "one geodatabase per layer")
        broken = rows[("d4", "")]
        self.assertEqual(broken["status"], "FAILED")
        self.assertIn("Service not found", broken["message"])

        searches = [f for u, f in portal.seen if u.endswith("/sharing/rest/search")]
        self.assertEqual(len(searches), 3, "search is paged")
        self.assertEqual(searches[0]["q"], 'type:"Feature Service"')

    def test_rerun_resumes_and_keeps_filenames(self):
        fake = make_fake_arcpy(COUNTS, fail={SERVER + "/Transport/FeatureServer/1"})
        self.main(fake, make_portal(ITEMS, SERVICES))

        fake2 = make_fake_arcpy(COUNTS)
        code = self.main(fake2, make_portal(ITEMS, SERVICES))
        exported = [c[1] for c in fake2.calls if c[0] == "export"]
        self.assertEqual(exported, [SERVER + "/Transport/FeatureServer/1"], "only the failed layer runs again")
        self.assertEqual(self.rows()[("b2", "1")]["status"], "DONE")
        self.assertEqual(code, 1, "the unreadable service still counts as failed")

        os.remove(self.fc("Parcels"))
        fake3 = make_fake_arcpy(COUNTS)
        self.main(fake3, make_portal(ITEMS, SERVICES))
        self.assertEqual([c[2] for c in fake3.calls if c[0] == "export"], [self.fc("Parcels")],
                         "a DONE layer whose feature class is gone is exported again, to the same geodatabase")
        self.assertFalse([c for c in fake3.calls if c[0] == "gdb"], "the existing geodatabase is reused")

        fake4 = make_fake_arcpy(COUNTS)
        self.main(fake4, make_portal(ITEMS, SERVICES), "--force")
        self.assertEqual(len([c for c in fake4.calls if c[0] == "export"]), 5)

    def searched(self, portal):
        return any(u.endswith("/sharing/rest/search") for u, _ in portal.seen)

    def set_status(self, key, status):
        with open(self.csv, newline="", encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
        for r in rows:
            if (r["item_id"], r["layer_id"]) == key:
                r["status"] = status
        with open(self.csv, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.DictWriter(fh, fieldnames=efl.CSV_COLUMNS)
            w.writeheader()
            w.writerows(rows)

    def test_interrupted_run_resumes_from_the_csv_without_searching(self):
        self.main(make_fake_arcpy(COUNTS), make_portal(ITEMS, SERVICES), "--query-only")
        self.set_status(("a1", "0"), "DONE")
        os.makedirs(os.path.dirname(self.fc("Parcels")))
        open(self.fc("Parcels"), "w").close()
        self.set_status(("b2", "0"), "EXPORTING")  # the run was killed during this layer

        # the portal now has a new layer, which a resume does not look for
        items = ITEMS + [{"id": "f6", "title": "New", "type": "Feature Service", "url": SERVER + "/New/FeatureServer"}]
        services = dict(SERVICES, **{SERVER + "/New/FeatureServer": {"layers": [{"id": 0, "name": "New"}]}})
        counts = dict(COUNTS, **{SERVER + "/New/FeatureServer/0": 1})
        fake, portal = make_fake_arcpy(counts), make_portal(items, services)
        with self.assertLogs("export_feature_layers", "INFO") as logs:
            code = self.main(fake, portal)
        self.assertFalse(self.searched(portal), "a resume reads the CSV instead of searching the portal")
        self.assertTrue(any("interrupted" in m for m in logs.output))
        exported = [c[1] for c in fake.calls if c[0] == "export"]
        self.assertEqual(exported, [SERVER + "/Transport/FeatureServer/0", SERVER + "/Transport/FeatureServer/1",
                                    SERVER + "/Transport/FeatureServer/5", SERVER + "/Parcels2/FeatureServer/3"], "DONE is skipped, the rest run in CSV order")
        rows = self.rows()
        self.assertEqual(rows[("b2", "0")]["status"], "DONE")
        self.assertNotIn(("f6", "0"), rows)
        self.assertEqual(code, 1, "the unreadable service can only be retried with --refresh")

        fake2, portal2 = make_fake_arcpy(counts), make_portal(items, services)
        self.main(fake2, portal2, "--refresh")
        self.assertTrue(self.searched(portal2))
        self.assertEqual([c[1] for c in fake2.calls if c[0] == "export"], [SERVER + "/New/FeatureServer/0"],
                         "--refresh adds new layers and keeps DONE ones done")

    def test_finished_csv_exports_nothing(self):
        self.main(make_fake_arcpy(COUNTS), make_portal(ITEMS[:2], SERVICES))
        fake, portal = make_fake_arcpy(COUNTS), make_portal(ITEMS[:2], SERVICES)
        self.assertEqual(self.main(fake, portal), 0)
        self.assertFalse([c for c in fake.calls if c[0] == "export"])
        self.assertFalse(self.searched(portal))

    def test_unreadable_csv(self):
        os.makedirs(self.out)
        with open(self.csv, "w") as fh:
            fh.write("a,b\n1,2\n")
        fake = make_fake_arcpy(COUNTS)
        self.assertEqual(self.main(fake, make_portal(ITEMS, SERVICES)), 5)
        self.assertFalse([c for c in fake.calls if c[0] == "export"])
        self.assertEqual(self.main(make_fake_arcpy(COUNTS), make_portal(ITEMS, SERVICES), "--refresh"), 1)
        self.assertEqual(len(self.rows()), 6, "--refresh rebuilt the CSV")

    def test_query_only_exports_nothing(self):
        fake = make_fake_arcpy(COUNTS)
        code = self.main(fake, make_portal(ITEMS, SERVICES), "--query-only", "--query", "tags:x")
        self.assertEqual(code, 1)  # the unreadable service
        self.assertFalse([c for c in fake.calls if c[0] == "export"])
        self.assertEqual({r["status"] for r in self.rows().values()}, {"PENDING", "FAILED"})

    def test_csv_file_name_and_path(self):
        custom = os.path.join(self.tmp.name, "lists", "2026", "my_layers.csv")  # folder does not exist yet
        fake = make_fake_arcpy(COUNTS)
        self.main(fake, make_portal(ITEMS[:2], SERVICES), "--csv-file", custom)
        self.assertTrue(os.path.isfile(custom))
        self.assertTrue(os.path.isfile(os.path.join(os.path.dirname(custom), "Parcels", "Parcels.gdb", "Parcels")),
                        "the geodatabases go in the CSV's folder")
        self.assertFalse(os.path.exists(self.csv), "the default CSV is not made")
        with open(custom, newline="", encoding="utf-8-sig") as fh:
            self.assertEqual({r["status"] for r in csv.DictReader(fh)}, {"DONE"})

        portal = make_portal(ITEMS[:2], SERVICES)
        fake2 = make_fake_arcpy(COUNTS)
        self.assertEqual(self.main(fake2, portal, "--csv", custom), 0, "--csv still works")
        self.assertFalse([c for c in fake2.calls if c[0] == "export"], "the same CSV is used to skip done layers")
        self.assertEqual(efl.parse_args(["--portal-url", PORTAL, "--csv-file", "a.csv"]).csv,
                         "a.csv")

    def test_esri_items_and_layers_are_left_out(self):
        esri = [
            {"id": "x1", "title": "World Boundaries", "type": "Feature Service", "owner": "esri_boundaries",
             "url": SERVER + "/Bounds/FeatureServer"},
            {"id": "x2", "title": "Esri item", "type": "Feature Service", "owner": "Esri",
             "url": SERVER + "/E/FeatureServer"},
            {"id": "x3", "title": "Living Atlas layer", "type": "Feature Service", "owner": "gis_admin",
             "url": "https://services.arcgis.com/P3ePLMYs2RVChkJx/arcgis/rest/services/USA/FeatureServer"},
            {"id": "x4", "title": "Esri basemap layer", "type": "Feature Service", "owner": "gis_admin",
             "url": "https://sampleserver6.arcgisonline.com/arcgis/rest/services/X/FeatureServer"},
            {"id": "x5", "title": "Partner data", "type": "Feature Service", "owner": "esridata_viewer",
             "url": SERVER + "/Partner/FeatureServer"},  # not an Esri account: kept
        ]
        services = dict(SERVICES, **{SERVER + "/Partner/FeatureServer": {"layers": [{"id": 0, "name": "P"}]}})
        portal = make_portal(esri + ITEMS, services)
        with self.assertLogs("export_feature_layers", "INFO") as logs:
            self.main(make_fake_arcpy(COUNTS), portal, "--query-only", "--max-items", "3")
        self.assertEqual({k[0] for k in self.rows()}, {"a1", "b2", "x5"},
                         "--max-items counts the non-Esri items only")
        self.assertTrue(any("2 item(s) owned by Esri accounts, 2 served by Esri" in m for m in logs.output))
        listed = {u for u, _ in portal.seen}
        self.assertNotIn(SERVER + "/Bounds/FeatureServer", listed, "Esri items are not even opened")

    def test_esri_checks(self):
        self.assertTrue(efl.is_esri_owner("esri_livingatlas"))
        self.assertTrue(efl.is_esri_owner("ESRI"))
        self.assertFalse(efl.is_esri_owner("esrimalaysia_admin"))
        self.assertFalse(efl.is_esri_owner(None))
        self.assertTrue(efl.is_esri_service("https://services1.arcgis.com/abc/arcgis/rest/services/x/FeatureServer"))
        self.assertTrue(efl.is_esri_service("https://utility.arcgisonline.com/x"))
        self.assertFalse(efl.is_esri_service("https://gis.notarcgis.com/server/rest/services/x/FeatureServer"))
        self.assertFalse(efl.is_esri_service(SERVER))

    def test_username_password_sign_in(self):
        fake, portal = make_fake_arcpy(COUNTS), make_portal(ITEMS[:2], SERVICES)
        os.environ["PORTAL_PASSWORD"] = "secret"
        try:
            code = self.main(fake, portal, auth=("--username", "portaladmin", "--token-minutes", "30"))
        finally:
            del os.environ["PORTAL_PASSWORD"]
        self.assertEqual(code, 0)
        gen = [f for u, f in portal.seen if u.endswith("/generateToken")]
        self.assertEqual(len(gen), 1)
        self.assertEqual((gen[0]["username"], gen[0]["expiration"]), ("portaladmin", 30))
        signin = [c for c in fake.calls if c[0] == "signin"][0]
        self.assertEqual(signin[2]["token"], "gen1", "arcpy uses the generated token")
        self.assertEqual(signin[2]["token_expiry"], 1_800_000_000 + 7200)

    def test_wrong_password_stops_before_any_work(self):
        fake = make_fake_arcpy(COUNTS)
        with self.assertLogs("export_feature_layers", "ERROR") as logs:
            code = self.main(fake, make_portal(ITEMS, SERVICES), auth=("--username", "portaladmin", "--password", "x"))
        self.assertEqual(code, 3)
        self.assertEqual(fake.calls, [])
        self.assertTrue(any("Invalid username or password" in m for m in logs.output))
        self.assertFalse(any("x" == m.split()[-1] for m in logs.output))

    def test_generated_token_is_renewed_before_it_expires(self):
        portal = make_portal(ITEMS[:2], SERVICES, token_life=3600)
        fake = make_fake_arcpy(COUNTS)
        now = [portal.clock[0]]
        client = efl.PortalClient(PORTAL, "", transport=portal)
        session = efl.Session(fake, client, clock=lambda: now[0])
        session.with_password("portaladmin", "secret")
        session.keep_fresh()
        self.assertEqual(client.token, "gen1", "plenty of time left: no renewal")
        now[0] += 3600 - 5 * 60  # 5 minutes left
        session.keep_fresh()
        self.assertEqual(client.token, "gen2")
        self.assertEqual([c[2]["token"] for c in fake.calls if c[0] == "signin"], ["gen1", "gen2"],
                         "arcpy is signed in again with the new token")

    def test_token_and_username_together_are_refused(self):
        for args in (["--token", "t", "--username", "u"], ["--password", "p"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                efl.parse_args(["--portal-url", PORTAL] + args)

    def test_password_needs_https(self):
        client = efl.PortalClient("http://gis.example.com/portal", "", transport=make_portal([], {}))
        with self.assertRaisesRegex(efl.PortalError, "HTTP"):
            client.generate_token("portaladmin", "secret", 60)

    def test_feature_class_name_the_geodatabase_refuses_is_fixed(self):
        items = [{"id": "n1", "title": "2024 Floods", "type": "Feature Service", "url": SERVER + "/F/FeatureServer"}]
        services = {SERVER + "/F/FeatureServer": {"layers": [{"id": 0, "name": "2024 Floods"}]}}
        fake = make_fake_arcpy({SERVER + "/F/FeatureServer/0": 9})
        self.assertEqual(self.main(fake, make_portal(items, services)), 0)
        row = self.rows()[("n1", "0")]
        self.assertEqual(row["path"], os.path.join(self.out, "2024_Floods", "2024_Floods.gdb", "T2024_Floods"),
                         "the CSV records the name the geodatabase accepted")
        fake2 = make_fake_arcpy({SERVER + "/F/FeatureServer/0": 9})
        self.main(fake2, make_portal(items, services))
        self.assertFalse([c for c in fake2.calls if c[0] == "export"], "and finds it there on the next run")

    def test_older_shapefile_rows_are_moved_to_geodatabases(self):
        self.main(make_fake_arcpy(COUNTS), make_portal(ITEMS[:1], SERVICES), "--query-only")
        with open(self.csv, newline="", encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
        rows[0].update(filename="Parcels.shp", path=os.path.join(self.out, "Parcels.shp"))
        del rows[0]["layer_type"]  # an older CSV had no such column
        with open(self.csv, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        fake = make_fake_arcpy(COUNTS)
        self.assertEqual(self.main(fake, make_portal(ITEMS[:1], SERVICES)), 0)
        row = self.rows()[("a1", "0")]
        self.assertEqual((row["filename"], row["path"]), ("Parcels.gdb", self.fc("Parcels")))
        self.assertEqual([c[3] for c in fake.calls if c[0] == "export"], ["ExportFeatures"])

    def read_log(self, path=None):
        with open(path or os.path.join(self.out, "feature_layers.log"), encoding="utf-8") as fh:
            return fh.read()

    def test_log_file_gets_stdout_and_stderr(self):
        fake = make_fake_arcpy(COUNTS, fail={SERVER + "/Transport/FeatureServer/1"})
        fake.conversion.ExportFeatures = (lambda orig: lambda src, out: (print("arcpy says hello"), orig(src, out)))(
            fake.conversion.ExportFeatures)
        before = sys.stdout, sys.stderr
        with contextlib.redirect_stderr(io.StringIO()) as console:
            code = self.main(fake, make_portal(ITEMS, SERVICES), "--sleep", "0")
        self.assertEqual((sys.stdout, sys.stderr), before, "stdout and stderr are restored")
        self.assertEqual(code, 1)
        text = self.read_log()
        self.assertIn("run started: export_feature_layers.py --portal-url", text)
        self.assertIn("--token ***", text, "the token is not written")
        self.assertNotIn("tok ", text.replace("--token ***", ""))
        self.assertIn("Signed in to https://gis.example.com/portal as admin", text)
        self.assertIn("ERROR Export failed for " + SERVER + "/Transport/FeatureServer/1", text)
        self.assertIn("arcpy says hello", text, "stdout is captured too")
        self.assertIn("Exit code 1", text)
        self.assertIn("run ended", text)
        self.assertIn("Export failed", console.getvalue(), "messages still show on the console")

        self.main(make_fake_arcpy(COUNTS), make_portal(ITEMS, SERVICES))
        self.assertEqual(self.read_log().count("run started"), 2, "later runs append")

    def test_log_file_option_and_password_redaction(self):
        custom = os.path.join(self.tmp.name, "logs", "export.log")
        os.environ["PORTAL_PASSWORD"] = "secret"
        try:
            self.main(make_fake_arcpy(COUNTS), make_portal(ITEMS[:1], SERVICES), "--log-file", custom,
                      auth=("--username", "portaladmin", "--password=secret"))
        finally:
            del os.environ["PORTAL_PASSWORD"]
        text = self.read_log(custom)
        self.assertIn("--password=***", text)
        self.assertNotIn("secret", text)
        self.assertNotIn("gen1", text, "generated tokens are not written either")
        self.assertFalse(os.path.exists(os.path.join(self.out, "feature_layers.log")))

    def test_unexpected_error_is_logged_with_its_traceback(self):
        fake = make_fake_arcpy(COUNTS)
        fake.SignInToPortal = None  # not callable: a bug-like failure outside the expected paths
        with contextlib.redirect_stderr(io.StringIO()):
            code = self.main(fake, make_portal(ITEMS, SERVICES), "--query-only")
        self.assertEqual(code, 3, "sign-in problems are still reported as sign-in failures")
        fake2 = make_fake_arcpy(COUNTS)
        fake2.management.GetCount = None
        with contextlib.redirect_stderr(io.StringIO()):
            code = self.main(fake2, make_portal(ITEMS[:1], SERVICES))
        self.assertEqual(code, 1, "an export error is recorded on the row, not fatal")
        self.assertIn("not callable", self.rows()[("a1", "0")]["message"])

        def boom(*a, **k):
            raise RuntimeError("disk on fire")
        with contextlib.redirect_stderr(io.StringIO()):
            sys.modules["arcpy"] = make_fake_arcpy(COUNTS)
            orig, efl.read_csv = efl.read_csv, boom
            try:
                code = efl.main(["--portal-url", PORTAL, "--csv-file", self.csv, "--token", "tok"],
                                transport=make_portal(ITEMS, SERVICES))
            finally:
                efl.read_csv = orig
        self.assertEqual(code, 6)
        text = self.read_log()
        self.assertIn("Unexpected error", text)
        self.assertIn("Traceback", text)
        self.assertIn("RuntimeError: disk on fire", text)

    def test_max_items_limits_the_query(self):
        portal = make_portal(ITEMS, SERVICES)
        self.main(make_fake_arcpy(COUNTS), portal, "--query-only", "--max-items", "2")
        self.assertEqual({k[0] for k in self.rows()}, {"a1", "b2"})
        for bad in ("0", "x"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                efl.parse_args(["--portal-url", PORTAL, "--max-items", bad])

    def test_search_filters(self):
        portal = make_portal(ITEMS, SERVICES)
        self.main(make_fake_arcpy(COUNTS), portal, "--query-only", "--owner", "gis", "--query", 'tags:"x"')
        q = [f for u, f in portal.seen if u.endswith("/search")][0]["q"]
        self.assertEqual(q, 'type:"Feature Service" AND (owner:"gis") AND (tags:"x")')

    def owned_items(self):
        owners = {"a1": "gis_admin", "b2": "Editor1", "d4": "editor2", "e5": "gis_admin_old"}
        return [dict(i, owner=owners.get(i["id"], "")) for i in ITEMS]

    def test_owner_filter(self):
        portal = make_portal(self.owned_items(), SERVICES)
        with self.assertLogs("export_feature_layers", "INFO"):
            self.main(make_fake_arcpy(COUNTS), portal, "--query-only",
                      "--owner", "gis_admin,editor1", "--owner", "GIS_ADMIN")
        q = [f for u, f in portal.seen if u.endswith("/search")][0]["q"]
        self.assertEqual(q, 'type:"Feature Service" AND (owner:"gis_admin" OR owner:"editor1")',
                         "several owners, duplicates dropped")
        self.assertEqual({k[0] for k in self.rows()}, {"a1", "b2"},
                         "exact owner names only (case ignored): gis_admin_old is not gis_admin")

    def test_exclude_owner(self):
        with self.assertLogs("export_feature_layers", "INFO") as logs:
            self.main(make_fake_arcpy(COUNTS), make_portal(self.owned_items(), SERVICES), "--query-only",
                      "--exclude-owner", "editor1", "--exclude-owner", "Editor2")
        self.assertEqual({k[0] for k in self.rows()}, {"a1", "e5"})
        self.assertTrue(any("2 item(s) of the excluded owners" in m for m in logs.output))

    def test_owner_options_warn_when_step_1_is_skipped(self):
        self.main(make_fake_arcpy(COUNTS), make_portal(self.owned_items(), SERVICES), "--query-only")
        portal = make_portal(self.owned_items(), SERVICES)
        with self.assertLogs("export_feature_layers", "WARNING") as logs:
            self.main(make_fake_arcpy(COUNTS), portal, "--query-only", "--owner", "gis_admin")
        self.assertTrue(any("Add --refresh" in m for m in logs.output))
        self.assertFalse(self.searched(portal))
        self.main(make_fake_arcpy(COUNTS), make_portal(self.owned_items(), SERVICES), "--query-only",
                  "--owner", "gis_admin", "--refresh")
        self.assertEqual({k[0] for k in self.rows()}, {"a1"}, "--refresh applies the owner filter")

    def first_run(self):
        """a1 DONE, b2/0 DONE, b2/1 FAILED, b2/5 DONE (table), d4 FAILED (no layer URL), e5 DONE"""
        self.main(make_fake_arcpy(COUNTS, fail={SERVER + "/Transport/FeatureServer/1"}), make_portal(ITEMS, SERVICES))

    def exported(self, *extra):
        fake = make_fake_arcpy(COUNTS)
        with self.assertLogs("export_feature_layers", "INFO") as logs:
            code = self.main(fake, make_portal(ITEMS, SERVICES), *extra)
        return code, [c[1] for c in fake.calls if c[0] == "export"], logs.output

    def test_select_by_status(self):
        self.first_run()
        code, urls, _ = self.exported("--status", "failed")
        self.assertEqual(urls, [SERVER + "/Transport/FeatureServer/1"])
        self.assertEqual(code, 1, "d4 is selected too and still cannot be exported")
        self.assertEqual(self.rows()[("b2", "1")]["status"], "DONE")

        code, urls, _ = self.exported("--status", "DONE", "--item-id", "e5")
        self.assertEqual(urls, [SERVER + "/Parcels2/FeatureServer/3"], "--status DONE exports done rows again")
        self.assertEqual(code, 0, "the exit code covers the selected rows only")

    def test_select_by_item_id(self):
        self.first_run()
        self.set_status(("e5", "3"), "EXPORTING")
        code, urls, logs = self.exported("--item-id", "B2,zz9")
        self.assertEqual(urls, [SERVER + "/Transport/FeatureServer/1"], "done layers of the item are skipped")
        self.assertEqual(code, 0)
        self.assertEqual(self.rows()[("e5", "3")]["status"], "EXPORTING", "rows not selected are left as they are")
        self.assertTrue(any("not in the CSV: zz9" in m for m in logs))

        code, urls, _ = self.exported("--item-id", "a1", "--item-id", "e5", "--force")
        self.assertEqual(urls, [SERVER + "/Parcels/FeatureServer/0", SERVER + "/Parcels2/FeatureServer/3"])

    def test_status_and_item_id_must_both_match(self):
        self.first_run()
        code, urls, logs = self.exported("--status", "FAILED", "--item-id", "a1")
        self.assertEqual((code, urls), (0, []))
        self.assertTrue(any("Selected 0 of 6" in m for m in logs))
        self.assertTrue(any("Nothing to export among the selected rows" in m for m in logs))

    def test_status_option_parsing(self):
        args = efl.parse_args(["--portal-url", PORTAL, "--status", "failed,Pending", "--status", "FAILED",
                               "--item-id", "abc"])
        self.assertEqual((args.statuses, args.item_ids), (("FAILED", "PENDING"), ("abc",)))
        for bad in (["--status", "SKIPPED"], ["--status", "nope"], ["--status", ","]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                efl.parse_args(["--portal-url", PORTAL] + bad)

    # --timeout: exports run in a worker process (forked here, so it shares the fake arcpy)

    def test_timeout_stops_a_slow_layer_and_moves_on(self):
        trace = os.path.join(self.tmp.name, "trace.txt")
        slow = SERVER + "/Transport/FeatureServer/0"
        fake = make_fake_arcpy(COUNTS, delay={slow: 30}, fail={SERVER + "/Transport/FeatureServer/1"}, trace=trace)
        sys.modules["arcpy"] = fake
        started = time.time()
        with contextlib.redirect_stderr(io.StringIO()):
            code = efl.main(["--portal-url", PORTAL, "--csv-file", self.csv, "--token", "tok", "--timeout", "1"],
                            transport=make_portal(ITEMS, SERVICES), worker_context=multiprocessing.get_context("fork"))
        self.assertLess(time.time() - started, 20, "the slow export was not waited for")
        self.assertEqual(code, 1)
        rows = self.rows()
        self.assertEqual(rows[("b2", "0")]["status"], "FAILED")
        self.assertIn("Timed out after 1 s", rows[("b2", "0")]["message"])
        self.assertEqual(rows[("b2", "1")]["status"], "FAILED")
        self.assertIn("999999", rows[("b2", "1")]["message"], "export errors come back from the worker")
        for key in (("a1", "0"), ("b2", "5"), ("e5", "3")):
            self.assertEqual(rows[key]["status"], "DONE", key)
        self.assertEqual(rows[("a1", "0")]["feature_count"], "1200")
        self.assertTrue(os.path.isfile(self.fc("Parcels")))

        with open(trace) as fh:
            lines = [l.split() for l in fh]
        parent = os.getpid()
        workers = []
        for kind, pid, _ in lines:
            if kind == "export":
                self.assertNotEqual(int(pid), parent, "exports run in the worker")
                if pid not in workers:
                    workers.append(pid)
        self.assertEqual(len(workers), 2, "a new worker took over after the timeout")
        self.assertIn(["signin", workers[1], "tok"], lines, "the new worker signed in too")
        self.assertIn("Timed out", self.read_log())

    def test_worker_signs_in_again_after_a_token_renewal(self):
        trace = os.path.join(self.tmp.name, "trace.txt")
        sys.modules["arcpy"] = make_fake_arcpy(COUNTS, trace=trace)
        token = ["gen1"]
        worker = efl.ExportWorker(5, lambda: (PORTAL, {"token": token[0], "token_referer": PORTAL,
                                                       "token_expiry": 1}),
                                  multiprocessing.get_context("fork"))
        try:
            os.makedirs(self.out)
            job = efl.Job(layer_url=SERVER + "/Parcels/FeatureServer/0", path=self.fc("Parcels"))
            self.assertEqual(worker.export(job), 1200)
            token[0] = "gen2"
            job2 = efl.Job(layer_url=SERVER + "/Parcels2/FeatureServer/3", path=self.fc("P2"))
            self.assertEqual(worker.export(job2), 3)
        finally:
            worker.close()
        with open(trace) as fh:
            signins = [l.split()[2] for l in fh if l.startswith("signin")]
        self.assertEqual(signins, ["gen1", "gen2"])

    def test_worker_that_cannot_sign_in_fails_the_layer(self):
        sys.modules["arcpy"] = make_fake_arcpy(COUNTS, signin_error="bad token")
        worker = efl.ExportWorker(5, lambda: (PORTAL, {"token": "t"}), multiprocessing.get_context("fork"))
        try:
            with self.assertRaisesRegex(RuntimeError, "could not start: bad token"):
                worker.export(efl.Job(layer_url=SERVER + "/Parcels/FeatureServer/0", path=self.fc("Parcels")))
        finally:
            worker.close()

    def test_timeout_option_parsing(self):
        self.assertEqual(efl.parse_args(["--portal-url", PORTAL]).timeout, 0)
        self.assertEqual(efl.parse_args(["--portal-url", PORTAL, "--timeout", "900"]).timeout, 900)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            efl.parse_args(["--portal-url", PORTAL, "--timeout", "-5"])

    def test_owner_option_parsing(self):
        args = efl.parse_args(["--portal-url", PORTAL, "--owner", " a , b", "--exclude-owner", "c"])
        self.assertEqual((args.owners, args.exclude_owners), (("a", "b"), ("c",)))
        self.assertEqual(efl.parse_args(["--portal-url", PORTAL]).owners, ())
        for bad in (["--owner", ","], ["--owner", 'a"b'], ["--owner", "a", "--exclude-owner", "A"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                efl.parse_args(["--portal-url", PORTAL] + bad)

    def test_sleep_between_exports_only(self):
        fake = make_fake_arcpy(COUNTS)
        sys.modules["arcpy"] = fake
        client = efl.PortalClient(PORTAL, "tok", transport=make_portal(ITEMS, SERVICES))
        pauses = []
        efl.run(fake, client, efl.Settings(self.out, self.csv, sleep_seconds=2), sleep=pauses.append)
        self.assertEqual(pauses, [2, 2, 2, 2], "5 exports -> 4 pauses")

    def test_bad_token_stops_before_any_work(self):
        fake = make_fake_arcpy(COUNTS)
        code = self.main(fake, make_portal(ITEMS, SERVICES, bad_token=True))
        self.assertEqual(code, 3)
        self.assertEqual(fake.calls, [])
        self.assertFalse(os.path.exists(self.csv))

    def test_token_from_environment(self):
        fake = make_fake_arcpy(COUNTS)
        sys.modules["arcpy"] = fake
        os.environ["PORTAL_TOKEN"] = "tok"
        try:
            code = efl.main(["--portal-url", PORTAL, "--csv-file", self.csv, "--query-only"],
                            transport=make_portal(ITEMS, SERVICES))
        finally:
            del os.environ["PORTAL_TOKEN"]
        self.assertEqual(code, 1)
        self.assertEqual(fake.calls[0][2]["token"], "tok")


if __name__ == "__main__":
    unittest.main()
