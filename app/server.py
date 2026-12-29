import asyncio
import json
import logging
import os
from pathlib import Path

from aiohttp import WSMsgType, web

from app.mcp import mcp_handler
from app.vacuum import VacuumBridge

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("local-vacuum.server")

APP_DIR = Path(__file__).resolve().parent


def load_config() -> dict:
    cfg_path = Path(os.environ.get("VACUUM_CONFIG", APP_DIR.parent / "config.json"))
    cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
    cloud = cfg.get("tuya_cloud") if isinstance(cfg.get("tuya_cloud"), dict) else {}
    mobile = cfg.get("tuya_mobile") if isinstance(cfg.get("tuya_mobile"), dict) else {}
    return {
        "device_id": os.environ.get("VACUUM_DEVICE_ID", cfg.get("device_id", "")),
        "ip": os.environ.get("VACUUM_IP", cfg.get("ip", "")),
        "local_key": os.environ.get("VACUUM_LOCAL_KEY", cfg.get("local_key", "")),
        "version": float(os.environ.get("VACUUM_VERSION", cfg.get("version", 3.3))),
        "host": os.environ.get("VACUUM_HOST", cfg.get("host", "0.0.0.0")),
        "port": int(os.environ.get("VACUUM_PORT", cfg.get("port", 53420))),
        "data_dir": Path(os.environ.get("VACUUM_DATA_DIR", cfg.get("data_dir", str(APP_DIR.parent / "data")))),
        "public_base_url": os.environ.get("VACUUM_PUBLIC_URL", cfg.get("public_base_url", "http://127.0.0.1:53420")),
        "cloud_origin": os.environ.get("TUYA_CLOUD_ORIGIN", cloud.get("origin", cfg.get("cloud_origin", "https://openapi.tuyaeu.com"))),
        "cloud_client_id": os.environ.get("TUYA_CLOUD_CLIENT_ID", cloud.get("client_id", cfg.get("cloud_client_id", ""))),
        "cloud_client_secret": os.environ.get("TUYA_CLOUD_CLIENT_SECRET", cloud.get("client_secret", cfg.get("cloud_client_secret", ""))),
        "tuya_mobile": {
            "sid": os.environ.get("TUYA_MOBILE_SID", mobile.get("sid", "")),
            "ecode": os.environ.get("TUYA_MOBILE_ECODE", mobile.get("ecode", "")),
            "uid": os.environ.get("TUYA_MOBILE_UID", mobile.get("uid", "")),
            "device_id_fp": os.environ.get("TUYA_MOBILE_DEVICE_FP", mobile.get("device_id_fp", "")),
            "endpoint": os.environ.get("TUYA_MOBILE_ENDPOINT", mobile.get("endpoint", "https://a1-eu.lifeaiot.com/api.json")),
            "mqtt_host": os.environ.get("TUYA_MOBILE_MQTT_HOST", mobile.get("mqtt_host", "m1-eu.lifeaiot.com")),
            "mqtt_port": int(os.environ.get("TUYA_MOBILE_MQTT_PORT", mobile.get("mqtt_port", 8883))),
        },
    }


