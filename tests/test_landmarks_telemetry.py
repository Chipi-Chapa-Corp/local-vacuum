import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from app.landmarks import enrich_object, normalize_object, resolve_object_by_name
from app.map_analytics import MapAnalyticsStore
from app.protocol import decode_lay_bin
from app.telemetry import TelemetryStore

MAP_BIN = Path(__file__).resolve().parent.parent / "data" / "maps" / "home_lidar.bin"


class LandmarksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.map_data = decode_lay_bin(MAP_BIN.read_bytes()) if MAP_BIN.exists() else None
        self.rooms = [
            {"id": 1, "name": "Living room"},
            {"id": 2, "name": "Kitchen"},
            {"id": 3, "name": "Bedroom"},
            {"id": 4, "name": "Hallway"},
        ]

    def test_rect_circle_polygon_enrichment(self) -> None:
        rect = normalize_object({"name": "Кровать", "shape": "rect", "x1": -400, "y1": 200, "x2": -800, "y2": -100})
        enr_rect = enrich_object(rect, self.map_data, self.rooms)
        self.assertEqual(enr_rect["center"], {"x": -600, "y": 50})
        self.assertEqual(enr_rect["corners"]["topLeft"], {"x": -800, "y": 200})
        self.assertEqual(enr_rect["corners"]["bottomRight"], {"x": -400, "y": -100})
        self.assertEqual(enr_rect["cleanZone"], {"x1": -800, "y1": -100, "x2": -400, "y2": 200})
        self.assertAlmostEqual(enr_rect["areaM2"], 3.0, places=2)

        circle = normalize_object({"name": "Столик", "shape": "circle", "cx": 100, "cy": 50, "radius": 80})
        enr_c = enrich_object(circle, self.map_data, self.rooms)
        self.assertEqual(enr_c["center"], {"x": 100, "y": 50})
        self.assertEqual(enr_c["radiusM"], 0.4)
        self.assertEqual(enr_c["corners"]["topRight"], {"x": 180, "y": 130})

        dense_freehand = [{"x": i * 5, "y": 0} for i in range(40)] + [{"x": 200, "y": 100}, {"x": 0, "y": 100}]
        poly = normalize_object({"name": "Диван", "shape": "freehand", "points": dense_freehand})
        self.assertEqual(poly["shape"], "polygon")
        self.assertLess(len(poly["points"]), len(dense_freehand))
        enr_p = enrich_object(poly, self.map_data, self.rooms)
        self.assertIn("vertices", enr_p)
        self.assertEqual(enr_p["corners"]["topRight"], {"x": 200, "y": 100})

        matched = resolve_object_by_name([enr_rect, enr_c, enr_p], "кроват")
        self.assertIsNotNone(matched)
        self.assertEqual(matched["name"], "Кровать")


class TelemetryTests(unittest.TestCase):
    def test_dp_discovery_runs_and_off_dock_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TelemetryStore(
                Path(tmp) / "telemetry.sqlite3",
                {"1": "switch_go", "4": "mode", "5": "status", "6": "clean_time", "7": "clean_area", "8": "battery_percentage", "9": "suction", "28": "fault", "29": "clean_area_total", "30": "clean_count_total", "31": "clean_time_total"},
            )
            try:
                t0 = 1_700_000_000.0
                dps = {"1": True, "4": "select_room", "5": "cleaning", "6": 1, "7": 2, "8": 90, "9": "strong", "28": 0, "29": 4831, "30": 368, "31": 5844}
                store.record_dps(dps, dps, now=t0)

                dps2 = {**dps, "6": 18, "7": 24, "8": 78, "28": 1 << 4, "128": "turbine_end"}
                store.record_dps({"6": 18, "7": 24, "8": 78, "28": 1 << 4, "128": "turbine_end"}, dps2, now=t0 + 18 * 60)

                dps3 = {**dps2, "1": False, "5": "charging", "28": 0}
                store.record_dps({"1": False, "5": "charging", "28": 0}, dps3, now=t0 + 19 * 60)

                # Simulate off-dock sleep drain (48% -> 44%)
                dps4 = {**dps3, "5": "sleep", "8": 48}
                store.record_dps({"5": "sleep", "8": 48}, dps4, now=t0 + 3600)
                dps5 = {**dps4, "8": 44}
                store.record_dps({"8": 44}, dps5, now=t0 + 4800)

                payload = store.analytics_payload(dps5, now=t0 + 4800)
                self.assertEqual(len(payload["runs"]), 1)
                run = payload["runs"][0]
                self.assertEqual(run["areaM2"], 24.0)
                self.assertEqual(run["batteryDrop"], 12)
                self.assertEqual(run["faults"], ["collision_stuck"])
                self.assertAlmostEqual(run["minPerM2"], 19.0 / 24.0, places=2)
                self.assertEqual(len(payload["unknownDps"]), 1)
                self.assertEqual(payload["unknownDps"][0]["dpId"], "128")
                self.assertIsNotNone(payload["offDockAlert"])
                self.assertEqual(payload["offDockAlert"]["droppedPct"], 4)
            finally:
                store.close()


