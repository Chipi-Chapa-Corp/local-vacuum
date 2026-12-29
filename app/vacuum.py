import asyncio
import base64
from concurrent.futures import Future
import hashlib
import json
import logging
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable

import tinytuya

from app.landmarks import enrich_object, normalize_object
from app.map_analytics import MapAnalyticsStore
from app.tuya_cloud import (
    DEFAULT_CLOUD_ORIGIN,
    DEFAULT_MOBILE_ENDPOINT,
    DEFAULT_MOBILE_MQTT_HOST,
    DEFAULT_MOBILE_MQTT_PORT,
    TuyaCloudMapClient,
    TuyaMobileMapClient,
    TuyaMobileMqttSubscriber,
)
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
    encode_delete_map_0x2c,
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
from app.room_edit import pick_room_color, plan_move_room_wall, plan_room_merge, plan_room_split
from app.telemetry import TelemetryStore
from app.voice import VoiceStudio

log = logging.getLogger("local-vacuum")

CONSUMABLE_MAX = {
    "edge_brush": ("17", 9000),
    "roll_brush": ("19", 18000),
    "filter": ("21", 9000),
    "mop": ("23", 9000),
}

DP_NAMES = {
    "1": "switch_go",
    "2": "pause",
    "3": "switch_charge",
    "4": "mode",
    "5": "status",
    "6": "clean_time",
    "7": "clean_area",
    "8": "battery_percentage",
    "9": "suction",
    "10": "cistern",
    "11": "seek",
    "12": "direction_control",
    "13": "map_reset",
    "14": "path_data",
    "15": "command_trans",
    "16": "request",
    "17": "edge_brush_life",
    "18": "edge_brush_life_reset",
    "19": "roll_brush_life",
    "20": "roll_brush_life_reset",
    "21": "filter_life",
    "22": "filter_reset",
    "23": "rag_life",
    "24": "rag_life_reset",
    "25": "do_not_disturb",
    "26": "volume_set",
    "27": "break_clean",
    "28": "fault",
    "29": "clean_area_total",
    "30": "clean_count_total",
    "31": "clean_time_total",
    "32": "device_timer",
    "33": "disturb_time_set",
    "34": "device_info",
    "35": "voice_data",
    "37": "dust_collection_num",
    "38": "dust_collection_switch",
    "39": "customize_mode_switch",
    "40": "mop_installed",
    "45": "carpet_boost",
}

IDLE_STATUSES = {"charge_done", "charging", "standby", "sleep", "pos_arrived"}
ACTIVE_CLEANING_STATUSES = {"cleaning", "smart", "select_room", "zone_clean", "part_clean"}
MOVING_STATUSES = ACTIVE_CLEANING_STATUSES | {"goto_pos", "goto_charge"}
SILENT_GOTO_DPS: dict[str, Any] = {"9": "closed", "10": "closed", "45": False}


def compute_steering_step(angle_deg: float, throttle: float, phase: float) -> str:
    if throttle <= 0.08:
        return "stop"
    abs_a = abs(angle_deg)
    if abs_a <= 14.0:
        return "forward"
    turn_cmd = "turn_left" if angle_deg < 0 else "turn_right"
    if abs_a >= 72.0:
        return turn_cmd
    turn_duty = (abs_a - 14.0) / (72.0 - 14.0)
    return turn_cmd if phase < turn_duty else "forward"