def build_app(bridge: VacuumBridge) -> web.Application:
    app = web.Application(client_max_size=64 * 1024 * 1024)
    app["bridge"] = bridge
    app["websockets"] = set()

    async def index(_req: web.Request) -> web.Response:
        return web.Response(text=(APP_DIR / "index.html").read_text(), content_type="text/html")

    async def api_state(_req: web.Request) -> web.Response:
        return web.json_response(bridge.snapshot())

    async def api_map(_req: web.Request) -> web.Response:
        payload = {
            "available": bridge.map_data is not None,
            "walls": bridge.walls,
            "objects": bridge.enriched_objects(),
            "rooms": bridge.rooms_with_areas(),
            "activeTarget": bridge.active_target,
            "path": bridge.path_data,
            "layers": bridge.map_layers_snapshot(),
        }
        if bridge.map_data:
            payload["map"] = {k: v for k, v in bridge.map_data.items() if k != "pixels"}
        return web.json_response(payload)

    async def api_map_layers(_req: web.Request) -> web.Response:
        return web.json_response(bridge.map_layers_snapshot())

    async def api_set_baseline(_req: web.Request) -> web.Response:
        try:
            info = bridge.set_map_baseline()
            return web.json_response({"ok": True, "baseline": info, "layers": bridge.map_layers_snapshot()})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def api_clear_heatmap(_req: web.Request) -> web.Response:
        bridge.clear_map_heatmap()
        return web.json_response({"ok": True, "layers": bridge.map_layers_snapshot()})

    async def api_analytics(_req: web.Request) -> web.Response:
        return web.json_response(bridge.analytics_snapshot())

    async def api_tap(_req: web.Request) -> web.Response:
        return web.json_response(bridge.tap_status_snapshot())

    async def api_list_objects(_req: web.Request) -> web.Response:
        return web.json_response({"objects": bridge.enriched_objects()})

    async def api_create_object(req: web.Request) -> web.Response:
        body = await req.json()
        try:
            obj = bridge.add_map_object(body)
            return web.json_response({"ok": True, "object": obj, "objects": bridge.enriched_objects()})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def api_update_object(req: web.Request) -> web.Response:
        obj_id = req.match_info["obj_id"]
        body = await req.json()
        try:
            obj = bridge.update_map_object(obj_id, body)
            return web.json_response({"ok": True, "object": obj, "objects": bridge.enriched_objects()})
        except KeyError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def api_delete_object(req: web.Request) -> web.Response:
        obj_id = req.match_info["obj_id"]
        try:
            bridge.delete_map_object(obj_id)
            return web.json_response({"ok": True, "objects": bridge.enriched_objects()})
        except KeyError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)

    async def api_command(req: web.Request) -> web.Response:
        body = await req.json()
        action = body.get("action")
        try:
            if action == "clean":
                res = await asyncio.to_thread(bridge.start_clean, body.get("mode", "smart"))
            elif action == "pause":
                res = await asyncio.to_thread(bridge.set_dp, 2, bool(body.get("paused", True)))
            elif action == "stop":
                res = await asyncio.to_thread(bridge.stop_clean)
            elif action == "dock":
                res = await asyncio.to_thread(bridge.return_dock)
            elif action == "seek":
                res = await asyncio.to_thread(bridge.set_dp, 11, True)
            elif action == "dust_now":
                res = await asyncio.to_thread(bridge.start_dust_collection)
            elif action == "dp":
                res = await asyncio.to_thread(bridge.set_dp, int(body["dp"]), body["value"])
            elif action == "joystick":
                direction = body.get("direction", "stop")
                if direction not in ("forward", "turn_left", "turn_right", "stop"):
                    return web.json_response({"error": "invalid direction"}, status=400)
                res = await asyncio.to_thread(bridge.set_dp, 12, direction, True)
            elif action == "drive_vector":
                res = await asyncio.to_thread(
                    bridge.set_drive_vector,
                    float(body.get("angle", 0.0)),
                    float(body.get("throttle", 0.0)),
                )
            elif action == "clean_rooms":
                ids = [int(x) for x in body.get("roomIds", [])]
                count = int(body.get("count", 1))
                res = await asyncio.to_thread(bridge.clean_rooms, ids, count)
            elif action == "clean_zones":
                res = await asyncio.to_thread(bridge.clean_zones, body.get("zones", []), int(body.get("count", 1)))
            elif action == "goto":
                raw_silent = body.get("silent")
                res = await asyncio.to_thread(
                    bridge.goto_spot,
                    int(body["x"]),
                    int(body["y"]),
                    silent=None if raw_silent is None else bool(raw_silent),
                )
            elif action == "set_walls":
                res = await asyncio.to_thread(bridge.set_virtual_walls, body.get("walls", []))
            elif action == "split_room":
                res = await asyncio.to_thread(
                    bridge.split_room,
                    int(body["roomId"]),
                    int(body["x1"]),
                    int(body["y1"]),
                    int(body["x2"]),
                    int(body["y2"]),
                )
            elif action == "merge_rooms":
                ids = [int(x) for x in body.get("roomIds", [])]
                res = await asyncio.to_thread(bridge.merge_rooms, ids)
            elif action == "move_room_wall":
                orig_line = body.get("origLine")
                res = await asyncio.to_thread(
                    bridge.move_room_wall,
                    int(body["roomA"]),
                    int(body["roomB"]),
                    int(body["x1"]),
                    int(body["y1"]),
                    int(body["x2"]),
                    int(body["y2"]),
                    orig_line=orig_line if isinstance(orig_line, dict) else None,
                )
            elif action == "save_map":
                res = await asyncio.to_thread(bridge.save_map_slot, int(body.get("slot", 1)))
            elif action == "delete_map":
                res = await asyncio.to_thread(bridge.delete_map_slot, int(body["mapId"]))
            elif action == "import_map":
                res = await asyncio.to_thread(bridge.import_map_file, body["file"], int(body.get("mapId", 1)))
            elif action == "install_voice":
                res = await asyncio.to_thread(bridge.install_voice_file, body["file"], int(body.get("voiceId", 99)))
            elif action == "build_push_voice":
                res = await asyncio.to_thread(bridge.build_and_install_voice_pack)
            elif action == "request_map":
                res = await asyncio.to_thread(bridge.request_map_sync)
            else:
                return web.json_response({"error": f"unknown action: {action}"}, status=400)
            return web.json_response({"ok": True, "result": res, "state": bridge.snapshot()})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def api_rooms_meta(req: web.Request) -> web.Response:
        body = await req.json()
        try:
            if isinstance(body.get("rooms"), list):
                bridge.rename_rooms(body["rooms"])
            if isinstance(body.get("name"), str) and body["name"].strip():
                bridge.meta["name"] = body["name"].strip()
                bridge.save_meta()
                bridge._broadcast({"type": "state", "data": bridge.snapshot()})
            return web.json_response({"ok": True, "rooms": bridge.rooms_with_areas(), "state": bridge.snapshot()})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def api_upload_map(req: web.Request) -> web.Response:
        reader = await req.multipart()
        part = await reader.next()
        if not part:
            return web.json_response({"error": "missing file"}, status=400)
        data = await part.read()
        info = await asyncio.to_thread(bridge.save_uploaded_map, part.filename or "lay.bin", data)
        return web.json_response({"ok": True, **info, "state": bridge.snapshot()})

    async def api_upload_voice(req: web.Request) -> web.Response:
        reader = await req.multipart()
        part = await reader.next()
        if not part:
            return web.json_response({"error": "missing file"}, status=400)
        data = await part.read()
        info = await asyncio.to_thread(bridge.save_uploaded_voice, part.filename or "voice.tar.gz", data)
        return web.json_response({"ok": True, **info, "state": bridge.snapshot()})

    async def api_upload_voice_cue(req: web.Request) -> web.Response:
        cue_id = req.match_info["cue_id"]
        reader = await req.multipart()
        part = await reader.next()
        if not part:
            return web.json_response({"error": "missing audio file"}, status=400)
        data = await part.read()
        try:
            studio = await asyncio.to_thread(bridge.voice_studio.set_cue_audio, cue_id, data)
            bridge._broadcast({"type": "state", "data": bridge.snapshot()})
            return web.json_response({"ok": True, "voiceStudio": studio, "state": bridge.snapshot()})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def api_silence_voice_cue(req: web.Request) -> web.Response:
        cue_id = req.match_info["cue_id"]
        try:
            studio = await asyncio.to_thread(bridge.voice_studio.toggle_mute_cue, cue_id)
            bridge._broadcast({"type": "state", "data": bridge.snapshot()})
            return web.json_response({"ok": True, "voiceStudio": studio, "state": bridge.snapshot()})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def api_reset_voice_cue(req: web.Request) -> web.Response:
        cue_id = req.match_info["cue_id"]
        try:
            studio = await asyncio.to_thread(bridge.voice_studio.reset_cue, cue_id)
            bridge._broadcast({"type": "state", "data": bridge.snapshot()})
            return web.json_response({"ok": True, "voiceStudio": studio, "state": bridge.snapshot()})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def api_play_voice_cue(req: web.Request) -> web.Response:
        cue_id = req.match_info["cue_id"]
        try:
            res = await asyncio.to_thread(bridge.play_cue_on_robot, cue_id)
            return web.json_response({"ok": True, "result": res, "state": bridge.snapshot()})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def api_play_arbitrary_voice(req: web.Request) -> web.Response:
        reader = await req.multipart()
        part = await reader.next()
        if not part:
            return web.json_response({"error": "missing audio file"}, status=400)
        data = await part.read()
        try:
            res = await asyncio.to_thread(bridge.play_audio_on_robot, data)
            return web.json_response({"ok": True, "result": res, "state": bridge.snapshot()})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def api_voice_tts(req: web.Request) -> web.Response:
        body = await req.json()
        text = str(body.get("text", ""))
        cue_id = body.get("cueId")
        try:
            res = await asyncio.to_thread(bridge.say_maxim_on_robot, text, cue_id)
            return web.json_response({"ok": True, "result": res, "state": bridge.snapshot()})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def api_voice_preset(req: web.Request) -> web.Response:
        body = await req.json()
        preset_id = str(body.get("preset", ""))
        push = bool(body.get("push", False))
        try:
            res = await asyncio.to_thread(bridge.load_voice_preset, preset_id, push)
            return web.json_response({"ok": True, "result": res, "state": bridge.snapshot()})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def serve_voice_cue(req: web.Request) -> web.StreamResponse:
        cue_id = req.match_info["cue_id"]
        try:
            p = bridge.voice_studio.cue_path(cue_id)
        except KeyError:
            raise web.HTTPNotFound()
        if not p.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(p)

    async def api_export_map(_req: web.Request) -> web.StreamResponse:
        active = bridge.meta.get("activeMapFile")
        if active:
            p = bridge.maps_dir / active
            if p.exists():
                return web.FileResponse(
                    p,
                    headers={"Content-Disposition": f'attachment; filename="{p.name}"'},
                )
        bundle = {
            "name": bridge.meta.get("name", "Silly"),
            "walls": bridge.walls,
            "rooms": bridge.rooms_with_areas(),
        }
        return web.json_response(
            bundle,
            headers={"Content-Disposition": 'attachment; filename="silly-map-meta.json"'},
        )

    async def serve_map_file(req: web.Request) -> web.StreamResponse:
        name = Path(req.match_info["name"]).name
        p = bridge.maps_dir / name
        if not p.exists():
            raise web.HTTPNotFound()
        log.info("Vacuum/client fetched map file %s from %s", name, req.remote)
        return web.FileResponse(p)

    async def serve_voice_file(req: web.Request) -> web.StreamResponse:
        name = Path(req.match_info["name"]).name
        p = bridge.voices_dir / name
        if not p.exists():
            raise web.HTTPNotFound()
        log.info("Vacuum/client fetched voice file %s from %s", name, req.remote)
        return web.FileResponse(p)

    async def ws_handler(req: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=25)
        await ws.prepare(req)
        app["websockets"].add(ws)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=32)

        def on_msg(payload: dict) -> None:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass

        bridge.subscribe(loop, on_msg)
        await ws.send_json({"type": "state", "data": bridge.snapshot()})

        async def sender() -> None:
            while not ws.closed:
                msg = await queue.get()
                await ws.send_json(msg)

        send_task = asyncio.create_task(sender())
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and msg.data == "ping":
                    await ws.send_str("pong")
        finally:
            send_task.cancel()
            bridge.unsubscribe(loop, on_msg)
            app["websockets"].discard(ws)
        return ws

    app.router.add_get("/", index)
    app.router.add_get("/api/state", api_state)
    app.router.add_get("/api/map", api_map)
    app.router.add_get("/api/map-layers", api_map_layers)
    app.router.add_post("/api/map/baseline", api_set_baseline)
    app.router.add_delete("/api/map/heatmap", api_clear_heatmap)
    app.router.add_get("/api/analytics", api_analytics)
    app.router.add_get("/api/tap", api_tap)
    app.router.add_get("/api/objects", api_list_objects)
    app.router.add_post("/api/objects", api_create_object)
    app.router.add_put("/api/objects/{obj_id}", api_update_object)
    app.router.add_delete("/api/objects/{obj_id}", api_delete_object)
    app.router.add_get("/api/export/map", api_export_map)
    app.router.add_post("/api/command", api_command)
    app.router.add_post("/api/rooms", api_rooms_meta)
    app.router.add_post("/api/upload/map", api_upload_map)
    app.router.add_post("/api/upload/voice", api_upload_voice)
    app.router.add_post("/api/voice/cues/{cue_id}", api_upload_voice_cue)
    app.router.add_post("/api/voice/cues/{cue_id}/silence", api_silence_voice_cue)
    app.router.add_post("/api/voice/cues/{cue_id}/reset", api_reset_voice_cue)
    app.router.add_post("/api/voice/cues/{cue_id}/play", api_play_voice_cue)
    app.router.add_post("/api/voice/play", api_play_arbitrary_voice)
    app.router.add_post("/api/voice/tts", api_voice_tts)
    app.router.add_post("/api/voice/preset", api_voice_preset)
    app.router.add_get("/api/voice/cues/{cue_id}/audio", serve_voice_cue)
    app.router.add_get("/files/maps/{name}", serve_map_file)
    app.router.add_get("/files/voices/{name}", serve_voice_file)
    app.router.add_get("/ws", ws_handler)
    app.router.add_route("POST", "/mcp", mcp_handler)
    app.router.add_route("GET", "/mcp", mcp_handler)
    app.router.add_route("DELETE", "/mcp", mcp_handler)
    return app


def main() -> None:
    cfg = load_config()
    bridge = VacuumBridge(
        device_id=cfg["device_id"],
        ip=cfg["ip"],
        local_key=cfg["local_key"],
        data_dir=cfg["data_dir"],
        public_base_url=cfg["public_base_url"],
        version=cfg["version"],
        cloud_origin=cfg["cloud_origin"],
        cloud_client_id=cfg["cloud_client_id"],
        cloud_client_secret=cfg["cloud_client_secret"],
        tuya_mobile=cfg["tuya_mobile"],
    )
    bridge.start()
    app = build_app(bridge)

    async def on_shutdown(a: web.Application) -> None:
        for ws in list(a["websockets"]):
            await ws.close()
        bridge.stop()

    app.on_shutdown.append(on_shutdown)
    web.run_app(app, host=cfg["host"], port=cfg["port"])


if __name__ == "__main__":
    main()
