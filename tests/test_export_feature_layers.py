"""Tests with a fake arcpy and a fake portal: python -m unittest discover -s tests"""
import contextlib
import csv
import io
import os
import sys
import tempfile
import types
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import export_feature_layers as efl  # noqa: E402

PORTAL = "https://gis.example.com/portal"
SERVER = "https://gis.example.com/server/rest/services/Hosted"


class ExecuteError(Exception):
    pass


def make_fake_arcpy(counts, fail=()):
    """`counts` maps a layer URL to its feature count; URLs in `fail` raise ExecuteError."""
    calls = []
    written = {}

    def export_features(src, out):
        calls.append(("export", src, out))
        if src in fail:
            raise ExecuteError("boom")
        with open(out, "w") as fh:
            fh.write("shp")
        written[out] = counts[src]

    fake = types.ModuleType("arcpy")
    fake.conversion = SimpleNamespace(ExportFeatures=export_features)
    fake.management = SimpleNamespace(GetCount=lambda p: SimpleNamespace(getOutput=lambda i: str(written[p])))
    fake.env = SimpleNamespace(overwriteOutput=False)
    fake.ExecuteError = ExecuteError
    fake.GetMessages = lambda severity=0: "ERROR 999999: Something unexpected caused the tool to fail."
    fake.SignInToPortal = lambda *a, **k: calls.append(("signin", a, k))
    fake.calls = calls
    return fake


def make_portal(items, services, page_size=2, bad_token=False):
    """A fake REST transport. `services` maps a service/layer URL to its JSON."""
    seen = []

    def transport(url, fields):
        seen.append((url, dict(fields)))
        assert fields["f"] == "json" and fields["token"] == "tok"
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
    return transport


ITEMS = [
    {"id": "a1", "title": "Parcels", "type": "Feature Service", "url": SERVER + "/Parcels/FeatureServer"},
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
        base = ["--portal-url", PORTAL, "--out-dir", "x"]
        self.assertEqual(efl.parse_args(base).sleep, 0.0)
        self.assertEqual(efl.parse_args(base + ["--sleep", "1.5"]).sleep, 1.5)
        for bad in ("-1", "abc", "nan"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                efl.parse_args(base + ["--sleep", bad])


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "shp")
        self.csv = os.path.join(self.out, "export_progress.csv")

    def tearDown(self):
        self.tmp.cleanup()
        sys.modules.pop("arcpy", None)

    def main(self, fake, transport, *extra):
        sys.modules["arcpy"] = fake
        return efl.main(["--portal-url", PORTAL + "/", "--out-dir", self.out, "--token", "tok"] + list(extra),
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

        parcels = rows[("a1", "0")]
        self.assertEqual(parcels["status"], "DONE")
        self.assertEqual(parcels["layer_name"], "Parcels")
        self.assertEqual(parcels["filename"], "Parcels.shp", "single-layer service named after the item")
        self.assertEqual(parcels["path"], os.path.join(self.out, "Parcels.shp"))
        self.assertEqual(parcels["feature_count"], "1200")
        self.assertTrue(os.path.isfile(parcels["path"]))
        self.assertRegex(parcels["progress"], r"^\d+/6$")

        self.assertEqual(rows[("e5", "3")]["filename"], "Parcels_2.shp", "duplicate names get a suffix")
        self.assertEqual(rows[("e5", "3")]["layer_url"], SERVER + "/Parcels2/FeatureServer/3")

        roads = rows[("b2", "0")]
        self.assertEqual((roads["status"], roads["filename"]), ("DONE", "Roads_Rails_Roads.shp"))
        rails = rows[("b2", "1")]
        self.assertEqual(rails["status"], "FAILED")
        self.assertIn("999999", rails["message"])
        owners = rows[("b2", "5")]
        self.assertEqual((owners["status"], owners["filename"]), ("SKIPPED", ""))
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

        os.remove(os.path.join(self.out, "Parcels.shp"))
        fake3 = make_fake_arcpy(COUNTS)
        self.main(fake3, make_portal(ITEMS, SERVICES))
        self.assertEqual([c[2] for c in fake3.calls if c[0] == "export"], [os.path.join(self.out, "Parcels.shp")],
                         "a DONE layer whose shapefile is gone is exported again, to the same file")

        fake4 = make_fake_arcpy(COUNTS)
        self.main(fake4, make_portal(ITEMS, SERVICES), "--force")
        self.assertEqual(len([c for c in fake4.calls if c[0] == "export"]), 4)

    def test_list_only_exports_nothing(self):
        fake = make_fake_arcpy(COUNTS)
        code = self.main(fake, make_portal(ITEMS, SERVICES), "--list-only", "--owner", "gis", "--query", "tags:x")
        self.assertEqual(code, 1)  # the unreadable service
        self.assertFalse([c for c in fake.calls if c[0] == "export"])
        self.assertEqual({r["status"] for r in self.rows().values()}, {"PENDING", "SKIPPED", "FAILED"})

    def test_search_filters(self):
        portal = make_portal(ITEMS, SERVICES)
        self.main(make_fake_arcpy(COUNTS), portal, "--list-only", "--owner", "gis", "--query", 'tags:"x"')
        q = [f for u, f in portal.seen if u.endswith("/search")][0]["q"]
        self.assertEqual(q, 'type:"Feature Service" AND owner:"gis" AND (tags:"x")')

    def test_sleep_between_exports_only(self):
        fake = make_fake_arcpy(COUNTS)
        sys.modules["arcpy"] = fake
        client = efl.PortalClient(PORTAL, "tok", transport=make_portal(ITEMS, SERVICES))
        pauses = []
        efl.run(fake, client, efl.Settings(self.out, self.csv, sleep_seconds=2), sleep=pauses.append)
        self.assertEqual(pauses, [2, 2, 2], "4 exports -> 3 pauses")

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
            code = efl.main(["--portal-url", PORTAL, "--out-dir", self.out, "--list-only"],
                            transport=make_portal(ITEMS, SERVICES))
        finally:
            del os.environ["PORTAL_TOKEN"]
        self.assertEqual(code, 1)
        self.assertEqual(fake.calls[0][2]["token"], "tok")


if __name__ == "__main__":
    unittest.main()