class VacuumBridge:
    def __init__(
        self,
        device_id: str,
        ip: str,
        local_key: str,
        data_dir: Path,
        public_base_url: str,
        version: float = 3.3,
        cloud_origin: str = DEFAULT_CLOUD_ORIGIN,
        cloud_client_id: str = "",
        cloud_client_secret: str = "",
        cloud_poll_sec: float = 2.5,
        tuya_mobile: dict[str, Any] | None = None,
    ) -> None:
        self.device_id = device_id
        self.ip = ip
        self.local_key = local_key
        self.version = version
        self.data_dir = data_dir
        self.public_base_url = public_base_url.rstrip("/")

        self.maps_dir = data_dir / "maps"
        self.voices_dir = data_dir / "voices"
        self.maps_dir.mkdir(parents=True, exist_ok=True)
        self.voices_dir.mkdir(parents=True, exist_ok=True)
        self.meta_path = data_dir / "meta.json"
        self.voice_studio = VoiceStudio(self.voices_dir)
        self.telemetry = TelemetryStore(data_dir / "telemetry.sqlite3", DP_NAMES)
        self.map_analytics = MapAnalyticsStore(data_dir / "telemetry.sqlite3")

        self._drive_lock = threading.Lock()
        self._play_lock = threading.Lock()
        self._silent_goto_lock = threading.Lock()
        self._silent_goto_restore: dict[str, Any] | None = None
        self._silent_goto_saw_moving = False
        self._silent_goto_started_at: float = 0.0
        self._applying_silent_goto = False
        self._voice_cond = threading.Condition()
        self._partition_cond = threading.Condition()
        self._partition_seq = 0
        self._partition_event: tuple[str, dict[str, Any]] | None = None
        self._map_cond = threading.Condition()
        self._map_seq = 0
        self._voice_swapped = False
        self._dust_yay_preloaded = False
        self._restore_timer: threading.Timer | None = None
        self._ephemeral_voice_ids: set[int] = set()
        self._last_dust_yay_ts: float = 0.0
        self._stop = threading.Event()
        self._cmd_queue: queue.Queue[tuple[dict[str, Any], bool, Future[dict[str, Any]]]] = queue.Queue()
        self._dev: tinytuya.Device | None = None
        self._listeners: set[tuple[asyncio.AbstractEventLoop, Callable[[dict[str, Any]], Any]]] = set()

        self.connected = False
        self.last_error: str | None = None
        self.last_seen: float = 0.0
        self.state_seq: int = 0
        self.dps: dict[str, Any] = {}
        self.walls: list[dict[str, int]] = []
        self.active_target: dict[str, Any] | None = None
        self.voice_status: dict[str, Any] | None = None
        self.device_info: dict[str, Any] = {}
        self.events: list[dict[str, Any]] = []
        self.meta = self._load_meta()
        self.map_data: dict[str, Any] | None = self._load_cached_map()
        self.path_data: dict[str, Any] | None = self._load_cached_path()
        if self.map_data:
            self.map_analytics.ensure_baseline(self.map_data, filename=self.map_data.get("file"))
            self.map_analytics.compute_diff(self.map_data, self.meta.get("rooms", []))
        if self.path_data and self.path_data.get("points"):
            self.map_analytics.ingest_path(self.path_data["points"], source_key=self.path_data.get("file"))

        self._drive_angle: float = 0.0
        self._drive_throttle: float = 0.0
        self._drive_updated_at: float = 0.0
        self._drive_last_cmd: str = "stop"
        self._drive_active: bool = False

        self._cloud_poll_sec = max(1.0, float(cloud_poll_sec))
        self._cloud_wake = threading.Event()
        self._cloud_tail_until: float = 0.0
        self._cloud_history_pending_at: float = 0.0
        self._cloud_last_sync: float | None = None
        self._cloud_last_error: str | None = None
        self._cloud_sync_count: int = 0
        self._cloud_client = TuyaCloudMapClient(
            origin=cloud_origin,
            client_id=cloud_client_id,
            client_secret=cloud_client_secret,
            device_id=device_id,
        )
        mobile_cfg = tuya_mobile if isinstance(tuya_mobile, dict) else {}
        self._mobile_client = TuyaMobileMapClient(
            device_id=device_id,
            local_key=local_key,
            sid=str(mobile_cfg.get("sid") or ""),
            ecode=str(mobile_cfg.get("ecode") or ""),
            uid=str(mobile_cfg.get("uid") or ""),
            device_id_fp=str(mobile_cfg.get("device_id_fp") or ""),
            endpoint=str(mobile_cfg.get("endpoint") or DEFAULT_MOBILE_ENDPOINT),
            mqtt_host=str(mobile_cfg.get("mqtt_host") or DEFAULT_MOBILE_MQTT_HOST),
            mqtt_port=int(mobile_cfg.get("mqtt_port") or DEFAULT_MOBILE_MQTT_PORT),
        )
        self._mobile_mqtt: TuyaMobileMqttSubscriber | None = (
            TuyaMobileMqttSubscriber(self._mobile_client, self._on_mobile_map_binary)
            if self._mobile_client.mqtt_configured
            else None
        )

        self._thread = threading.Thread(target=self._run_loop, name="tuya-lan", daemon=True)
        self._drive_thread = threading.Thread(target=self._drive_loop, name="drive-pwm", daemon=True)
        self._cloud_thread = threading.Thread(target=self._cloud_map_loop, name="tuya-cloud-map", daemon=True)

    def _load_meta(self) -> dict[str, Any]:
        default = {
            "name": "Silly",
            "model": "Sencor SRV 9185BK",
            "rooms": [
                {"id": 1, "name": "Room 1", "color": "#d6a447"},
                {"id": 2, "name": "Room 2", "color": "#45a97c"},
                {"id": 3, "name": "Room 3", "color": "#4c86e8"},
                {"id": 4, "name": "Room 4", "color": "#d9656b"},
            ],
            "objects": [],
            "activeMapFile": None,
            "activePathFile": None,
        }
        if self.meta_path.exists():
            try:
                loaded = json.loads(self.meta_path.read_text())
                default.update(loaded)
            except Exception:
                pass
        return default

    def save_meta(self) -> None:
        self.meta_path.write_text(json.dumps(self.meta, indent=2, ensure_ascii=False))

    def _load_cached_map(self) -> dict[str, Any] | None:
        active = self.meta.get("activeMapFile")
        candidates = []
        if active:
            candidates.append(self.maps_dir / active)
        candidates.extend(
            sorted(
                (p for p in self.maps_dir.glob("*.bin") if "rou" not in p.name.lower()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        )
        for path in candidates:
            if path.exists():
                try:
                    decoded = decode_lay_bin(path.read_bytes())
                    decoded["file"] = path.name
                    override = self.meta.get("roomGridOverride")
                    if (
                        isinstance(override, dict)
                        and override.get("file") == path.name
                        and override.get("width") == decoded["width"]
                        and override.get("height") == decoded["height"]
                        and isinstance(override.get("roomGridB64"), str)
                    ):
                        decoded["roomGridB64"] = override["roomGridB64"]
                    return decoded
                except Exception as exc:
                    log.warning("Failed to decode %s: %s", path.name, exc)
        return None

    def _load_cached_path(self) -> dict[str, Any] | None:
        active = self.meta.get("activePathFile")
        if active:
            p = self.maps_dir / active
            if p.exists():
                try:
                    decoded = decode_rou_bin(p.read_bytes())
                    decoded["file"] = p.name
                    return decoded
                except Exception:
                    pass
        return None

    def _has_cloud_map(self) -> bool:
        return self._mobile_client.configured or self._cloud_client.configured

    def start(self) -> None:
        self._thread.start()
        self._drive_thread.start()
        if self._mobile_mqtt is not None:
            self._mobile_mqtt.start()
        if self._has_cloud_map():
            self._cloud_wake.set()
            self._cloud_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._cloud_wake.set()
        if self._mobile_mqtt is not None:
            self._mobile_mqtt.stop()
        if self._restore_timer:
            self._restore_timer.cancel()
            self._restore_timer = None
        self.telemetry.close()
        self.map_analytics.close()

    def _is_robot_moving(self) -> bool:
        status = str(self.dps.get("5", "") or "")
        if status in MOVING_STATUSES:
            return True
        if bool(self.dps.get("1", False)) and status not in IDLE_STATUSES:
            return True
        return False

    def trigger_cloud_map_sync(self, tail_sec: float = 8.0) -> None:
        if not self._has_cloud_map():
            return
        self._cloud_tail_until = max(self._cloud_tail_until, time.monotonic() + tail_sec)
        self._cloud_wake.set()

    def _on_mobile_map_binary(self, fname: str, blob: bytes, map_path: str) -> None:
        try:
            self.save_uploaded_map(fname, blob)
            self._cloud_last_sync = time.time()
            self._cloud_last_error = None
            self._cloud_sync_count += 1
            log.info("Applied live Tuya map push %s (%s, %d bytes)", fname, map_path, len(blob))
        except Exception as exc:
            self._cloud_last_error = str(exc)
            log.warning("Failed to apply pushed map %s: %s", map_path, exc)

    def sync_cloud_map_once(self, *, include_history: bool = False) -> dict[str, Any]:
        if not self._has_cloud_map():
            return {"ok": False, "configured": False}
        try:
            if self._mobile_client.configured:
                changed = self._mobile_client.fetch_changed_binaries()
                if not changed and include_history:
                    changed = self._mobile_client.fetch_latest_history_binaries()
            else:
                changed = self._cloud_client.fetch_changed_binaries()
            applied: list[dict[str, Any]] = []
            for fname, blob in changed:
                applied.append(self.save_uploaded_map(fname, blob))
            self._cloud_last_sync = time.time()
            self._cloud_last_error = None
            self._cloud_sync_count += 1
            if not applied:
                self._broadcast({"type": "state", "data": self.snapshot()})
            return {"ok": True, "updated": applied}
        except Exception as exc:
            self._cloud_last_error = str(exc)
            log.warning("Cloud map sync failed: %s", exc)
            return {"ok": False, "error": str(exc)}

    def _cloud_map_loop(self) -> None:
        while not self._stop.is_set():
            now = time.monotonic()
            moving = self._is_robot_moving()
            in_tail = now < self._cloud_tail_until
            woke = self._cloud_wake.is_set()
            history_due = self._cloud_history_pending_at > 0.0 and now >= self._cloud_history_pending_at
            if moving or in_tail or woke or history_due:
                self._cloud_wake.clear()
                if history_due:
                    self._cloud_history_pending_at = 0.0
                self.sync_cloud_map_once(include_history=history_due)
                now = time.monotonic()
                wait_sec = self._cloud_poll_sec if (moving or now < self._cloud_tail_until) else 30.0
            else:
                wait_sec = 30.0
            if self._cloud_history_pending_at > 0.0:
                wait_sec = min(wait_sec, max(0.5, self._cloud_history_pending_at - time.monotonic()))
            self._cloud_wake.wait(timeout=wait_sec)

    def request_map_sync(self) -> dict[str, Any]:
        res = self.set_dp(16, "get_both")
        if self._mobile_client.configured:
            try:
                self._mobile_client.publish_dps({"16": "get_both"})
            except Exception as exc:
                log.debug("Cloud DP 16 publish failed: %s", exc)
        if self._has_cloud_map():
            self.trigger_cloud_map_sync(tail_sec=6.0)
        return res

    def _best_robot_xy(self) -> tuple[int, int]:
        pts = (self.path_data or {}).get("points") or []
        if pts:
            last = pts[-1]
            return int(last["x"]), int(last["y"])
        if self.active_target and self.active_target.get("kind") == "spot":
            return int(self.active_target["x"]), int(self.active_target["y"])
        if self.map_data:
            return int(self.map_data.get("chargerX", 0)), int(self.map_data.get("chargerY", 0))
        return 0, 0

    def subscribe(self, loop: asyncio.AbstractEventLoop, cb: Callable[[dict[str, Any]], Any]) -> None:
        self._listeners.add((loop, cb))

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, cb: Callable[[dict[str, Any]], Any]) -> None:
        self._listeners.discard((loop, cb))

    def _broadcast(self, payload: dict[str, Any]) -> None:
        for loop, cb in list(self._listeners):
            try:
                loop.call_soon_threadsafe(cb, payload)
            except Exception:
                self._listeners.discard((loop, cb))

    def _record_event(self, kind: str, detail: Any) -> None:
        entry = {"ts": time.time(), "kind": kind, "detail": detail}
        self.events.append(entry)
        if len(self.events) > 80:
            self.events = self.events[-80:]

    def _apply_dps(self, incoming: dict[str, Any]) -> None:
        prev_status = str(self.dps.get("5", "") or "")
        prev_dust_sw = bool(self.dps.get("38", False))
        prev_fault_bits = int(self.dps.get("28", 0) or 0)
        changed = {}
        for k, v in incoming.items():
            ks = str(k)
            if self.dps.get(ks) != v:
                changed[ks] = v
            self.dps[ks] = v
            if ks == "15" and isinstance(v, str):
                walls = decode_virtual_walls_0x13(v)
                if walls is not None:
                    self.walls = walls
                spot = decode_spot_clean_0x17(v)
                if spot is not None:
                    self.active_target = {"kind": "spot", "x": spot["x"], "y": spot["y"], "ts": time.time()}
                rc = decode_room_clean_0x15(v)
                if rc is not None:
                    self.active_target = {"kind": "rooms", "roomIds": rc["roomIds"], "count": rc["count"], "ts": time.time()}
                zc = decode_zone_clean_0x29(v)
                if zc is not None:
                    self.active_target = {"kind": "zones", "zones": zc["zones"], "count": zc["count"], "ts": time.time()}
                split_res = decode_partition_division_0x1d(v)
                if split_res is not None:
                    log.info("Partition split ACK (0x1d): %s", split_res)
                    with self._partition_cond:
                        self._partition_seq += 1
                        self._partition_event = ("split", split_res)
                        self._partition_cond.notify_all()
                merge_res = decode_partition_merge_0x1f(v)
                if merge_res is not None:
                    log.info("Partition merge ACK (0x1f): %s", merge_res)
                    with self._partition_cond:
                        self._partition_seq += 1
                        self._partition_event = ("merge", merge_res)
                        self._partition_cond.notify_all()
            elif ks == "35" and isinstance(v, str):
                vs = decode_voice_0x35(v)
                if vs is not None:
                    with self._voice_cond:
                        self.voice_status = vs
                        self._voice_cond.notify_all()
            elif ks == "34" and isinstance(v, str):
                try:
                    self.device_info = json.loads(base64.b64decode(v).decode("utf-8"))
                except Exception:
                    pass
            elif ks == "5":
                if v in IDLE_STATUSES:
                    if self.active_target and (time.time() - self.active_target.get("ts", 0)) > 2.5:
                        self.active_target = None
                else:
                    with self._silent_goto_lock:
                        if self._silent_goto_restore is not None:
                            self._silent_goto_saw_moving = True
        self.last_seen = time.time()
        self.state_seq += 1
        if changed:
            self.telemetry.record_dps(changed, self.dps, active_target=self.active_target)
            new_fault_bits = int(self.dps.get("28", 0) or 0)
            added_faults = decode_faults(new_fault_bits & ~prev_fault_bits)
            if added_faults:
                rx, ry = self._best_robot_xy()
                for flt in added_faults:
                    sev = "error" if flt in ("collision_stuck", "wheel_trap", "trapped", "pick_up", "forbid_area") else "warn"
                    heat = 3.5 if flt in ("collision_stuck", "wheel_trap", "trapped") else 1.5
                    self.map_analytics.record_event(
                        "pickup" if flt == "pick_up" else "fault",
                        flt.replace("_", " "),
                        rx,
                        ry,
                        severity=sev,
                        detail={"fault": flt},
                        add_fault_heat=heat,
                    )
            named = {DP_NAMES.get(k, f"dp_{k}"): v for k, v in changed.items()}
            self._record_event("dp", named)
            new_status = str(self.dps.get("5", "") or "")
            if "5" in changed:
                if new_status in MOVING_STATUSES:
                    self.trigger_cloud_map_sync(tail_sec=12.0)
                elif prev_status in MOVING_STATUSES:
                    if self._mobile_client.configured:
                        self._cloud_history_pending_at = time.monotonic() + 8.0
                    self.trigger_cloud_map_sync(tail_sec=12.0)
            if "5" in changed and new_status in IDLE_STATUSES:
                to_restore: dict[str, Any] | None = None
                with self._silent_goto_lock:
                    if self._silent_goto_restore and (
                        self._silent_goto_saw_moving or (time.monotonic() - self._silent_goto_started_at) > 4.0
                    ):
                        to_restore = dict(self._silent_goto_restore)
                        self._silent_goto_restore = None
                        self._silent_goto_saw_moving = False
                if to_restore:
                    threading.Thread(
                        target=self._restore_silent_goto_settings,
                        args=(to_restore,),
                        name="silent-goto-restore",
                        daemon=True,
                    ).start()
            new_dust_sw = bool(self.dps.get("38", False))
            dust_turbine_stopped = (
                "dust" in prev_status.lower() and "128" in changed
            )
            dust_finished = (
                dust_turbine_stopped
                or ("dust" in prev_status.lower() and "dust" not in new_status.lower())
                or (prev_dust_sw and not new_dust_sw and "38" in changed)
            )
            if dust_finished and (time.time() - self._last_dust_yay_ts) > 8.0:
                if self._dust_yay_preloaded:
                    self._dust_yay_preloaded = False
                    self._last_dust_yay_ts = time.time()
                    log.info("Dust turbine finished (%s -> %s), firing preloaded Q010 celebration", prev_status, new_status)
                    threading.Thread(target=self._fire_preloaded_dust_yay, name="dust-yay-fast", daemon=True).start()
                elif self._has_custom_dust_celebration():
                    self._last_dust_yay_ts = time.time()
                    log.info("Dust collection finished (%s -> %s), playing Q010 celebration", prev_status, new_status)
                    threading.Thread(target=self._play_dust_done_celebration, name="dust-yay", daemon=True).start()

    def _has_custom_dust_celebration(self) -> bool:
        q010 = next((c for c in self.voice_studio.state.get("cues", []) if c["id"] == "Q010"), None)
        return bool(
            self.voice_studio.state.get("sourceArchive") == "maxim_18_memes.tar.gz"
            or (q010 and q010.get("source") == "custom" and not q010.get("muted"))
        )

    def _has_custom_dust_intro(self) -> bool:
        q080 = next((c for c in self.voice_studio.state.get("cues", []) if c["id"] == "Q080"), None)
        return bool(
            self.voice_studio.state.get("sourceArchive") == "maxim_18_memes.tar.gz"
            or (q080 and q080.get("source") == "custom" and not q080.get("muted"))
        )

    def _schedule_restore(self, delay: float) -> None:
        self._cancel_restore_timer()
        timer = threading.Timer(delay, self._restore_full_voice_pack)
        timer.daemon = True
        self._restore_timer = timer
        timer.start()

    def _fire_preloaded_dust_yay(self) -> None:
        try:
            self.set_dp(11, True, nowait=True)
            self._schedule_restore(6.0)
        except Exception as exc:
            log.warning("Failed to fire preloaded dust celebration: %s", exc)

    def _play_dust_done_celebration(self) -> None:
        try:
            self.play_cue_on_robot("Q010")
        except Exception as exc:
            log.warning("Failed to play post-dust celebration: %s", exc)

    def start_dust_collection(self) -> dict[str, Any]:
        if not self._has_custom_dust_intro():
            return self.set_dp(38, True)
        with self._play_lock:
            self._cancel_restore_timer()
            self._dust_yay_preloaded = False
            q080_path = self.voice_studio.cue_path("Q080")
            if not q080_path.exists() or q080_path.stat().st_size == 0:
                return self.set_dp(38, True)
            silence = self.voice_studio.silence_mp3_bytes()
            intro_entries = {"./Q045.mp3": q080_path.read_bytes(), "./Q080.mp3": silence}
            q166_path = self.voice_studio.cue_path("Q166")
            if q166_path.exists() and q166_path.stat().st_size > 0:
                intro_entries["./Q166.mp3"] = q166_path.read_bytes()
            intro_pack = self.voice_studio.build_overlay_pack(intro_entries)
            vid = intro_pack["voiceId"]
            self._ephemeral_voice_ids.add(vid)
            self._voice_swapped = True
            self.install_voice_file(intro_pack["file"], voice_id=vid, nowait=True)
            vs = self._wait_voice_ready(vid, timeout=6.0)
            if vs.get("status") == 3:
                self.set_dp(11, True, nowait=True)
                time.sleep(max(0.4, min(3.5, intro_pack["durationSec"] - 0.35)))

            res = self.set_dp(38, True)

            if self._has_custom_dust_celebration():
                q010_path = self.voice_studio.cue_path("Q010")
                if q010_path.exists() and q010_path.stat().st_size > 0:
                    deadline = time.monotonic() + 2.5
                    entered_dust = "dust" in str(self.dps.get("5", "") or "").lower()
                    while not entered_dust and time.monotonic() < deadline:
                        time.sleep(0.1)
                        entered_dust = "dust" in str(self.dps.get("5", "") or "").lower()
                    if entered_dust:
                        yay_pack = self.voice_studio.build_overlay_pack(
                            {
                                "./Q045.mp3": q010_path.read_bytes(),
                                "./Q014.mp3": silence,
                                "./Q165.mp3": silence,
                            }
                        )
                        yvid = yay_pack["voiceId"]
                        self._ephemeral_voice_ids.add(yvid)
                        self.install_voice_file(yay_pack["file"], voice_id=yvid, nowait=True)
                        yvs = self._wait_voice_ready(yvid, timeout=6.0)
                        if yvs.get("status") == 3:
                            self._dust_yay_preloaded = True
                            self._schedule_restore(45.0)
                            return res
            self._schedule_restore(4.0)
            return res

    def _connect_and_sync(self) -> tinytuya.Device:
        dev = tinytuya.Device(self.device_id, self.ip, self.local_key, version=self.version)
        dev.set_socketPersistent(True)
        dev.set_socketRetryLimit(1)
        dev.set_socketTimeout(3.0)
        st = dev.status()
        if not isinstance(st, dict) or "dps" not in st:
            raise ConnectionError(f"Unexpected status response: {st}")
        self._apply_dps(st["dps"])
        try:
            dev.set_value(16, "get_both", nowait=True)
            dev.set_socketTimeout(0.4)
            resp = dev.receive()
            if isinstance(resp, dict) and "dps" in resp:
                self._apply_dps(resp["dps"])
        except Exception:
            pass
        dev.set_socketTimeout(0.18)
        return dev

    def _execute_on_socket(self, dev: tinytuya.Device, mapping: dict[str, Any], wait_ack: bool) -> dict[str, Any]:
        dev.set_multiple_values(mapping, nowait=True)
        self._record_event("cmd", {DP_NAMES.get(str(k), f"dp_{k}"): v for k, v in mapping.items()})
        if not wait_ack:
            return {"ok": True}
        deadline = time.monotonic() + 1.2
        got_dps = False
        while time.monotonic() < deadline:
            msg = dev.receive()
            if isinstance(msg, dict) and "dps" in msg:
                self._apply_dps(msg["dps"])
                got_dps = True
                if all(str(k) in msg["dps"] for k in mapping):
                    break
            elif isinstance(msg, dict) and msg.get("Error"):
                raise ConnectionError(str(msg))
            elif got_dps:
                break
        self._broadcast({"type": "state", "data": self.snapshot()})
        return {"ok": True}

    def _drain_queue_error(self, err: Exception) -> None:
        while True:
            try:
                _, _, fut = self._cmd_queue.get_nowait()
                if not fut.done():
                    fut.set_exception(err)
            except queue.Empty:
                break

    def _run_loop(self) -> None:
        last_hb = 0.0
        while not self._stop.is_set():
            try:
                if self._dev is None:
                    self._dev = self._connect_and_sync()
                    self.connected = True
                    self.last_error = None
                    last_hb = time.monotonic()
                    self._record_event("link", "connected")
                    self._broadcast({"type": "state", "data": self.snapshot()})

                while not self._stop.is_set():
                    try:
                        mapping, wait_ack, fut = self._cmd_queue.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        res = self._execute_on_socket(self._dev, mapping, wait_ack)
                        if not fut.done():
                            fut.set_result(res)
                    except Exception as cmd_exc:
                        if not fut.done():
                            fut.set_exception(cmd_exc)
                        raise

                now = time.monotonic()
                if now - last_hb >= 12.0:
                    self._dev.heartbeat(nowait=True)
                    last_hb = now

                msg = self._dev.receive()
                if isinstance(msg, dict) and "dps" in msg:
                    self._apply_dps(msg["dps"])
                    self._broadcast({"type": "state", "data": self.snapshot()})
                elif isinstance(msg, dict) and msg.get("Error"):
                    raise ConnectionError(str(msg))
            except Exception as exc:
                self.connected = False
                self.last_error = str(exc)
                self._drain_queue_error(ConnectionError("Vacuum not connected over LAN"))
                if self._dev:
                    try:
                        self._dev.close()
                    except Exception:
                        pass
                    self._dev = None
                self._broadcast({"type": "state", "data": self.snapshot()})
                self._stop.wait(2.0)

        if self._dev:
            try:
                self._dev.close()
            except Exception:
                pass
            self._dev = None

    def _drive_loop(self) -> None:
        cycle_sec = 0.56
        cycle_start = time.monotonic()
        last_send = 0.0
        while not self._stop.is_set():
            with self._drive_lock:
                active = self._drive_active
                angle = self._drive_angle
                throttle = self._drive_throttle
                updated_at = self._drive_updated_at
                last_cmd = self._drive_last_cmd

            now = time.monotonic()
            if not active:
                self._stop.wait(0.06)
                continue

            if now - updated_at > 1.25 or throttle <= 0.08:
                with self._drive_lock:
                    self._drive_active = False
                    self._drive_throttle = 0.0
                    self._drive_last_cmd = "stop"
                try:
                    self.set_dp(12, "stop", nowait=True)
                except Exception:
                    pass
                continue

            phase = ((now - cycle_start) % cycle_sec) / cycle_sec
            cmd = compute_steering_step(angle, throttle, phase)
            repeat_interval = 0.36 if cmd == last_cmd else 0.0
            if cmd != last_cmd or (now - last_send) >= repeat_interval:
                try:
                    self.set_dp(12, cmd, nowait=True)
                    with self._drive_lock:
                        self._drive_last_cmd = cmd
                    last_send = now
                except Exception:
                    pass
            self._stop.wait(0.05)

    def _submit_dps(self, mapping: dict[str, Any], nowait: bool = False) -> dict[str, Any]:
        if not self.connected:
            raise ConnectionError("Vacuum not connected over LAN")
        fut: Future[dict[str, Any]] = Future()
        self._cmd_queue.put(({str(k): v for k, v in mapping.items()}, not nowait, fut))
        if nowait:
            return {"ok": True}
        return fut.result(timeout=4.0)

    def set_drive_vector(self, angle_deg: float, throttle: float) -> dict[str, Any]:
        clamped_angle = max(-90.0, min(90.0, float(angle_deg)))
        clamped_throttle = max(0.0, min(1.0, float(throttle)))
        now = time.monotonic()
        with self._drive_lock:
            self._drive_angle = clamped_angle
            self._drive_throttle = clamped_throttle
            self._drive_updated_at = now
            if clamped_throttle <= 0.08:
                self._drive_active = False
                self._drive_last_cmd = "stop"
            else:
                self._drive_active = True
        if clamped_throttle <= 0.08:
            return self.set_dp(12, "stop", nowait=True)
        step = compute_steering_step(clamped_angle, clamped_throttle, 0.0)
        return {"ok": True, "angle": clamped_angle, "throttle": clamped_throttle, "step": step}

    def _is_actively_cleaning(self) -> bool:
        return bool(self.dps.get("1", False)) or str(self.dps.get("5", "") or "") in ACTIVE_CLEANING_STATUSES

    def _drop_silent_goto_keys(self, keys: set[str]) -> None:
        relevant = keys.intersection(SILENT_GOTO_DPS)
        if not relevant:
            return
        with self._silent_goto_lock:
            if not self._silent_goto_restore:
                return
            for k in relevant:
                self._silent_goto_restore.pop(k, None)
            if not self._silent_goto_restore:
                self._silent_goto_restore = None
                self._silent_goto_saw_moving = False

    def _consume_silent_goto_restore(self) -> dict[str, Any]:
        with self._silent_goto_lock:
            saved = self._silent_goto_restore
            self._silent_goto_restore = None
            self._silent_goto_saw_moving = False
        return dict(saved) if saved else {}

    def _restore_silent_goto_settings(self, to_restore: dict[str, Any]) -> None:
        if not to_restore or self._stop.is_set() or not self.connected:
            return
        try:
            log.info("Silent goto finished, restoring settings: %s", to_restore)
            self.set_dps(to_restore)
        except Exception as exc:
            log.warning("Failed to restore settings after silent goto: %s", exc)

    def set_dp(self, dp_id: int | str, value: Any, nowait: bool = False) -> dict[str, Any]:
        key = str(dp_id)
        if not self._applying_silent_goto:
            self._drop_silent_goto_keys({key})
        return self._submit_dps({key: value}, nowait=nowait)

    def set_dps(self, mapping: dict[str, Any]) -> dict[str, Any]:
        if not self._applying_silent_goto:
            self._drop_silent_goto_keys({str(k) for k in mapping})
        return self._submit_dps(mapping, nowait=False)

    def start_clean(self, mode: str = "smart") -> dict[str, Any]:
        self.active_target = {"kind": mode, "ts": time.time()}
        restore = self._consume_silent_goto_restore()
        return self.set_dps({**restore, "4": mode, "1": True})

    def stop_clean(self) -> dict[str, Any]:
        self.active_target = None
        restore = self._consume_silent_goto_restore()
        if restore:
            return self.set_dps({**restore, "1": False})
        return self.set_dp(1, False)

    def return_dock(self) -> dict[str, Any]:
        self.active_target = {"kind": "dock", "ts": time.time()}
        return self.set_dp(3, True)

    def clean_rooms(self, room_ids: list[int], count: int = 1) -> dict[str, Any]:
        frame = encode_room_clean_0x14(room_ids, count=count)
        self.active_target = {"kind": "rooms", "roomIds": room_ids, "count": count, "ts": time.time()}
        restore = self._consume_silent_goto_restore()
        return self.set_dps({**restore, "4": "select_room", "15": frame, "1": True})

    def clean_zones(self, zones: list[dict[str, int]], count: int = 1) -> dict[str, Any]:
        frame = encode_zone_clean_0x28(zones, count=count)
        self.active_target = {"kind": "zones", "zones": zones, "count": count, "ts": time.time()}
        restore = self._consume_silent_goto_restore()
        return self.set_dps({**restore, "4": "zone", "15": frame, "1": True})

    def goto_spot(self, x: int, y: int, *, silent: bool | None = None) -> dict[str, Any]:
        effective_silent = (not self._is_actively_cleaning()) if silent is None else bool(silent)
        frame = encode_spot_clean_0x16(x, y)
        self.active_target = {"kind": "spot", "x": x, "y": y, "ts": time.time()}
        dps: dict[str, Any] = {"4": "pose", "15": frame}
        created_restore = False
        if effective_silent:
            with self._silent_goto_lock:
                if self._silent_goto_restore is None:
                    saved = {
                        k: self.dps[k]
                        for k, target in SILENT_GOTO_DPS.items()
                        if k in self.dps and self.dps[k] != target
                    }
                    if saved:
                        self._silent_goto_restore = saved
                        created_restore = True
                self._silent_goto_saw_moving = False
                self._silent_goto_started_at = time.monotonic()
            dps.update(
                {
                    k: target
                    for k, target in SILENT_GOTO_DPS.items()
                    if k not in self.dps or self.dps[k] != target
                }
            )
        self._applying_silent_goto = effective_silent
        try:
            return self.set_dps(dps)
        except Exception:
            if created_restore:
                with self._silent_goto_lock:
                    self._silent_goto_restore = None
                    self._silent_goto_saw_moving = False
            raise
        finally:
            self._applying_silent_goto = False

    def enriched_objects(self) -> list[dict[str, Any]]:
        rooms = self.meta.get("rooms", [])
        out: list[dict[str, Any]] = []
        for raw in self.meta.get("objects", []):
            try:
                norm = normalize_object(raw, keep_id=raw.get("id"))
                out.append(enrich_object(norm, self.map_data, rooms))
            except Exception:
                continue
        return out

    def add_map_object(self, raw: dict[str, Any]) -> dict[str, Any]:
        norm = normalize_object(raw)
        objs = list(self.meta.get("objects", []))
        objs.append(norm)
        self.meta["objects"] = objs
        self.save_meta()
        self._broadcast({"type": "state", "data": self.snapshot()})
        return enrich_object(norm, self.map_data, self.meta.get("rooms", []))

    def update_map_object(self, obj_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        objs = list(self.meta.get("objects", []))
        for idx, cur in enumerate(objs):
            if cur.get("id") == obj_id:
                merged = {**cur, **patch}
                norm = normalize_object(merged, keep_id=obj_id)
                objs[idx] = norm
                self.meta["objects"] = objs
                self.save_meta()
                self._broadcast({"type": "state", "data": self.snapshot()})
                return enrich_object(norm, self.map_data, self.meta.get("rooms", []))
        raise KeyError(f"Unknown object id: {obj_id}")

    def delete_map_object(self, obj_id: str) -> bool:
        objs = list(self.meta.get("objects", []))
        kept = [o for o in objs if o.get("id") != obj_id]
        if len(kept) == len(objs):
            raise KeyError(f"Unknown object id: {obj_id}")
        self.meta["objects"] = kept
        self.save_meta()
        self._broadcast({"type": "state", "data": self.snapshot()})
        return True

    def tap_status_snapshot(self) -> dict[str, Any]:
        p = self.data_dir / "tap_status.json"
        if not p.exists():
            return {"active": False, "installed": False}
        try:
            data = json.loads(p.read_text())
        except Exception:
            return {"active": False, "installed": True}
        updated_at = float(data.get("updatedAt", 0) or 0)
        stale = (time.time() - updated_at) > 20.0
        data["installed"] = True
        data["active"] = bool(data.get("active")) and not stale
        data["stale"] = stale
        return data

    def analytics_snapshot(self) -> dict[str, Any]:
        payload = self.telemetry.analytics_payload(self.dps)
        layers = self.map_analytics.layers_payload()
        payload["mapLayers"] = {
            "heatmapCells": len(layers["heatmap"]),
            "hotspots": layers["hotspots"],
            "events": layers["events"][:25],
            "dynamicObjects": layers["diff"].get("added", []),
            "baseline": layers["baseline"],
        }
        payload["tap"] = self.tap_status_snapshot()
        return payload

    def map_layers_snapshot(self) -> dict[str, Any]:
        return self.map_analytics.layers_payload()

    def set_map_baseline(self) -> dict[str, Any]:
        if not self.map_data:
            raise ValueError("No map loaded")
        info = self.map_analytics.set_baseline(self.map_data, filename=self.map_data.get("file"))
        self._broadcast({"type": "state", "data": self.snapshot()})
        return info

    def clear_map_heatmap(self) -> None:
        self.map_analytics.clear_heatmap()
        self._broadcast({"type": "state", "data": self.snapshot()})

    def _wait_partition_ack(self, expected_kind: str, after_seq: int, timeout: float = 5.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        with self._partition_cond:
            while True:
                if (
                    self._partition_seq > after_seq
                    and self._partition_event is not None
                    and self._partition_event[0] == expected_kind
                ):
                    return dict(self._partition_event[1])
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"Robot did not confirm room {expected_kind} within {timeout:.1f}s")
                self._partition_cond.wait(timeout=rem)

    def _wait_for_map_update(self, after_map_seq: int, timeout: float = 2.2) -> bool:
        deadline = time.monotonic() + timeout
        with self._map_cond:
            while True:
                if self._map_seq > after_map_seq:
                    return True
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._map_cond.wait(timeout=rem)

    def _bump_map_seq(self) -> int:
        with self._map_cond:
            self._map_seq += 1
            self._map_cond.notify_all()
            return self._map_seq

    def split_room(self, room_id: int, x1: int, y1: int, x2: int, y2: int) -> dict[str, Any]:
        if not self.map_data:
            raise ValueError("No map loaded")
        existing_ids = {int(r["id"]) for r in self.meta.get("rooms", [])}
        plan = plan_room_split(self.map_data, existing_ids, int(room_id), int(x1), int(y1), int(x2), int(y2))
        line = plan["line"]
        with self._partition_cond:
            start_seq = self._partition_seq
        with self._map_cond:
            prev_map_seq = self._map_seq

        frame = encode_partition_division_0x1c(int(room_id), line["x1"], line["y1"], line["x2"], line["y2"])
        self.set_dp(15, frame)
        ack = self._wait_partition_ack("split", start_seq, timeout=5.0)
        if not ack.get("success"):
            raise ValueError(f"Robot rejected room split (code={ack.get('ret')})")

        try:
            self.set_dp(16, "get_both", nowait=True)
            self.trigger_cloud_map_sync(tail_sec=6.0)
        except Exception:
            pass
        if self._wait_for_map_update(prev_map_seq, timeout=2.2):
            return {"ok": True, "source": "robot", "rooms": self.rooms_with_areas()}

        self.map_data["roomGridB64"] = plan["roomGridB64"]
        new_id = int(plan["newRoomId"])
        rooms = [dict(r) for r in self.meta.get("rooms", [])]
        for r in rooms:
            if int(r["id"]) == int(room_id):
                r["areaM2"] = plan["keepAreaM2"]
        new_color = pick_room_color({str(r.get("color", "")) for r in rooms}, new_id)
        rooms.append({"id": new_id, "name": f"Room {new_id}", "color": new_color, "areaM2": plan["newAreaM2"]})
        self.meta["rooms"] = rooms
        self.meta["roomGridOverride"] = {
            "file": self.map_data.get("file"),
            "width": self.map_data["width"],
            "height": self.map_data["height"],
            "roomGridB64": plan["roomGridB64"],
        }
        self.save_meta()
        self._bump_map_seq()
        self._broadcast({"type": "state", "data": self.snapshot()})
        return {
            "ok": True,
            "source": "local",
            "newRoomId": new_id,
            "line": line,
            "rooms": self.rooms_with_areas(),
        }

    def merge_rooms(self, room_ids: list[int]) -> dict[str, Any]:
        if not self.map_data:
            raise ValueError("No map loaded")
        uniq = list(dict.fromkeys(int(r) for r in room_ids))
        if len(uniq) != 2:
            raise ValueError("Select exactly two adjacent rooms to merge")
        plan = plan_room_merge(self.map_data, uniq[0], uniq[1])
        keep_id = int(plan["keepId"])
        drop_id = int(plan["dropId"])
        with self._partition_cond:
            start_seq = self._partition_seq
        with self._map_cond:
            prev_map_seq = self._map_seq

        frame = encode_partition_merge_0x1e([keep_id, drop_id])
        self.set_dp(15, frame)
        ack = self._wait_partition_ack("merge", start_seq, timeout=5.0)
        if not ack.get("success"):
            raise ValueError(f"Robot rejected room merge (code={ack.get('ret')})")

        try:
            self.set_dp(16, "get_both", nowait=True)
            self.trigger_cloud_map_sync(tail_sec=6.0)
        except Exception:
            pass
        if self._wait_for_map_update(prev_map_seq, timeout=2.2):
            return {"ok": True, "source": "robot", "rooms": self.rooms_with_areas()}

        self.map_data["roomGridB64"] = plan["roomGridB64"]
        rooms = [dict(r) for r in self.meta.get("rooms", []) if int(r["id"]) != drop_id]
        for r in rooms:
            if int(r["id"]) == keep_id:
                r["areaM2"] = plan["mergedAreaM2"]
        self.meta["rooms"] = rooms
        self.meta["roomGridOverride"] = {
            "file": self.map_data.get("file"),
            "width": self.map_data["width"],
            "height": self.map_data["height"],
            "roomGridB64": plan["roomGridB64"],
        }
        self.save_meta()
        self._bump_map_seq()
        self._broadcast({"type": "state", "data": self.snapshot()})
        return {
            "ok": True,
            "source": "local",
            "keepId": keep_id,
            "dropId": drop_id,
            "rooms": self.rooms_with_areas(),
        }

    def _send_split_and_wait(self, room_id: int, line: dict[str, int], timeout: float = 5.0) -> dict[str, Any]:
        with self._partition_cond:
            seq = self._partition_seq
        log.info("Sending 0x1c split room=%s line=%s", room_id, line)
        self.set_dp(15, encode_partition_division_0x1c(room_id, line["x1"], line["y1"], line["x2"], line["y2"]))
        try:
            return self._wait_partition_ack("split", seq, timeout=timeout)
        except Exception:
            return {"success": False, "ret": -1}

    def move_room_wall(
        self,
        room_id_a: int,
        room_id_b: int,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        orig_line: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        if not self.map_data:
            raise ValueError("No map loaded")
        existing_rooms = [dict(r) for r in self.meta.get("rooms", [])]
        existing_by_id = {int(r["id"]): r for r in existing_rooms}
        plan = plan_move_room_wall(
            self.map_data,
            set(existing_by_id),
            int(room_id_a),
            int(room_id_b),
            int(x1),
            int(y1),
            int(x2),
            int(y2),
        )
        keep_id = int(plan["keepId"])
        drop_id = int(plan["dropId"])
        new_id = int(plan["newRoomId"])
        line = plan["line"]

        with self._partition_cond:
            merge_seq = self._partition_seq
        log.info("Sending 0x1e merge rooms=%s", [keep_id, drop_id])
        self.set_dp(15, encode_partition_merge_0x1e([keep_id, drop_id]))
        merge_ack = self._wait_partition_ack("merge", merge_seq, timeout=5.0)
        if not merge_ack.get("success"):
            raise ValueError(f"Robot rejected room merge (code={merge_ack.get('ret')})")

        time.sleep(0.8)

        with self._map_cond:
            prev_map_seq = self._map_seq
        robot_keep_id = keep_id
        split_ack = self._send_split_and_wait(keep_id, line, timeout=5.0)
        if not split_ack.get("success"):
            alt_ack = self._send_split_and_wait(drop_id, line, timeout=5.0)
            if alt_ack.get("success"):
                split_ack = alt_ack
                robot_keep_id = drop_id

        if not split_ack.get("success"):
            restored = False
            if orig_line:
                time.sleep(0.3)
                for candidate_id in (keep_id, drop_id):
                    rb_ack = self._send_split_and_wait(candidate_id, orig_line, timeout=4.0)
                    if rb_ack.get("success"):
                        restored = True
                        break
            if restored:
                raise ValueError("Robot rejected the new wall position; original rooms restored.")

            self.map_data["roomGridB64"] = plan["mergeRoomGridB64"]
            merged_rooms = [dict(r) for r in existing_rooms if int(r["id"]) != drop_id]
            for r in merged_rooms:
                if int(r["id"]) == keep_id:
                    r["areaM2"] = plan["mergedAreaM2"]
            self.meta["rooms"] = merged_rooms
            self.meta["roomGridOverride"] = {
                "file": self.map_data.get("file"),
                "width": self.map_data["width"],
                "height": self.map_data["height"],
                "roomGridB64": plan["mergeRoomGridB64"],
            }
            self.save_meta()
            self._bump_map_seq()
            self._broadcast({"type": "state", "data": self.snapshot()})
            raise ValueError(
                f"Robot rejected the new wall position (code={split_ack.get('ret')}) and could not restore the old wall. Draw a new split line."
            )

        try:
            self.set_dp(16, "get_both", nowait=True)
            self.trigger_cloud_map_sync(tail_sec=6.0)
        except Exception:
            pass
        if self._wait_for_map_update(prev_map_seq, timeout=1.2):
            return {"ok": True, "source": "robot", "rooms": self.rooms_with_areas()}

        grid_bytes = bytearray(base64.b64decode(plan["roomGridB64"]))
        final_keep_id = robot_keep_id
        final_new_id = new_id
        if robot_keep_id != keep_id:
            if new_id == robot_keep_id:
                final_new_id = keep_id
            for idx, v in enumerate(grid_bytes):
                if v == keep_id:
                    grid_bytes[idx] = final_keep_id
                elif v == new_id:
                    grid_bytes[idx] = final_new_id
        final_b64 = base64.b64encode(bytes(grid_bytes)).decode("ascii")
        self.map_data["roomGridB64"] = final_b64
        inherit = plan["inheritFrom"]
        keep_src = existing_by_id.get(int(inherit[keep_id]), {})
        new_src = existing_by_id.get(int(inherit[new_id]), {})

        updated_rooms = [
            dict(r) for r in existing_rooms if int(r["id"]) not in (keep_id, drop_id, final_keep_id, final_new_id)
        ]
        updated_rooms.append(
            {
                "id": final_keep_id,
                "name": keep_src.get("name") or f"Room {final_keep_id}",
                "color": keep_src.get("color") or pick_room_color({str(r.get("color", "")) for r in updated_rooms}, final_keep_id),
                "areaM2": plan["keepAreaM2"],
            }
        )
        updated_rooms.append(
            {
                "id": final_new_id,
                "name": new_src.get("name") or f"Room {final_new_id}",
                "color": new_src.get("color") or pick_room_color({str(r.get("color", "")) for r in updated_rooms}, final_new_id),
                "areaM2": plan["newAreaM2"],
            }
        )
        updated_rooms.sort(key=lambda r: int(r["id"]))
        self.meta["rooms"] = updated_rooms
        self.meta["roomGridOverride"] = {
            "file": self.map_data.get("file"),
            "width": self.map_data["width"],
            "height": self.map_data["height"],
            "roomGridB64": final_b64,
        }
        self.save_meta()
        self._bump_map_seq()
        self._broadcast({"type": "state", "data": self.snapshot()})
        return {
            "ok": True,
            "source": "local",
            "keepId": final_keep_id,
            "newRoomId": final_new_id,
            "line": line,
            "rooms": self.rooms_with_areas(),
        }

    def set_virtual_walls(self, walls: list[dict[str, int]]) -> dict[str, Any]:
        frame = encode_virtual_walls_0x12(walls)
        res = self.set_dp(15, frame)
        self.walls = walls
        self._broadcast({"type": "state", "data": self.snapshot()})
        return res

    def save_map_slot(self, slot: int = 1) -> dict[str, Any]:
        return self.set_dp(15, encode_save_map_0x2a(slot))

    def delete_map_slot(self, map_id: int) -> dict[str, Any]:
        return self.set_dp(15, encode_delete_map_0x2c(map_id))

    def import_map_file(self, filename: str, map_id: int = 1) -> dict[str, Any]:
        path = self.maps_dir / Path(filename).name
        if not path.exists():
            raise FileNotFoundError(filename)
        url = f"{self.public_base_url}/files/maps/{path.name}"
        return self.set_dp(15, encode_use_map_0x2e(map_id, url))

    def install_voice_file(self, filename: str, voice_id: int = 99, nowait: bool = False) -> dict[str, Any]:
        path = self.voices_dir / Path(filename).name
        if not path.exists():
            raise FileNotFoundError(filename)
        md5_hex = hashlib.md5(path.read_bytes()).hexdigest()
        url = f"{self.public_base_url}/files/voices/{path.name}"
        return self.set_dp(35, encode_voice_0x34(voice_id, md5_hex, url), nowait=nowait)

    def _wait_voice_ready(self, voice_id: int, timeout: float = 6.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        with self._voice_cond:
            while True:
                vs = self.voice_status
                if vs and vs.get("languageId") == voice_id and vs.get("status") in (3, 4):
                    return vs
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"Robot did not finish loading voice {voice_id} within {timeout:.1f}s")
                self._voice_cond.wait(timeout=rem)

    def _cancel_restore_timer(self) -> None:
        if self._restore_timer:
            self._restore_timer.cancel()
            self._restore_timer = None

    def _restore_full_voice_pack(self) -> None:
        with self._play_lock:
            if not self._voice_swapped or self._stop.is_set() or not self.connected:
                return
            try:
                built = self.voice_studio.ensure_full_pack()
                self._ephemeral_voice_ids.add(built["voiceId"])
                self.install_voice_file(built["file"], voice_id=built["voiceId"], nowait=True)
                self._wait_voice_ready(built["voiceId"], timeout=10.0)
                self._voice_swapped = False
            except Exception as exc:
                log.warning("Failed to restore full voice pack: %s", exc)

    def _play_mp3_bytes_on_robot(self, mp3_bytes: bytes) -> dict[str, Any]:
        self._cancel_restore_timer()
        built = self.voice_studio.build_single_cue_pack(mp3_bytes, arc_name="./Q045.mp3")
        vid = built["voiceId"]
        self._ephemeral_voice_ids.add(vid)
        if len(self._ephemeral_voice_ids) > 32:
            self._ephemeral_voice_ids = set(sorted(self._ephemeral_voice_ids)[-16:])
        self._voice_swapped = True
        self.install_voice_file(built["file"], voice_id=vid, nowait=True)
        vs = self._wait_voice_ready(vid, timeout=6.0)
        if vs.get("status") != 3:
            raise RuntimeError(f"Robot rejected temporary voice clip (status={vs.get('status')})")
        self.set_dp(11, True, nowait=True)
        delay = max(3.5, built["durationSec"] + 2.0)
        timer = threading.Timer(delay, self._restore_full_voice_pack)
        timer.daemon = True
        self._restore_timer = timer
        timer.start()
        return {"voiceId": vid, "durationSec": round(built["durationSec"], 2), "status": vs}

    def play_cue_on_robot(self, cue_id: str) -> dict[str, Any]:
        with self._play_lock:
            if cue_id == "Q045" and not self._voice_swapped:
                self.set_dp(11, True)
                return {"direct": True, "cueId": cue_id}
            p = self.voice_studio.cue_path(cue_id)
            if not p.exists() or p.stat().st_size == 0:
                raise FileNotFoundError(f"Cue {cue_id} has no audio")
            return {"cueId": cue_id, **self._play_mp3_bytes_on_robot(p.read_bytes())}

    def play_audio_on_robot(self, raw_bytes: bytes) -> dict[str, Any]:
        mp3_bytes = self.voice_studio.transcode_to_mp3_bytes(raw_bytes)
        with self._play_lock:
            return self._play_mp3_bytes_on_robot(mp3_bytes)

    def say_maxim_on_robot(self, text: str, cue_id: str | None = None) -> dict[str, Any]:
        mp3_bytes = self.voice_studio.synthesize_maxim_tts(text)
        if cue_id:
            studio = self.voice_studio.set_cue_audio(cue_id, mp3_bytes)
            self._broadcast({"type": "state", "data": self.snapshot()})
            return {"cueId": cue_id, "voiceStudio": studio}
        with self._play_lock:
            return self._play_mp3_bytes_on_robot(mp3_bytes)

    def load_voice_preset(self, preset_id: str, push: bool = False) -> dict[str, Any]:
        info = self.voice_studio.load_preset(preset_id)
        if push and self.connected:
            pushed = self.build_and_install_voice_pack()
            return {**info, "pushed": pushed}
        self._broadcast({"type": "state", "data": self.snapshot()})
        return info

    def build_and_install_voice_pack(self) -> dict[str, Any]:
        with self._play_lock:
            self._cancel_restore_timer()
            self._voice_swapped = False
            built = self.voice_studio.build_pack()
            res = self.install_voice_file(built["file"], voice_id=built["voiceId"])
            self._broadcast({"type": "state", "data": self.snapshot()})
            return {"built": built, "result": res}

    def _embedded_room_areas(self) -> dict[int, float]:
        if not self.map_data:
            return {}
        return {
            int(r["id"]): float(r.get("areaM2", 0))
            for r in self.map_data.get("embeddedRooms", [])
        }

    def rooms_with_areas(self) -> list[dict[str, Any]]:
        areas = self._embedded_room_areas()
        result: list[dict[str, Any]] = []
        for room in self.meta.get("rooms", []):
            rid = int(room["id"])
            entry = dict(room)
            if "areaM2" not in entry and rid in areas:
                entry["areaM2"] = areas[rid]
            result.append(entry)
        return result

    def rename_rooms(self, updates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not updates:
            raise ValueError("rooms must be a non-empty list")
        rooms = [dict(r) for r in self.meta.get("rooms", [])]
        by_id = {int(r["id"]): r for r in rooms}
        for upd in updates:
            rid = int(upd["id"])
            new_name = str(upd.get("name", "")).strip()
            if not new_name:
                raise ValueError(f"Empty name for room {rid}")
            if len(new_name) > 48:
                raise ValueError(f"Name too long for room {rid}")
            if rid not in by_id:
                raise ValueError(f"Unknown room id {rid}")
            by_id[rid]["name"] = new_name
            color = upd.get("color")
            if isinstance(color, str) and len(color) == 7 and color.startswith("#"):
                by_id[rid]["color"] = color
        self.meta["rooms"] = rooms
        self.save_meta()
        self._broadcast({"type": "state", "data": self.snapshot()})
        return self.rooms_with_areas()

    @staticmethod
    def _is_default_room_name(name: str, rid: int) -> bool:
        cleaned = name.strip().lower()
        return cleaned in (f"room {rid}", f"room{rid}")

    def save_uploaded_map(self, filename: str, data: bytes) -> dict[str, Any]:
        safe = Path(filename).name
        if not safe.endswith(".bin"):
            safe += ".bin"
        dest = self.maps_dir / safe
        dest.write_bytes(data)
        if "rou" in safe.lower():
            decoded = decode_rou_bin(data)
            decoded["file"] = safe
            self.path_data = decoded
            self.meta["activePathFile"] = safe
            self.save_meta()
            hotspots = 0
            if not self._is_robot_moving():
                ingest = self.map_analytics.ingest_path(decoded["points"], source_key=f"{safe}:{len(data)}")
                hotspots = len(ingest["hotspots"])
            self._bump_map_seq()
            self._broadcast({"type": "state", "data": self.snapshot()})
            return {"file": safe, "kind": "path", "points": len(decoded["points"]), "hotspots": hotspots}
        decoded = decode_lay_bin(data)
        decoded["file"] = safe
        self.map_data = decoded
        self.meta["activeMapFile"] = safe
        self.meta.pop("roomGridOverride", None)
        if decoded.get("embeddedRooms"):
            palette = ["#d6a447", "#45a97c", "#4c86e8", "#d9656b", "#9b72cf", "#3aa8b0"]
            existing = {int(r["id"]): r for r in self.meta.get("rooms", [])}
            embedded_ids = {int(r["id"]) for r in decoded["embeddedRooms"]}
            unused_custom = [
                r
                for rid, r in existing.items()
                if rid not in embedded_ids and r.get("name") and not self._is_default_room_name(str(r["name"]), rid)
            ]
            merged_rooms: list[dict[str, Any]] = []
            for i, r in enumerate(decoded["embeddedRooms"]):
                rid = int(r["id"])
                area = float(r.get("areaM2", 0) or 0)
                prev = existing.get(rid)
                embedded_name = str(r.get("name") or f"Room {rid}")
                is_default_embedded = self._is_default_room_name(embedded_name, rid)
                if prev is None and is_default_embedded and unused_custom:
                    best = min(
                        unused_custom,
                        key=lambda cand: abs(float(cand.get("areaM2", 0) or 0) - area),
                    )
                    unused_custom.remove(best)
                    prev = best
                prev_name = str(prev["name"]).strip() if prev and prev.get("name") else ""
                prev_rid = int(prev["id"]) if prev else rid
                has_custom_prev = bool(prev_name) and not self._is_default_room_name(prev_name, prev_rid)
                name = prev_name if (prev_name and (is_default_embedded or has_custom_prev)) else embedded_name
                color = (prev.get("color") if prev else None) or palette[i % len(palette)]
                merged_rooms.append(
                    {
                        "id": rid,
                        "name": name,
                        "color": color,
                        "areaM2": r.get("areaM2", 0),
                    }
                )
            self.meta["rooms"] = merged_rooms
        self.save_meta()
        self.map_analytics.ensure_baseline(decoded, filename=safe)
        diff = self.map_analytics.compute_diff(decoded, self.meta.get("rooms", []))
        self._bump_map_seq()
        self._broadcast({"type": "state", "data": self.snapshot()})
        return {
            "file": safe,
            "kind": "map",
            "width": decoded["width"],
            "height": decoded["height"],
            "resolutionM": decoded["resolutionM"],
            "floorAreaM2": decoded["floorAreaM2"],
            "dynamicAdded": len(diff.get("added", [])),
            "dynamicRemoved": len(diff.get("removed", [])),
        }

    def save_uploaded_voice(self, filename: str, data: bytes) -> dict[str, Any]:
        info = self.voice_studio.import_archive(filename, data)
        self._broadcast({"type": "state", "data": self.snapshot()})
        return info

    def list_files(self) -> dict[str, list[dict[str, Any]]]:
        maps = []
        for p in sorted(self.maps_dir.glob("*.bin"), key=lambda x: x.stat().st_mtime, reverse=True):
            maps.append({"name": p.name, "size": p.stat().st_size, "mtime": p.stat().st_mtime})
        voices = []
        for p in sorted(self.voices_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.is_file() and p.name != "studio.json" and not p.name.startswith("_"):
                voices.append(
                    {
                        "name": p.name,
                        "size": p.stat().st_size,
                        "md5": hashlib.md5(p.read_bytes()).hexdigest(),
                    }
                )
        return {"maps": maps, "voices": voices}

    def snapshot(self) -> dict[str, Any]:
        consumables = {}
        for key, (dp_id, max_min) in CONSUMABLE_MAX.items():
            used = int(self.dps.get(dp_id, 0) or 0)
            rem = max(0, max_min - used)
            pct = max(0, min(100, round(rem * 100 / max_min)))
            consumables[key] = {"usedMin": used, "remainingMin": rem, "maxMin": max_min, "percent": pct}

        fault_bits = int(self.dps.get("28", 0) or 0)
        map_meta = None
        if self.map_data:
            map_meta = {
                k: v
                for k, v in self.map_data.items()
                if k not in ("pixels", "cellTypesB64", "roomGridB64")
            }
        return {
            "seq": self.state_seq,
            "connected": self.connected,
            "lastError": self.last_error,
            "lastSeen": self.last_seen,
            "name": self.meta.get("name", "Silly"),
            "model": self.meta.get("model", "Sencor SRV 9185BK"),
            "status": self.dps.get("5", "unknown"),
            "battery": int(self.dps.get("8", 0) or 0),
            "cleaning": bool(self.dps.get("1", False)),
            "paused": bool(self.dps.get("2", False)),
            "docking": bool(self.dps.get("3", False)),
            "mode": self.dps.get("4", "smart"),
            "suction": self.dps.get("9", "normal"),
            "cistern": self.dps.get("10", "middle"),
            "cleanTime": int(self.dps.get("6", 0) or 0),
            "cleanArea": int(self.dps.get("7", 0) or 0),
            "totalArea": int(self.dps.get("29", 0) or 0),
            "totalCount": int(self.dps.get("30", 0) or 0),
            "totalTime": int(self.dps.get("31", 0) or 0),
            "volume": int(self.dps.get("26", 0) or 0),
            "dnd": bool(self.dps.get("25", False)),
            "continuous": bool(self.dps.get("27", False)),
            "dustFreq": int(self.dps.get("37", 0) or 0),
            "customMode": bool(self.dps.get("39", False)),
            "mopInstalled": self.dps.get("40", "unknown") == "installed",
            "carpetBoost": bool(self.dps.get("45", False)),
            "faults": decode_faults(fault_bits),
            "consumables": consumables,
            "walls": self.walls,
            "objects": self.enriched_objects(),
            "activeTarget": self.active_target,
            "rooms": self.rooms_with_areas(),
            "offDockAlert": self.telemetry.off_dock_alert(),
            "unknownDpCount": sum(1 for k in self.dps if str(k) not in DP_NAMES),
            "voice": (
                {**self.voice_status, "ephemeral": self.voice_status.get("languageId") in self._ephemeral_voice_ids}
                if self.voice_status
                else None
            ),
            "voiceStudio": self.voice_studio.snapshot(),
            "deviceInfo": self.device_info,
            "hasRealMap": self.map_data is not None,
            "mapSeq": self._map_seq,
            "mapMeta": map_meta,
            "hasPath": self.path_data is not None,
            "cloudMap": {
                "configured": self._has_cloud_map(),
                "mode": "mobile" if self._mobile_client.configured else ("openapi" if self._cloud_client.configured else "none"),
                "origin": self._mobile_client.endpoint if self._mobile_client.configured else self._cloud_client.origin,
                "mqttConnected": bool(self._mobile_mqtt and self._mobile_mqtt.connected),
                "lastPushTs": self._mobile_mqtt.last_push_ts if self._mobile_mqtt else None,
                "lastPushPath": self._mobile_mqtt.last_push_path if self._mobile_mqtt else None,
                "lastSync": self._cloud_last_sync,
                "lastError": self._cloud_last_error or (self._mobile_mqtt.last_error if self._mobile_mqtt else None),
                "syncCount": self._cloud_sync_count,
            },
            "tapStatus": self.tap_status_snapshot(),
            "files": self.list_files(),
            "events": self.events[-20:],
        }
