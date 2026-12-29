import io
import json
import struct
import tempfile
import unittest
import urllib.error
from pathlib import Path

from app.tuya_cloud import (
    TuyaCloudMapClient,
    TuyaMobileMapClient,
    decrypt_tuya_mqtt_payload,
    extract_sweeper_map_push,
    presign_tuya_s3_get,
    sign_tuya_mobile_request,
    sign_tuya_request,
)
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
                for moving_status in (
                    "goto_pos",
                    "goto_charge",
                    "cleaning",
                    "smart",
                    "select_room",
                    "zone_clean",
                    "part_clean",
                ):
                    bridge.dps = {"1": False, "5": moving_status}
                    self.assertTrue(bridge._is_robot_moving(), moving_status)
                for idle_status in ("charge_done", "charging", "standby", "sleep", "pos_arrived"):
                    bridge.dps = {"1": False, "5": idle_status}
                    self.assertFalse(bridge._is_robot_moving(), idle_status)
            finally:
                bridge.stop()

    def test_mobile_signature_and_sigv4_presign(self) -> None:
        sig1 = sign_tuya_mobile_request(
            {
                "a": "thing.m.dev.storage.config.get",
                "v": "1.0",
                "clientId": "cid",
                "postData": '{"devId":"dev1","type":"Common"}',
                "time": "1700000000",
                "sid": "sid123",
                "ignoredKey": "ignored",
            },
            native_key=b"secret-native-key",
        )
        sig2 = sign_tuya_mobile_request(
            {
                "a": "thing.m.dev.storage.config.get",
                "v": "1.0",
                "clientId": "cid",
                "postData": '{"devId":"dev1","type":"Common"}',
                "time": "1700000000",
                "sid": "sid123",
                "ignoredKey": "different-value",
            },
            native_key=b"secret-native-key",
        )
        self.assertEqual(len(sig1), 64)
        self.assertEqual(sig1, sig2)

        url = presign_tuya_s3_get(
            path="/d1/common/layout/lay.bin",
            ak="TY.AK123",
            sk="SK123",
            token="TOK/+=1",
            bucket="ty-eu-storage-permanent",
            region="tuyaeu.com",
            amz_date="20261229T120000Z",
            expires=300,
        )
        self.assertTrue(url.startswith("https://ty-eu-storage-permanent.tuyaeu.com/d1/common/layout/lay.bin?"))
        self.assertIn("X-Amz-Algorithm=AWS4-HMAC-SHA256", url)
        self.assertIn("X-Amz-Date=20261229T120000Z", url)
        self.assertIn("X-Amz-Security-Token=TOK%2F%2B%3D1", url)
        self.assertIn("X-Amz-Signature=", url)

    def test_extract_sweeper_map_push(self) -> None:
        self.assertIsNone(extract_sweeper_map_push({"protocol": 4, "data": {"dps": {"8": 80}}}))
        self.assertEqual(
            extract_sweeper_map_push(
                {"protocol": 601, "data": {"data": {"mapType": 1, "mapPath": "/a/b/rou.bin"}}}
            ),
            (1, "/a/b/rou.bin"),
        )
        self.assertEqual(
            extract_sweeper_map_push({"protocol": 601, "data": {"mapPath": "layout/lay.bin"}}),
            (0, "layout/lay.bin"),
        )

    def test_decrypt_tuya_mqtt_payload_22_and_23(self) -> None:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key_str = "0123456789abcdef"
        key = key_str.encode("utf-8")
        msg = {"protocol": 601, "data": {"mapType": 1, "mapPath": "/d1/common/route/rou.bin"}}
        raw = json.dumps(msg, separators=(",", ":")).encode("utf-8")

        pad = 16 - (len(raw) % 16)
        enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        ct22 = enc.update(raw + bytes([pad]) * pad) + enc.finalize()
        frame22 = b"2.2" + b"\x00" * 12 + ct22
        self.assertEqual(decrypt_tuya_mqtt_payload(frame22, key_str), msg)

        hdr23 = b"2.3" + b"\x00" * 8
        iv = b"123456789012"
        ct23 = AESGCM(key).encrypt(iv, raw, hdr23)
        self.assertEqual(decrypt_tuya_mqtt_payload(hdr23 + iv + ct23, key_str), msg)

    def test_mobile_client_storage_cache_403_refresh_and_history_split(self) -> None:
        lay = _sample_lay_bin()
        rou = _sample_rou_bin(120, -40)
        state = {"sts_calls": 0, "fail_403_once": True}

        def fake_post(url: str, body: bytes, _headers: dict[str, str], _timeout: float) -> bytes:
            text = body.decode("utf-8")
            if "thing.m.dev.storage.config.get" in text:
                state["sts_calls"] += 1
                return json.dumps(
                    {
                        "success": True,
                        "result": {
                            "ak": f"TY.AK{state['sts_calls']}",
                            "sk": "SK",
                            "token": "TOK",
                            "bucket": "ty-eu-storage-permanent",
                            "endpoint": "tuyaeu.com",
                            "region": "tuyaeu.com",
                            "expiration": "2030-01-01T00:00:00Z",
                            "pathConfig": {"common": "/d1/common"},
                        },
                    }
                ).encode()
            if "thing.m.dev.common.file.list" in text:
                return json.dumps(
                    {
                        "success": True,
                        "result": {
                            "datas": [
                                {
                                    "file": "history/h1.bin",
                                    "extend": f"1_20261229_120000_25_30_{len(lay)}_{len(rou)}_0",
                                }
                            ]
                        },
                    }
                ).encode()
            raise AssertionError(text)

        def fake_get(url: str, _headers: dict[str, str], _timeout: float) -> bytes:
            if "/layout/lay.bin" in url:
                if state["fail_403_once"]:
                    state["fail_403_once"] = False
                    raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b""))
                return lay
            if "/route/rou.bin" in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))
            if "/history/h1.bin" in url:
                return lay + rou
            raise AssertionError(url)

        client = TuyaMobileMapClient(
            device_id="dev1",
            local_key="0123456789abcdef",
            sid="sid1",
            ecode="ecode1",
            uid="uid1",
            device_id_fp="fp1",
            http_post=fake_post,
            http_get=fake_get,
        )
        first = client.fetch_changed_binaries()
        self.assertEqual([n for n, _ in first], ["live_lay.bin"])
        self.assertEqual(state["sts_calls"], 2)

        self.assertEqual(client.fetch_changed_binaries(), [])

        hist = client.fetch_latest_history_binaries()
        self.assertEqual([n for n, _ in hist], ["live_rou.bin"])
        self.assertEqual(hist[0][1], rou)

    def test_save_uploaded_map_preserves_custom_rooms_and_skips_live_heatmap(self) -> None:
        w, h = 10, 10
        pixels = bytearray(w * h)
        for y in range(1, 9):
            for x in range(1, 5):
                pixels[y * w + x] = (1 << 3) | 7
            for x in range(5, 9):
                pixels[y * w + x] = (3 << 3) | 7

        def room_entry(rid: int, name: str) -> bytes:
            nb = name.encode("utf-8")
            buf = bytearray(47)
            struct.pack_into(">HHHH", buf, 0, rid, 0, 1, 1)
            buf[26] = len(nb)
            buf[27 : 27 + len(nb)] = nb
            buf[46] = 0
            return bytes(buf)

        tail = bytes([0, 2]) + room_entry(1, "Room1") + room_entry(3, "Room3")
        body = bytes(pixels) + tail
        lay_v2 = struct.pack(">BHBHHhhHhhIH", 2, 1, 1, w, h, 50, 50, 5, 60, 40, len(body), 0) + body
        rou = _sample_rou_bin(40, 20)

        with tempfile.TemporaryDirectory() as tmp:
            bridge = VacuumBridge("dev1", "192.0.2.50", "key", Path(tmp), "http://127.0.0.1:53420")
            try:
                bridge.meta["rooms"] = [
                    {"id": 1, "name": "Kitchen", "color": "#d6a447", "areaM2": 0.08},
                    {"id": 2, "name": "Office", "color": "#45a97c", "areaM2": 0.08},
                ]
                bridge.save_uploaded_map("live_lay.bin", lay_v2)
                by_id = {r["id"]: r for r in bridge.rooms_with_areas()}
                self.assertEqual(by_id[1]["name"], "Kitchen")
                self.assertEqual(by_id[3]["name"], "Office")
                self.assertEqual(by_id[3]["color"], "#45a97c")

                bridge.dps = {"1": True, "5": "smart"}
                bridge.save_uploaded_map("live_rou.bin", rou)
                self.assertEqual(bridge.map_layers_snapshot()["heatmap"], [])

                bridge.dps = {"1": False, "5": "charging"}
                bridge.save_uploaded_map("live_rou.bin", rou)
                self.assertGreater(len(bridge.map_layers_snapshot()["heatmap"]), 0)

                bridge.connected = True
                bridge.set_dps = lambda m: {"ok": True}  # type: ignore[method-assign]
                bridge.goto_spot(10, 20)
                goto_events = [e for e in bridge.map_layers_snapshot()["events"] if e["kind"] == "goto"]
                self.assertEqual(goto_events, [])
            finally:
                bridge.stop()


if __name__ == "__main__":
    unittest.main()
