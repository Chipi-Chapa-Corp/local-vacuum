import base64
import io
import struct
import tarfile
import tempfile
import unittest
from pathlib import Path

from app.protocol import (
    decode_faults,
    decode_lay_bin,
    decode_partition_division_0x1d,
    decode_partition_merge_0x1f,
    decode_room_clean_0x15,
    decode_rou_bin,
    decode_spot_clean_0x17,
    decode_virtual_walls_0x13,
    decode_voice_0x35,
    decode_zone_clean_0x29,
    encode_partition_division_0x1c,
    encode_partition_merge_0x1e,
    encode_room_clean_0x14,
    encode_save_map_0x2a,
    encode_spot_clean_0x16,
    encode_use_map_0x2e,
    encode_virtual_walls_0x12,
    encode_voice_0x34,
    encode_zone_clean_0x28,
)
from app.mcp import _handle_rpc_message, execute_tool
from app.vacuum import VacuumBridge, compute_steering_step
from app.voice import SENCOR_CUE_MAP, VoiceStudio


class ProtocolTests(unittest.TestCase):
    def test_decode_live_voice_0x35(self) -> None:
        decoded = decode_voice_0x35("qwAAAAAHNQAAAAADZJw=")
        self.assertEqual(
            decoded,
            {"languageId": 0, "status": 3, "statusText": "ready", "progress": 100},
        )
        installing = bytearray(base64.b64decode("qwAAAAAHNQAAAAADZJw="))
        installing[11] = 2
        installing[-1] = sum(installing[6:-1]) & 0xFF
        self.assertEqual(decode_voice_0x35(base64.b64encode(bytes(installing)).decode())["statusText"], "installing")

    def test_decode_live_virtual_walls_0x13(self) -> None:
        walls = decode_virtual_walls_0x13("qgAiEwT+Kf3j/in9Of3tAFr/NwBa+sP9z/rD/XX64f9f+uH/Dyk=")
        self.assertEqual(len(walls), 4)
        self.assertEqual(walls[0], {"x1": -471, "y1": -541, "x2": -471, "y2": -711})
        self.assertEqual(walls[1], {"x1": -531, "y1": 90, "x2": -201, "y2": 90})

    def test_encode_virtual_walls_roundtrip(self) -> None:
        walls = [{"x1": -471, "y1": -541, "x2": -471, "y2": -711}]
        raw = base64.b64decode(encode_virtual_walls_0x12(walls))
        self.assertEqual(raw[0], 0xAA)
        self.assertEqual(raw[3], 0x12)
        swapped = bytearray(raw)
        swapped[3] = 0x13
        swapped[-1] = sum(swapped[3:-1]) & 0xFF
        self.assertEqual(decode_virtual_walls_0x13(base64.b64encode(bytes(swapped)).decode()), walls)

    def test_spot_room_zone_roundtrips(self) -> None:
        spot = bytearray(base64.b64decode(encode_spot_clean_0x16(-320, 140)))
        spot[3] = 0x17
        spot[-1] = sum(spot[3:-1]) & 0xFF
        self.assertEqual(decode_spot_clean_0x17(base64.b64encode(bytes(spot)).decode()), {"x": -320, "y": 140})

        rc = bytearray(base64.b64decode(encode_room_clean_0x14([1, 3], count=2)))
        rc[3] = 0x15
        rc[-1] = sum(rc[3:-1]) & 0xFF
        self.assertEqual(
            decode_room_clean_0x15(base64.b64encode(bytes(rc)).decode()),
            {"mode": 0, "count": 2, "roomIds": [1, 3]},
        )

        zc = bytearray(base64.b64decode(encode_zone_clean_0x28([{"x1": -100, "y1": -50, "x2": 100, "y2": 50}], count=2)))
        zc[3] = 0x29
        zc[-1] = sum(zc[3:-1]) & 0xFF
        self.assertEqual(
            decode_zone_clean_0x29(base64.b64encode(bytes(zc)).decode()),
            {"count": 2, "zones": [{"x1": -100, "y1": -50, "x2": 100, "y2": 50}]},
        )

    def test_partition_split_and_merge_frames_and_bridge_flow(self) -> None:
        raw_split = base64.b64decode(encode_partition_division_0x1c(1, -1400, 0, -800, 0))
        self.assertEqual(raw_split[0], 0xAA)
        self.assertEqual(raw_split[3], 0x1C)
        self.assertEqual(struct.unpack(">Bhhhh", raw_split[4:13]), (1, -1400, 0, -800, 0))
        self.assertEqual(raw_split[-1], sum(raw_split[3:-1]) & 0xFF)

        ack_1d = bytearray([0xAA, 0x00, 0x02, 0x1D, 0x01])
        ack_1d.append(sum(ack_1d[3:]) & 0xFF)
        self.assertEqual(decode_partition_division_0x1d(base64.b64encode(bytes(ack_1d)).decode()), {"ret": 1, "success": True})

        raw_merge = base64.b64decode(encode_partition_merge_0x1e([1, 5]))
        self.assertEqual(raw_merge[0], 0xAA)
        self.assertEqual(raw_merge[3], 0x1E)
        self.assertEqual(list(raw_merge[4:6]), [1, 5])
        self.assertEqual(raw_merge[-1], sum(raw_merge[3:-1]) & 0xFF)

        ack_1f = bytearray([0xAA, 0x00, 0x02, 0x1F, 0x01])
        ack_1f.append(sum(ack_1f[3:]) & 0xFF)
        self.assertEqual(decode_partition_merge_0x1f(base64.b64encode(bytes(ack_1f)).decode()), {"ret": 1, "success": True})

        map_bin = Path(__file__).resolve().parent.parent / "data" / "maps" / "home_lidar.bin"
        if not map_bin.exists():
            return

        with tempfile.TemporaryDirectory() as tmp:
            import shutil

            maps_dir = Path(tmp) / "maps"
            maps_dir.mkdir(parents=True)
            shutil.copy(map_bin, maps_dir / "home_lidar.bin")
            bridge = VacuumBridge("dev", "127.0.0.1", "key", Path(tmp), "http://localhost")
            try:
                bridge.connected = True
                bridge._wait_for_map_update = lambda after_seq, timeout=2.2: False  # type: ignore[method-assign]

                def fake_set_dp(dp: int | str, value: object, nowait: bool = False) -> dict:
                    if str(dp) == "15" and isinstance(value, str):
                        raw = base64.b64decode(value)
                        if raw[3] == 0x1C:
                            bridge._apply_dps({"15": base64.b64encode(bytes(ack_1d)).decode()})
                        elif raw[3] == 0x1E:
                            bridge._apply_dps({"15": base64.b64encode(bytes(ack_1f)).decode()})
                    return {"ok": True}

                bridge.set_dp = fake_set_dp  # type: ignore[method-assign]

                # Cut Room 1 horizontally across its middle
                res = bridge.split_room(1, -1420, -100, -750, -100)
                self.assertTrue(res["ok"])
                new_id = res["newRoomId"]
                self.assertEqual(new_id, 5)
                room_ids = {r["id"] for r in bridge.rooms_with_areas()}
                self.assertIn(5, room_ids)
                self.assertEqual(len(room_ids), 5)

                # Non-crossing line is rejected before sending
                with self.assertRaises(ValueError):
                    bridge.split_room(1, -1420, 650, -1350, 650)

                # Non-adjacent merge (Room 1 and Room 2) is rejected
                with self.assertRaises(ValueError):
                    bridge.merge_rooms([1, 2])
            finally:
                bridge.stop()

            # Reload from disk and confirm split room grid persisted, then merge back
            reloaded = VacuumBridge("dev", "127.0.0.1", "key", Path(tmp), "http://localhost")
            try:
                reloaded.connected = True
                reloaded._wait_for_map_update = lambda after_seq, timeout=2.2: False  # type: ignore[method-assign]
                self.assertIn(5, {r["id"] for r in reloaded.rooms_with_areas()})

                def fake_set_dp2(dp: int | str, value: object, nowait: bool = False) -> dict:
                    if str(dp) == "15" and isinstance(value, str):
                        raw = base64.b64decode(value)
                        if raw[3] == 0x1E:
                            reloaded._apply_dps({"15": base64.b64encode(bytes(ack_1f)).decode()})
                    return {"ok": True}

                reloaded.set_dp = fake_set_dp2  # type: ignore[method-assign]

                # Rename Room 5 and move the shared wall between Room 1 and Room 5 downward to expand Room 5
                reloaded.rename_rooms([{"id": 1, "name": "Кухня"}, {"id": 5, "name": "Кладовка"}])
                old_areas = {r["id"]: r["areaM2"] for r in reloaded.rooms_with_areas()}
                cmds: list[int] = []

                def fake_set_dp_move(dp: int | str, value: object, nowait: bool = False) -> dict:
                    if str(dp) == "15" and isinstance(value, str):
                        raw = base64.b64decode(value)
                        cmds.append(raw[3])
                        if raw[3] == 0x1E:
                            reloaded._apply_dps({"15": base64.b64encode(bytes(ack_1f)).decode()})
                        elif raw[3] == 0x1C:
                            reloaded._apply_dps({"15": base64.b64encode(bytes(ack_1d)).decode()})
                    return {"ok": True}

                reloaded.set_dp = fake_set_dp_move  # type: ignore[method-assign]
                moved = reloaded.move_room_wall(1, 5, -1420, -250, -750, -250)
                self.assertTrue(moved["ok"])
                self.assertEqual(cmds, [0x1E, 0x1C])
                rooms_after_move = {r["name"]: r for r in reloaded.rooms_with_areas()}
                self.assertIn("Кухня", rooms_after_move)
                self.assertIn("Кладовка", rooms_after_move)
                self.assertGreater(rooms_after_move["Кладовка"]["areaM2"], old_areas[5])

                # If robot rejects the new wall position, move_room_wall restores orig_line and keeps 5 rooms intact
                ack_1d_fail = bytearray([0xAA, 0x00, 0x02, 0x1D, 0x00])
                ack_1d_fail.append(sum(ack_1d_fail[3:]) & 0xFF)
                split_calls = []

                def fake_set_dp_rollback(dp: int | str, value: object, nowait: bool = False) -> dict:
                    if str(dp) == "15" and isinstance(value, str):
                        raw = base64.b64decode(value)
                        if raw[3] == 0x1E:
                            reloaded._apply_dps({"15": base64.b64encode(bytes(ack_1f)).decode()})
                        elif raw[3] == 0x1C:
                            split_calls.append(struct.unpack(">Bhhhh", raw[4:13]))
                            if len(split_calls) <= 2:
                                reloaded._apply_dps({"15": base64.b64encode(bytes(ack_1d_fail)).decode()})
                            else:
                                reloaded._apply_dps({"15": base64.b64encode(bytes(ack_1d)).decode()})
                    return {"ok": True}

                reloaded.set_dp = fake_set_dp_rollback  # type: ignore[method-assign]
                with self.assertRaisesRegex(ValueError, "original rooms restored"):
                    reloaded.move_room_wall(
                        rooms_after_move["Кухня"]["id"],
                        rooms_after_move["Кладовка"]["id"],
                        -1420,
                        -120,
                        -750,
                        -120,
                        orig_line={"x1": -1420, "y1": -250, "x2": -750, "y2": -250},
                    )
                self.assertEqual(len(reloaded.rooms_with_areas()), 5)
                self.assertEqual(len(split_calls), 3)

                reloaded.set_dp = fake_set_dp2  # type: ignore[method-assign]
                merged = reloaded.merge_rooms([rooms_after_move["Кухня"]["id"], rooms_after_move["Кладовка"]["id"]])
                self.assertTrue(merged["ok"])
                self.assertEqual(len(reloaded.rooms_with_areas()), 4)
            finally:
                reloaded.stop()

    def test_encode_voice_0x34_and_use_map_0x2e(self) -> None:
        v = base64.b64decode(encode_voice_0x34(7, "d41d8cd98f00b204e9800998ecf8427e", "http://192.0.2.10/vacuum/files/voices/custom.tar"))
        self.assertEqual(v[0], 0xAB)
        self.assertEqual(v[6], 0x34)
        self.assertEqual(v[-1], sum(v[6:-1]) & 0xFF)

        m = base64.b64decode(encode_use_map_0x2e(1, "http://192.0.2.10/vacuum/files/maps/home.bin"))
        self.assertEqual(m[0], 0xAB)
        self.assertEqual(m[6], 0x2E)
        self.assertEqual(m[-1], sum(m[6:-1]) & 0xFF)

    def test_encode_save_map(self) -> None:
        sm = base64.b64decode(encode_save_map_0x2a(1))
        self.assertEqual(sm[0], 0xAB)
        self.assertEqual(sm[6], 0x2A)

    def test_decode_lay_bin_lz4_and_obstacles(self) -> None:
        comp = bytes([0x48, 0, 1, 4, 5, 4, 0])
        hdr = struct.pack(">BHBHHhhHhhIH", 1, 1, 0, 4, 4, -20, -20, 5, 0, 0, 16, len(comp))
        parsed = decode_lay_bin(hdr + comp)
        self.assertEqual(parsed["width"], 4)
        self.assertEqual(parsed["height"], 4)
        self.assertAlmostEqual(parsed["resolutionM"], 0.05)
        self.assertEqual(parsed["obstaclePixels"], 8)
        self.assertEqual(parsed["pixels"], [0, 1, 4, 5] * 4)
        cells = base64.b64decode(parsed["cellTypesB64"])
        self.assertEqual(list(cells[:4]), [3, 1, 3, 1])

    def test_decode_lay_bin_v2_converts_grid_origin_and_charger(self) -> None:
        pixels = bytes([(1 << 3) | 7] * 16)
        hdr = struct.pack(">BHBHHhhHhhIH", 2, 1, 1, 4, 4, 1540, 760, 5, 1666, 713, 16, 0)
        parsed = decode_lay_bin(hdr + pixels)
        self.assertEqual(parsed["originX"], -1540)
        self.assertEqual(parsed["originY"], 760)
        self.assertEqual(parsed["chargerX"], 126)
        self.assertEqual(parsed["chargerY"], 47)

    def test_decode_rou_bin(self) -> None:
        pts = struct.pack(">hhhh", -100, 200, -90, 210)
        rou = struct.pack(">BHBBIHH", 1, 7, 1, 0, 2, 90, 0) + pts
        dec = decode_rou_bin(rou)
        self.assertEqual(dec["direction"], 90)
        self.assertEqual(len(dec["points"]), 2)
        self.assertEqual(dec["points"][0]["x"], -100)

    def test_decode_faults(self) -> None:
        self.assertEqual(decode_faults((1 << 2) | (1 << 5)), ["wheel_trap", "dust_station_full"])

    def test_steering_pwm(self) -> None:
        self.assertEqual(compute_steering_step(0, 0.0, 0.5), "stop")
        self.assertEqual(compute_steering_step(5, 1.0, 0.2), "forward")
        self.assertEqual(compute_steering_step(-85, 1.0, 0.9), "turn_left")
        self.assertEqual(compute_steering_step(85, 1.0, 0.9), "turn_right")
        self.assertEqual(compute_steering_step(-43, 1.0, 0.1), "turn_left")
        self.assertEqual(compute_steering_step(-43, 1.0, 0.9), "forward")

    def test_goto_spot_does_not_send_switch_go(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = VacuumBridge("dev", "127.0.0.1", "key", Path(tmp), "http://localhost")
            try:
                sent = []
                bridge.set_dps = lambda m: (sent.append(m) or {"ok": True})  # type: ignore[method-assign]
                bridge.goto_spot(-300, 120)
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0]["4"], "pose")
                self.assertIn("15", sent[0])
                self.assertNotIn("1", sent[0])
                self.assertEqual(sent[0]["9"], "closed")
                self.assertEqual(sent[0]["10"], "closed")
                self.assertEqual(sent[0]["45"], False)
                self.assertEqual(bridge.active_target["kind"], "spot")
            finally:
                bridge.stop()

    def test_goto_spot_silent_defaults_and_auto_restores(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp:
            bridge = VacuumBridge("dev", "127.0.0.1", "key", Path(tmp), "http://localhost")
            try:
                bridge.connected = True
                bridge.dps = {"1": False, "5": "charge_done", "9": "max", "10": "middle", "45": True}
                sent: list[dict] = []
                bridge._submit_dps = lambda m, nowait=False: (sent.append(dict(m)) or {"ok": True})  # type: ignore[method-assign]

                # 1. Idle goto defaults to silent and saves previous suction/water/carpet_boost
                bridge.goto_spot(-300, 120)
                self.assertEqual(sent[-1]["4"], "pose")
                self.assertNotIn("1", sent[-1])
                self.assertEqual(sent[-1]["9"], "closed")
                self.assertEqual(sent[-1]["10"], "closed")
                self.assertEqual(sent[-1]["45"], False)

                # Robot reflects silenced DPs and starts moving
                bridge._apply_dps({"9": "closed", "10": "closed", "45": False, "5": "goto_pos"})

                # 2. Re-targeting mid-flight preserves original saved settings and skips already-silenced DPs
                bridge.goto_spot(-100, 200)
                self.assertNotIn("9", sent[-1])
                self.assertNotIn("10", sent[-1])
                self.assertNotIn("45", sent[-1])
                bridge._apply_dps({"5": "goto_pos"})

                # 3. Arriving at point automatically restores previous settings
                before_len = len(sent)
                bridge._apply_dps({"5": "pos_arrived"})
                deadline = time.monotonic() + 1.5
                while len(sent) == before_len and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertGreater(len(sent), before_len)
                self.assertEqual(sent[-1], {"9": "max", "10": "middle", "45": True})

                # 4. Actively cleaning: default goto does NOT silence suction/water/carpet_boost
                bridge.dps.update({"1": True, "5": "cleaning", "9": "max", "10": "middle", "45": True})
                bridge.goto_spot(50, 50)
                self.assertEqual(sent[-1]["4"], "pose")
                self.assertNotIn("9", sent[-1])
                self.assertNotIn("10", sent[-1])
                self.assertNotIn("45", sent[-1])

                # 5. Already-closed cistern is not resent on silent goto (avoids redundant "mopping off" cue)
                bridge.dps.update({"1": False, "5": "charge_done", "9": "max", "10": "closed", "45": True})
                bridge.goto_spot(20, 30)
                self.assertEqual(sent[-1]["9"], "closed")
                self.assertNotIn("10", sent[-1])
                self.assertEqual(sent[-1]["45"], False)
                bridge._consume_silent_goto_restore()

                # 6. Starting room cleaning mid silent-goto restores non-overridden saved settings
                bridge.dps.update({"1": False, "5": "standby", "9": "strong", "10": "low", "45": True})
                bridge.goto_spot(10, 20)
                # User manually changes suction to gentle before starting clean -> gentle must win
                bridge.set_dp(9, "gentle")
                bridge.clean_rooms([1])
                self.assertNotIn("9", sent[-1])
                self.assertEqual(sent[-1]["10"], "low")
                self.assertEqual(sent[-1]["45"], True)
                self.assertEqual(sent[-1]["1"], True)
            finally:
                bridge.stop()

    def test_voice_studio_import_silence_reset_and_pack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            studio = VoiceStudio(Path(tmp))
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                for name, data in [("./Q045.mp3", b"ID3find"), ("./Q107.mp3", b"ID3music")]:
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
            imp = studio.import_archive("stock_english.tar.gz", buf.getvalue())
            self.assertEqual(imp["extractedCount"], 2)
            cues = {c["id"]: c for c in imp["studio"]["cues"]}
            self.assertEqual(cues["Q045"]["label"], "Hi, here I am")
            self.assertEqual(cues["Q045"]["robotTrigger"], "seek")
            self.assertEqual(cues["Q107"]["label"], "Music (volume cue)")

            st_muted = studio.toggle_mute_cue("Q045")
            muted_cue = next(c for c in st_muted["cues"] if c["id"] == "Q045")
            self.assertTrue(muted_cue["muted"])

            st_unmuted = studio.toggle_mute_cue("Q045")
            unmuted_cue = next(c for c in st_unmuted["cues"] if c["id"] == "Q045")
            self.assertFalse(unmuted_cue["muted"])
            self.assertEqual(unmuted_cue["source"], "stock")
            self.assertEqual(studio.cue_path("Q045").read_bytes(), b"ID3find")

            built = studio.build_pack()
            self.assertEqual(built["cueCount"], 2)
            out_path = Path(tmp) / built["file"]
            self.assertTrue(out_path.exists())
            with tarfile.open(out_path, "r:gz") as tf:
                names = tf.getnames()
            self.assertEqual(names[0], ".")
            self.assertIn("./Q045.mp3", names)
            self.assertIn("./Q107.mp3", names)

            single = studio.build_single_cue_pack(b"ID3music" * 1000)
            self.assertEqual(single["file"], "_play_now.tar.gz")
            self.assertGreater(single["voiceId"], built["voiceId"])
            with tarfile.open(Path(tmp) / single["file"], "r:gz") as tf:
                self.assertEqual(tf.getnames(), [".", "./Q045.mp3"])

    def test_play_cue_on_robot_swaps_and_triggers_seek(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = VacuumBridge("dev", "127.0.0.1", "key", Path(tmp), "http://localhost")
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                for name, data in [("./Q045.mp3", b"ID3find"), ("./Q100.mp3", b"ID3awake")]:
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
            bridge.voice_studio.import_archive("stock_english.tar.gz", buf.getvalue())

            sent: list[tuple[int, object]] = []
            def fake_set_dp(dp: int, value: object, nowait: bool = False) -> dict:
                sent.append((dp, value))
                if dp == 35:
                    vid = bridge.voice_studio.state["voiceId"]
                    payload = struct.pack(">IBB", vid, 3, 100)
                    hdr = struct.pack(">BBI", 0xAB, 0, len(payload) + 1)
                    raw = hdr + bytes([0x35]) + payload
                    raw += bytes([sum(raw[6:]) & 0xFF])
                    bridge._apply_dps({"35": base64.b64encode(raw).decode()})
                return {"ok": True}

            bridge.set_dp = fake_set_dp  # type: ignore[method-assign]
            direct = bridge.play_cue_on_robot("Q045")
            self.assertTrue(direct["direct"])
            self.assertEqual(sent, [(11, True)])

            sent.clear()
            swapped = bridge.play_cue_on_robot("Q100")
            self.assertEqual(swapped["cueId"], "Q100")
            self.assertEqual([dp for dp, _ in sent], [35, 11])
            bridge.stop()

    def test_post_dust_collection_triggers_custom_q010(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = VacuumBridge("dev", "127.0.0.1", "key", Path(tmp), "http://localhost")
            q010 = next(c for c in bridge.voice_studio.state["cues"] if c["id"] == "Q010")
            q010["source"] = "custom"
            played: list[str] = []
            bridge._fire_preloaded_dust_yay = lambda: played.append("FAST_YAY")  # type: ignore[method-assign]
            bridge._play_dust_done_celebration = lambda: played.append("Q010")  # type: ignore[method-assign]

            bridge._dust_yay_preloaded = True
            bridge._apply_dps({"5": "collecting_dust", "38": True})
            self.assertEqual(played, [])
            bridge._apply_dps({"128": "0"})
            import time
            deadline = time.monotonic() + 1.0
            while not played and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(played, ["FAST_YAY"])
            # Subsequent charging transition within debounce window must not double-fire
            bridge._apply_dps({"5": "charging", "38": False})
            time.sleep(0.1)
            self.assertEqual(played, ["FAST_YAY"])
            bridge.stop()

    def test_mcp_rooms_rename_and_clean_with_settings(self) -> None:
        import asyncio

        with tempfile.TemporaryDirectory() as tmp:
            bridge = VacuumBridge("dev", "127.0.0.1", "key", Path(tmp), "http://localhost")
            bridge.connected = True
            sent_dps: list[dict] = []
            cleaned: list[tuple[list[int], int]] = []
            bridge.set_dps = lambda m: (sent_dps.append(m) or {"ok": True})  # type: ignore[method-assign]
            bridge.clean_rooms = lambda ids, count=1: (cleaned.append((ids, count)) or {"ok": True})  # type: ignore[method-assign]

            init_resp, sid = asyncio.run(
                _handle_rpc_message(bridge, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
            )
            self.assertIsNotNone(sid)
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "vacuum-cleaner")

            list_resp, _ = asyncio.run(_handle_rpc_message(bridge, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
            tool_names = {t["name"] for t in list_resp["result"]["tools"]}
            self.assertTrue({"vacuum_status", "vacuum_rooms", "vacuum_clean_rooms", "vacuum_settings", "vacuum_control", "vacuum_voice"}.issubset(tool_names))

            renamed = execute_tool(bridge, "vacuum_rename_rooms", {"rooms": [{"id": 1, "name": "Kitchen"}, {"id": 3, "name": "Hallway"}]})
            self.assertEqual(renamed["rooms"][0]["name"], "Kitchen")

            # Verify per-room corner geometry calculation from roomGridB64
            bridge.map_data = {
                "width": 3,
                "height": 2,
                "originX": -100,
                "originY": 50,
                "resolutionM": 0.05,
                "floorAreaM2": 0.15,
                "chargerX": -90,
                "chargerY": 50,
                "embeddedRooms": [{"id": 1, "areaM2": 0.1}],
                "roomGridB64": base64.b64encode(bytes([1, 1, 0, 1, 3, 3])).decode("ascii"),
            }
            rooms_info = execute_tool(bridge, "vacuum_rooms", {})
            r1 = next(r for r in rooms_info["rooms"] if r["id"] == 1)
            self.assertEqual(r1["corners"]["topLeft"], {"x": -100, "y": 50})
            self.assertEqual(r1["corners"]["topRight"], {"x": -90, "y": 50})
            self.assertEqual(r1["corners"]["bottomLeft"], {"x": -100, "y": 40})
            self.assertEqual(r1["bounds"], {"minX": -100, "maxX": -90, "minY": 40, "maxY": 50})

            res = execute_tool(
                bridge,
                "vacuum_clean_rooms",
                {"rooms": ["kitchen", 3], "passes": 2, "suction": "strong", "water": "low", "carpet_boost": False},
            )
            self.assertTrue(res["started"])
            self.assertEqual(sent_dps, [{"9": "strong", "10": "low", "45": False}])
            self.assertEqual(cleaned, [([1, 3], 2)])

            bridge.connected = False
            err_resp, _ = asyncio.run(
                _handle_rpc_message(bridge, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "vacuum_clean", "arguments": {}}})
            )
            self.assertTrue(err_resp["result"]["isError"])
            self.assertIn("offline", err_resp["result"]["content"][0]["text"].lower())
            bridge.stop()

    def test_save_uploaded_rou_bumps_map_seq(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = VacuumBridge("dev", "127.0.0.1", "key", Path(tmp), "http://127.0.0.1:53420")
            before = bridge.snapshot()["mapSeq"]
            pts = b"".join(struct.pack(">hh", x * 20, y * 20) for x, y in [(0, 0), (1, 0), (2, 1)])
            rou = struct.pack(">BHBBIHH", 1, 1, 1, 0, 3, 90, 0) + pts
            res = bridge.save_uploaded_map("live_rou.bin", rou)
            self.assertEqual(res["kind"], "path")
            self.assertEqual(res["points"], 3)
            after = bridge.snapshot()["mapSeq"]
            self.assertGreater(after, before)
            self.assertEqual(bridge.path_data["points"][-1]["x"], 40)
            bridge.stop()

    def test_stock_english_archive_matches_sencor_cue_map(self) -> None:
        archive = Path(__file__).resolve().parent.parent / "data" / "voices" / "stock_english.tar.gz"
        if not archive.exists():
            self.skipTest("stock_english.tar.gz not installed in data/voices")
        with tarfile.open(archive, "r:gz") as tf:
            mp3_names = {Path(m.name).name for m in tf.getmembers() if m.isfile() and m.name.endswith(".mp3")}
        self.assertEqual(len(mp3_names), 87)
        self.assertEqual(mp3_names, set(SENCOR_CUE_MAP.keys()))


if __name__ == "__main__":
    unittest.main()
