import json
import struct
import tempfile
import unittest
from pathlib import Path

from app.tuya_cloud import TuyaCloudMapClient, sign_tuya_request
from app.vacuum import VacuumBridge


def _sample_lay_bin(width: int = 32, height: int = 32) -> bytes:
    pixels = bytearray(width * height)
    for y in range(4, 28):
        for x in range(4, 28):
            pixels[y * width + x] = (1 << 2) | 0
    for x in range(4, 28):
        pixels[4 * width + x] = 1
        pixels[27 * width + x] = 1
    header = struct.pack(">BHBHHhhHhhIH", 1, 1, 1, width, height, -100, 100, 5, 16, 16, len(pixels), 0)
    return header + bytes(pixels)


def _sample_rou_bin(last_x: int = 60, last_y: int = 20) -> bytes:
    pts = b"".join(struct.pack(">hh", x, y) for x, y in [(0, 0), (20, 0), (40, 0), (last_x, last_y)])
    return struct.pack(">BHBBIHH", 1, 1, 1, 0, 4, 90, 0) + pts


class TuyaCloudMapTests(unittest.TestCase):
    def test_signature_is_deterministic_uppercase_hmac_sha256(self) -> None:
        sig = sign_tuya_request(
            client_id="cid",
            client_secret="csec",
            method="GET",
            endpoint="/v1.0/token?grant_type=1",
            timestamp_ms="1700000000000",
            nonce="abc123",
        )
        self.assertEqual(len(sig), 64)
        self.assertEqual(sig, sig.upper())
        sig_with_tok = sign_tuya_request(
            client_id="cid",
            client_secret="csec",
            method="GET",
            endpoint="/v1.0/users/sweepers/file/dev1/realtime-map",
            timestamp_ms="1700000000000",
            nonce="abc123",
            access_token="tok1",
        )
        self.assertNotEqual(sig, sig_with_tok)

    def test_fetch_caches_token_dedupes_unchanged_and_refreshes_expired_token(self) -> None:
        lay = _sample_lay_bin()
        rou1 = _sample_rou_bin(60, 20)
        rou2 = _sample_rou_bin(80, 40)
        calls: list[str] = []
        state = {"rou": rou1, "expire_next": False, "tok_n": 0}

        def fake_get(url: str, headers: dict[str, str], _timeout: float) -> bytes:
            calls.append(url)
            if "/v1.0/token" in url:
                state["tok_n"] += 1
                return json.dumps(
                    {"success": True, "result": {"access_token": f"tok-{state['tok_n']}", "expire_time": 7200}}
                ).encode()
            if "/realtime-map" in url:
                if state["expire_next"]:
                    state["expire_next"] = False
                    return json.dumps({"success": False, "code": 1010, "msg": "token invalid"}).encode()
                return json.dumps(
                    {
                        "success": True,
                        "result": [
                            {"map_type": 0, "map_url": "https://cdn.example/lay.bin"},
                            {"map_type": 1, "map_url": "https://cdn.example/rou.bin"},
                        ],
                    }
                ).encode()
            if url.endswith("lay.bin"):
                return lay
            if url.endswith("rou.bin"):
                return state["rou"]
            raise AssertionError(url)

        client = TuyaCloudMapClient(
            origin="https://openapi.tuyaeu.com",
            client_id="cid",
            client_secret="csec",
            device_id="dev1",
            http_get=fake_get,
        )
        first = client.fetch_changed_binaries()
        self.assertEqual([n for n, _ in first], ["live_lay.bin", "live_rou.bin"])
        self.assertEqual(state["tok_n"], 1)

        second = client.fetch_changed_binaries()
        self.assertEqual(second, [])
        self.assertEqual(state["tok_n"], 1)

        state["expire_next"] = True
        state["rou"] = rou2
        third = client.fetch_changed_binaries()
        self.assertEqual([n for n, _ in third], ["live_rou.bin"])
        self.assertEqual(third[0][1], rou2)
        self.assertEqual(state["tok_n"], 2)

    def test_bridge_sync_cloud_map_updates_map_path_and_map_seq(self) -> None:
        lay = _sample_lay_bin()
        rou = _sample_rou_bin(100, 40)

        def fake_get(url: str, _headers: dict[str, str], _timeout: float) -> bytes:
            if "/v1.0/token" in url:
                return json.dumps({"success": True, "result": {"access_token": "tok", "expire_time": 7200}}).encode()
            if "/realtime-map" in url:
                return json.dumps(
                    {
                        "success": True,
                        "result": [
                            {"map_type": 0, "map_url": "https://cdn.example/lay.bin"},
                            {"map_type": 1, "map_url": "https://cdn.example/rou.bin"},
                        ],
                    }
                ).encode()
            return lay if url.endswith("lay.bin") else rou

        with tempfile.TemporaryDirectory() as tmp:
            bridge = VacuumBridge(
                "dev1",
                "192.0.2.50",
                "key",
                Path(tmp),
                "http://127.0.0.1:53420",
                cloud_client_id="cid",
                cloud_client_secret="csec",
            )
            bridge._cloud_client._http_get = fake_get
            try:
                before = bridge.snapshot()["mapSeq"]
                res = bridge.sync_cloud_map_once()
                self.assertTrue(res["ok"])
                self.assertEqual(len(res["updated"]), 2)
                snap = bridge.snapshot()
                self.assertTrue(snap["hasRealMap"])
                self.assertTrue(snap["hasPath"])
                self.assertTrue(snap["cloudMap"]["configured"])
                self.assertEqual(snap["cloudMap"]["syncCount"], 1)
                self.assertGreater(snap["mapSeq"], before)
                self.assertEqual(bridge.path_data["points"][-1]["x"], 100)
                self.assertEqual(bridge.path_data["points"][-1]["y"], 40)
            finally:
                bridge.stop()

    def test_is_robot_moving_covers_goto_pos_and_goto_charge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = VacuumBridge("dev1", "192.0.2.50", "key", Path(tmp), "http://127.0.0.1:53420")
            try:
                for moving_status in ("goto_pos", "goto_charge", "cleaning", "zone_clean", "part_clean"):
                    bridge.dps = {"1": False, "5": moving_status}
                    self.assertTrue(bridge._is_robot_moving(), moving_status)
                for idle_status in ("charge_done", "charging", "standby", "sleep", "pos_arrived"):
                    bridge.dps = {"1": False, "5": idle_status}
                    self.assertFalse(bridge._is_robot_moving(), idle_status)
            finally:
                bridge.stop()


if __name__ == "__main__":
    unittest.main()