class McpObjectsAndGotoTests(unittest.TestCase):
    def test_mcp_rooms_objects_and_target_goto(self) -> None:
        import sys
        import types

        # Stub aiohttp & tinytuya if running outside deployment venv
        if "aiohttp" not in sys.modules:
            fake_aiohttp = types.ModuleType("aiohttp")
            fake_aiohttp.web = types.SimpleNamespace(Request=object, StreamResponse=object, Response=object, json_response=lambda *a, **kw: None)
            sys.modules["aiohttp"] = fake_aiohttp
        if "tinytuya" not in sys.modules:
            sys.modules["tinytuya"] = types.ModuleType("tinytuya")

        from app.mcp import execute_tool
        from app.vacuum import VacuumBridge

        with tempfile.TemporaryDirectory() as tmp:
            bridge = VacuumBridge("dev", "127.0.0.1", "key", Path(tmp), "http://127.0.0.1/vacuum")
            try:
                bridge.connected = True
                if MAP_BIN.exists():
                    bridge.map_data = decode_lay_bin(MAP_BIN.read_bytes())
                sent: list[dict] = []
                bridge.set_dps = lambda m: (sent.append(m), {"ok": True})[1]  # type: ignore[method-assign]

                added = execute_tool(
                    bridge,
                    "vacuum_objects",
                    {"action": "add", "name": "Кровать", "shape": "rect", "x1": -900, "y1": 100, "x2": -500, "y2": 400},
                )
                self.assertTrue(added["ok"])
                obj = added["object"]
                self.assertEqual(obj["center"], {"x": -700, "y": 250})
                self.assertEqual(obj["corners"]["topLeft"], {"x": -900, "y": 400})

                scan = execute_tool(bridge, "vacuum_rooms", {})
                self.assertEqual(len(scan["objects"]), 1)
                self.assertEqual(scan["objects"][0]["name"], "Кровать")
                self.assertEqual(scan["objects"][0]["center"], {"x": -700, "y": 250})
                self.assertIn("corners", scan["objects"][0])

                goto_res = execute_tool(bridge, "vacuum_goto", {"target": "кровать", "silent": True})
                self.assertTrue(goto_res["started"])
                self.assertEqual(goto_res["target"]["x"], -700)
                self.assertEqual(goto_res["target"]["y"], 250)
                self.assertEqual(goto_res["target"]["label"], "object:Кровать")
                self.assertEqual(sent[-1]["9"], "closed")
                self.assertEqual(sent[-1]["45"], False)

                analytics = execute_tool(bridge, "vacuum_analytics", {})
                self.assertIn("summary", analytics)
                self.assertIn("dpCatalog", analytics)
                self.assertIn("mapLayers", analytics)
            finally:
                bridge.stop()

    def test_rename_rooms_persists_and_survives_map_upload(self) -> None:
        import sys
        import types

        if "tinytuya" not in sys.modules:
            sys.modules["tinytuya"] = types.ModuleType("tinytuya")

        from app.vacuum import VacuumBridge

        with tempfile.TemporaryDirectory() as tmp:
            bridge = VacuumBridge("dev", "127.0.0.1", "key", Path(tmp), "http://127.0.0.1/vacuum")
            try:
                if MAP_BIN.exists():
                    bridge.map_data = decode_lay_bin(MAP_BIN.read_bytes())

                updated = bridge.rename_rooms([{"id": 1, "name": "  Гостиная  "}, {"id": 2, "name": "Кухня"}])
                by_id = {r["id"]: r for r in updated}
                self.assertEqual(by_id[1]["name"], "Гостиная")
                self.assertEqual(by_id[2]["name"], "Кухня")
                self.assertEqual(by_id[1]["color"], "#d6a447")
                if MAP_BIN.exists():
                    self.assertGreater(by_id[1]["areaM2"], 0)

                with self.assertRaises(ValueError):
                    bridge.rename_rooms([{"id": 1, "name": "   "}])
                with self.assertRaises(ValueError):
                    bridge.rename_rooms([{"id": 999, "name": "Ghost"}])

                if MAP_BIN.exists():
                    bridge.save_uploaded_map("home_lidar.bin", MAP_BIN.read_bytes())
                    reloaded_by_id = {r["id"]: r for r in bridge.rooms_with_areas()}
                    self.assertEqual(reloaded_by_id[1]["name"], "Гостиная")
                    self.assertEqual(reloaded_by_id[2]["name"], "Кухня")
            finally:
                bridge.stop()

            reloaded = VacuumBridge("dev", "127.0.0.1", "key", Path(tmp), "http://127.0.0.1/vacuum")
            try:
                by_id = {r["id"]: r for r in reloaded.rooms_with_areas()}
                self.assertEqual(by_id[1]["name"], "Гостиная")
                self.assertEqual(by_id[2]["name"], "Кухня")
            finally:
                reloaded.stop()


class MapAnalyticsTests(unittest.TestCase):
    def test_heatmap_spin_hotspots_events_and_diff(self) -> None:
        import base64

        with tempfile.TemporaryDirectory() as tmp:
            store = MapAnalyticsStore(Path(tmp) / "telemetry.sqlite3")
            try:
                # 1. Path with normal straight run + tight spinning struggle around (-200, 100)
                pts = [{"x": -600 + i * 25, "y": 100} for i in range(16)]
                # Add 6 sharp 180-deg back-and-forth turns around (-200, 100)
                for k in range(6):
                    pts.append({"x": -200 + (15 if k % 2 == 0 else -15), "y": 100 + (10 if k % 2 == 0 else -10)})
                res = store.ingest_path(pts, source_key="test_path_1", now=1_700_000_100.0)
                self.assertTrue(res["ingested"])
                self.assertGreaterEqual(len(res["hotspots"]), 1)

                # Idempotent re-ingest
                res2 = store.ingest_path(pts, source_key="test_path_1", now=1_700_000_200.0)
                self.assertFalse(res2["ingested"])

                # 2. Record fault event with heat
                store.record_event("fault", "collision stuck", -500, 200, severity="error", add_fault_heat=3.5, now=1_700_000_300.0)

                # 3. Dynamic objects diff vs baseline on real home_lidar.bin
                base_map = decode_lay_bin(MAP_BIN.read_bytes())
                store.set_baseline(base_map, filename="baseline.bin", now=1_700_000_000.0)

                # Mutate a 4x4 block of floor cells into obstacles (simulating a new box on the floor)
                w, h = base_map["width"], base_map["height"]
                cells = bytearray(base64.b64decode(base_map["cellTypesB64"]))
                placed = 0
                for gy in range(25, 35):
                    for gx in range(30, 40):
                        if all(cells[(gy + dy) * w + (gx + dx)] in (2, 3) for dy in range(-2, 5) for dx in range(-2, 5)):
                            for dy in range(3):
                                for dx in range(3):
                                    cells[(gy + dy) * w + (gx + dx)] = 1
                                    placed += 1
                            break
                    if placed:
                        break
                self.assertGreater(placed, 0)
                changed_map = {**base_map, "cellTypesB64": base64.b64encode(bytes(cells)).decode("ascii")}
                diff = store.compute_diff(changed_map, [{"id": 1, "name": "Living room"}])
                self.assertEqual(len(diff["added"]), 1)
                self.assertGreaterEqual(diff["added"][0]["cells"], 9)

                layers = store.layers_payload()
                self.assertGreater(len(layers["heatmap"]), 0)
                self.assertGreaterEqual(len(layers["events"]), 2)
                self.assertEqual(len(layers["diff"]["added"]), 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
