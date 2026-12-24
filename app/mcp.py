import asyncio
import base64
import json
import uuid
from typing import Any

from aiohttp import web

from app.landmarks import VALID_SHAPES, resolve_object_by_name
from app.vacuum import VacuumBridge

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
SUCTION_VALUES = ["closed", "gentle", "normal", "strong", "max"]
WATER_VALUES = ["closed", "low", "middle", "high"]
CLEAN_MODES = ["smart", "wall_follow", "spiral", "chargego"]

TOOLS: list[dict[str, Any]] = [
    {
        "name": "vacuum_status",
        "description": "Get live status of the Sencor SRV 9185BK robot vacuum (Silly): online state, activity, battery, suction, water level, mop attached, carpet boost, volume, DND, faults, consumables, and recent events.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "vacuum_rooms",
        "description": "Scan the vacuum map: returns all rooms (IDs, names, areas, center, corners, bounds, sizeM), all named user-placed map objects/furniture (e.g. bed, desk, sofa — with shape, room, center, exact corners, vertices, bounds, cleanZone), map bounds, dock coordinates, and virtual walls.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "vacuum_objects",
        "description": "List, add, update, or delete named objects/furniture on the vacuum map (rect, circle, or polygon/freehand/mesh shapes). Each object exposes center, corners (topLeft/topRight/bottomLeft/bottomRight), bounds, vertices, and cleanZone coordinates.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "add", "update", "delete"]},
                "id": {"type": "string", "description": "Object ID (required for update/delete)."},
                "name": {"type": "string", "description": "Human-readable name (e.g. 'Кровать', 'Рабочий стол')."},
                "shape": {"type": "string", "enum": ["rect", "circle", "polygon"]},
                "color": {"type": "string"},
                "height": {"type": "integer", "minimum": 0, "maximum": 140},
                "x1": {"type": "integer"},
                "y1": {"type": "integer"},
                "x2": {"type": "integer"},
                "y2": {"type": "integer"},
                "cx": {"type": "integer"},
                "cy": {"type": "integer"},
                "radius": {"type": "integer", "minimum": 5},
                "points": {
                    "type": "array",
                    "minItems": 3,
                    "items": {
                        "type": "object",
                        "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}},
                        "required": ["x", "y"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vacuum_analytics",
        "description": "Get vacuum telemetry and analytics: lifetime totals, recorded cleaning runs (area, duration, min/m² load, battery drain, faults), off-dock sleep alert, battery history, and all discovered Tuya DPs (including undocumented raw DPs).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "vacuum_rename_rooms",
        "description": "Rename one or more rooms on the vacuum map.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rooms": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer", "description": "Room ID from vacuum_rooms."},
                            "name": {"type": "string", "minLength": 1, "description": "New human-readable room name."},
                        },
                        "required": ["id", "name"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["rooms"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vacuum_split_room",
        "description": "Split a room into two rooms along a cut line (x1, y1) -> (x2, y2) in Tuya map coordinates.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "room": {"anyOf": [{"type": "integer"}, {"type": "string"}], "description": "Room ID or name to split."},
                "x1": {"type": "integer"},
                "y1": {"type": "integer"},
                "x2": {"type": "integer"},
                "y2": {"type": "integer"},
            },
            "required": ["room", "x1", "y1", "x2", "y2"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vacuum_merge_rooms",
        "description": "Merge two adjacent rooms into one room by room IDs or names.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rooms": {
                    "type": "array",
                    "minItems": 2,
                    "maxItems": 2,
                    "items": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
                }
            },
            "required": ["rooms"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vacuum_clean_rooms",
        "description": "Start cleaning one or more specific rooms by ID or name, optionally setting suction, water/mopping level, carpet boost, passes (1 or 2), and speaker volume first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rooms": {
                    "type": "array",
                    "minItems": 1,
                    "description": "Room IDs (integers) or room names (case-insensitive substring match).",
                    "items": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
                },
                "passes": {"type": "integer", "minimum": 1, "maximum": 2, "default": 1},
                "suction": {"type": "string", "enum": SUCTION_VALUES},
                "water": {"type": "string", "enum": WATER_VALUES},
                "carpet_boost": {"type": "boolean"},
                "volume": {"type": "integer", "minimum": 0, "maximum": 100},
            },
            "required": ["rooms"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vacuum_clean",
        "description": "Start full-home or mode cleaning, optionally configuring suction, water/mopping level, carpet boost, and volume first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": CLEAN_MODES, "default": "smart"},
                "suction": {"type": "string", "enum": SUCTION_VALUES},
                "water": {"type": "string", "enum": WATER_VALUES},
                "carpet_boost": {"type": "boolean"},
                "volume": {"type": "integer", "minimum": 0, "maximum": 100},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "vacuum_clean_zones",
        "description": "Clean one or more rectangular zones on the map in Tuya coordinates (see vacuum_rooms for map bounds), optionally setting passes, suction, water, and carpet boost.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "zones": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "x1": {"type": "integer"},
                            "y1": {"type": "integer"},
                            "x2": {"type": "integer"},
                            "y2": {"type": "integer"},
                        },
                        "required": ["x1", "y1", "x2", "y2"],
                        "additionalProperties": False,
                    },
                },
                "passes": {"type": "integer", "minimum": 1, "maximum": 2, "default": 1},
                "suction": {"type": "string", "enum": SUCTION_VALUES},
                "water": {"type": "string", "enum": WATER_VALUES},
                "carpet_boost": {"type": "boolean"},
            },
            "required": ["zones"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vacuum_goto",
        "description": "Send the vacuum to a specific (x, y) coordinate OR by named map object/room target (e.g. 'Кровать'). Drives silently by default when not actively cleaning (turning suction, water, and carpet boost off, then restoring them on arrival).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "target": {"type": "string", "description": "Optional object name/ID or room name (resolved to its center coordinate)."},
                "silent": {"type": "boolean", "description": "Override quiet travel (defaults to true when not actively cleaning)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "vacuum_control",
        "description": "Control the vacuum: pause, resume, stop, return to dock, empty dustbin on auto-clean station (dust_now), or find robot (seek).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["pause", "resume", "stop", "dock", "dust_now", "seek"],
                }
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vacuum_settings",
        "description": "Update vacuum settings (suction, water/mopping level, speaker volume, DND, carpet boost, continuous cleaning, auto-empty dust frequency) without starting cleaning.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "suction": {"type": "string", "enum": SUCTION_VALUES},
                "water": {"type": "string", "enum": WATER_VALUES},
                "volume": {"type": "integer", "minimum": 0, "maximum": 100},
                "dnd": {"type": "boolean"},
                "carpet_boost": {"type": "boolean"},
                "continuous": {"type": "boolean"},
                "dust_freq": {"type": "integer", "minimum": 0, "maximum": 5, "description": "Auto-empty every N cleanings (0 disables auto-empty)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "vacuum_voice",
        "description": "List Silly's 87 voice cues, play any cue on the robot speaker, or speak arbitrary Russian text on the robot in Maxim's voice.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "play_cue", "say_maxim"]},
                "search": {"type": "string", "description": "Optional filter when action='list'."},
                "cue_id": {"type": "string", "description": "Cue ID (e.g. 'Q045', 'Q080') when action='play_cue'."},
                "text": {"type": "string", "description": "Text to speak in Maxim's voice when action='say_maxim'."},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
]


def _resolve_room_ids(bridge: VacuumBridge, specs: list[int | str]) -> tuple[list[int], list[dict[str, Any]]]:
    known = bridge.meta.get("rooms", [])
    by_id = {int(r["id"]): r for r in known}
    resolved_ids: list[int] = []
    resolved_objs: list[dict[str, Any]] = []
    for item in specs:
        if isinstance(item, int) and not isinstance(item, bool):
            if item not in by_id:
                avail = ", ".join(f"{r['id']}:{r['name']}" for r in known)
                raise ValueError(f"Unknown room id {item}. Available rooms: {avail}")
            if item not in resolved_ids:
                resolved_ids.append(item)
                resolved_objs.append(by_id[item])
        elif isinstance(item, str):
            needle = item.strip().lower()
            exact = [r for r in known if r["name"].strip().lower() == needle]
            matches = exact or [r for r in known if needle in r["name"].strip().lower()]
            if not matches:
                avail = ", ".join(f"{r['id']}:{r['name']}" for r in known)
                raise ValueError(f"No room matching '{item}'. Available rooms: {avail}")
            if len(matches) > 1:
                names = ", ".join(f"{r['id']}:{r['name']}" for r in matches)
                raise ValueError(f"Ambiguous room '{item}' matches: {names}")
            rid = int(matches[0]["id"])
            if rid not in resolved_ids:
                resolved_ids.append(rid)
                resolved_objs.append(matches[0])
        else:
            raise ValueError(f"Invalid room selector: {item!r}")
    return resolved_ids, resolved_objs


def _collect_setting_dps(args: dict[str, Any]) -> dict[str, Any]:
    dps: dict[str, Any] = {}
    if "suction" in args and args["suction"] is not None:
        v = str(args["suction"])
        if v not in SUCTION_VALUES:
            raise ValueError(f"Invalid suction '{v}'. Valid: {SUCTION_VALUES}")
        dps["9"] = v
    if "water" in args and args["water"] is not None:
        v = str(args["water"])
        if v not in WATER_VALUES:
            raise ValueError(f"Invalid water '{v}'. Valid: {WATER_VALUES}")
        dps["10"] = v
    if "volume" in args and args["volume"] is not None:
        v = int(args["volume"])
        if not 0 <= v <= 100:
            raise ValueError("volume must be between 0 and 100")
        dps["26"] = v
    if "dnd" in args and args["dnd"] is not None:
        dps["25"] = bool(args["dnd"])
    if "continuous" in args and args["continuous"] is not None:
        dps["27"] = bool(args["continuous"])
    if "dust_freq" in args and args["dust_freq"] is not None:
        v = int(args["dust_freq"])
        if not 0 <= v <= 5:
            raise ValueError("dust_freq must be between 0 and 5")
        dps["37"] = v
    if "carpet_boost" in args and args["carpet_boost"] is not None:
        dps["45"] = bool(args["carpet_boost"])
    return dps


def _compute_room_geometry(map_data: dict[str, Any]) -> dict[int, dict[str, Any]]:
    b64 = map_data.get("roomGridB64")
    if not b64:
        return {}
    grid = base64.b64decode(b64)
    w = int(map_data["width"])
    h = int(map_data["height"])
    ox = int(map_data["originX"])
    oy = int(map_data["originY"])
    res_m = float(map_data.get("resolutionM", 0.05))
    step = max(1, int(round(res_m * 200)))

    cells_by_room: dict[int, set[tuple[int, int]]] = {}
    for idx, rid in enumerate(grid):
        if rid <= 0 or rid == 255:
            continue
        gy, gx = divmod(idx, w)
        if gy >= h:
            break
        cells_by_room.setdefault(rid, set()).add((gx, gy))

    geom: dict[int, dict[str, Any]] = {}
    for rid, all_cells in cells_by_room.items():
        remaining = set(all_cells)
        largest: list[tuple[int, int]] = []
        while remaining:
            start = remaining.pop()
            comp = [start]
            stack = [start]
            while stack:
                cx, cy = stack.pop()
                for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                    if (nx, ny) in remaining:
                        remaining.remove((nx, ny))
                        comp.append((nx, ny))
                        stack.append((nx, ny))
            if len(comp) > len(largest):
                largest = comp

        pts = [(ox + gx * step, oy - gy * step) for gx, gy in largest]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        mean_x = sum(xs) / len(xs)
        mean_y = sum(ys) / len(ys)

        def nearest(tx: float, ty: float) -> dict[str, int]:
            bx, by = min(pts, key=lambda p: (p[0] - tx) ** 2 + (p[1] - ty) ** 2)
            return {"x": bx, "y": by}

        geom[rid] = {
            "bounds": {"minX": min_x, "maxX": max_x, "minY": min_y, "maxY": max_y},
            "sizeM": {"width": round((max_x - min_x) / 200.0, 2), "height": round((max_y - min_y) / 200.0, 2)},
            "center": nearest(mean_x, mean_y),
            "corners": {
                "topLeft": nearest(min_x, max_y),
                "topRight": nearest(max_x, max_y),
                "bottomLeft": nearest(min_x, min_y),
                "bottomRight": nearest(max_x, min_y),
            },
        }
    return geom


def _rooms_payload(bridge: VacuumBridge) -> dict[str, Any]:
    rooms = bridge.meta.get("rooms", [])
    areas: dict[int, float] = {}
    room_geom: dict[int, dict[str, Any]] = {}
    map_info: dict[str, Any] | None = None
    if bridge.map_data:
        for r in bridge.map_data.get("embeddedRooms", []):
            areas[int(r["id"])] = float(r.get("areaM2", 0))
        room_geom = _compute_room_geometry(bridge.map_data)
        ox = int(bridge.map_data["originX"])
        oy = int(bridge.map_data["originY"])
        w = int(bridge.map_data["width"])
        h = int(bridge.map_data["height"])
        res_m = float(bridge.map_data.get("resolutionM", 0.05))
        step = max(1, int(round(res_m * 200)))
        map_info = {
            "widthCells": w,
            "heightCells": h,
            "resolutionM": res_m,
            "coordUnitM": 0.005,
            "floorAreaM2": bridge.map_data.get("floorAreaM2", 0),
            "bounds": {"minX": ox, "maxX": ox + w * step, "minY": oy - h * step, "maxY": oy},
            "dock": {"x": bridge.map_data.get("chargerX"), "y": bridge.map_data.get("chargerY")},
        }
    rooms_out = []
    for r in rooms:
        rid = int(r["id"])
        entry: dict[str, Any] = {
            "id": rid,
            "name": r["name"],
            "areaM2": r.get("areaM2", areas.get(rid, 0)),
            "color": r.get("color"),
        }
        if rid in room_geom:
            entry.update(room_geom[rid])
        rooms_out.append(entry)
    layers = bridge.map_layers_snapshot()
    return {
        "name": bridge.meta.get("name", "Silly"),
        "rooms": rooms_out,
        "objects": bridge.enriched_objects(),
        "dynamicObjects": layers["diff"].get("added", []),
        "hotspots": layers["hotspots"],
        "virtualWalls": bridge.walls,
        "map": map_info,
    }


def _status_payload(bridge: VacuumBridge) -> dict[str, Any]:
    snap = bridge.snapshot()
    return {
        "name": snap["name"],
        "model": snap["model"],
        "connected": snap["connected"],
        "lastError": snap["lastError"],
        "status": snap["status"],
        "battery": snap["battery"],
        "cleaning": snap["cleaning"],
        "paused": snap["paused"],
        "docking": snap["docking"],
        "mode": snap["mode"],
        "suction": snap["suction"],
        "water": snap["cistern"],
        "mopInstalled": snap["mopInstalled"],
        "carpetBoost": snap["carpetBoost"],
        "volume": snap["volume"],
        "dnd": snap["dnd"],
        "continuous": snap["continuous"],
        "dustFreq": snap["dustFreq"],
        "cleanTimeMin": snap["cleanTime"],
        "cleanAreaM2": snap["cleanArea"],
        "totalAreaM2": snap["totalArea"],
        "totalCount": snap["totalCount"],
        "faults": snap["faults"],
        "offDockAlert": snap["offDockAlert"],
        "objectsCount": len(snap["objects"]),
        "unknownDpCount": snap["unknownDpCount"],
        "consumables": snap["consumables"],
        "activeTarget": snap["activeTarget"],
        "voice": snap["voice"],
        "recentEvents": snap["events"][-8:],
    }


def execute_tool(bridge: VacuumBridge, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "vacuum_status":
        return _status_payload(bridge)

    if name == "vacuum_rooms":
        return _rooms_payload(bridge)

    if name == "vacuum_analytics":
        return bridge.analytics_snapshot()

    if name == "vacuum_objects":
        action = str(args.get("action", "")).strip()
        if action == "list":
            return {"objects": bridge.enriched_objects()}
        if action == "add":
            obj = bridge.add_map_object(args)
            return {"ok": True, "object": obj, "objects": bridge.enriched_objects()}
        if action == "update":
            obj_id = str(args.get("id", "")).strip()
            if not obj_id:
                raise ValueError("id is required for update")
            patch = {k: v for k, v in args.items() if k not in ("action", "id") and v is not None}
            obj = bridge.update_map_object(obj_id, patch)
            return {"ok": True, "object": obj, "objects": bridge.enriched_objects()}
        if action == "delete":
            obj_id = str(args.get("id", "")).strip()
            if not obj_id:
                raise ValueError("id is required for delete")
            bridge.delete_map_object(obj_id)
            return {"ok": True, "objects": bridge.enriched_objects()}
        raise ValueError(f"Unknown objects action: {action}")

    if name == "vacuum_rename_rooms":
        bridge.rename_rooms(args.get("rooms", []))
        return _rooms_payload(bridge)

    if name == "vacuum_voice":
        action = args.get("action")
        if action == "list":
            q = str(args.get("search", "")).strip().lower()
            cues = bridge.voice_studio.snapshot()["cues"]
            out = [
                {"id": c["id"], "label": c["label"], "group": c["group"], "source": c["source"], "muted": c["muted"]}
                for c in cues
                if not q or q in c["label"].lower() or q in c["id"].lower()
            ]
            return {"count": len(out), "cues": out}
        if not bridge.connected:
            raise ConnectionError("Vacuum is currently offline")
        if action == "play_cue":
            cue_id = str(args.get("cue_id", "")).strip()
            if not cue_id:
                raise ValueError("cue_id is required for play_cue")
            return {"played": bridge.play_cue_on_robot(cue_id)}
        if action == "say_maxim":
            text = str(args.get("text", "")).strip()
            if not text:
                raise ValueError("text is required for say_maxim")
            return {"spoken": bridge.say_maxim_on_robot(text)}
        raise ValueError(f"Unknown voice action: {action}")

    if not bridge.connected:
        raise ConnectionError("Vacuum is currently offline")

    if name == "vacuum_split_room":
        room_ids, _ = _resolve_room_ids(bridge, [args["room"]])
        res = bridge.split_room(room_ids[0], int(args["x1"]), int(args["y1"]), int(args["x2"]), int(args["y2"]))
        return {**res, "map": _rooms_payload(bridge)}

    if name == "vacuum_merge_rooms":
        room_ids, _ = _resolve_room_ids(bridge, args.get("rooms", []))
        res = bridge.merge_rooms(room_ids)
        return {**res, "map": _rooms_payload(bridge)}

    if name == "vacuum_settings":
        dps = _collect_setting_dps(args)
        if not dps:
            raise ValueError("Provide at least one setting to update")
        bridge.set_dps(dps)
        return {"applied": args, "status": _status_payload(bridge)}

    if name == "vacuum_clean_rooms":
        room_ids, room_objs = _resolve_room_ids(bridge, args.get("rooms", []))
        if not room_ids:
            raise ValueError("At least one room must be specified")
        passes = int(args.get("passes", 1))
        if passes not in (1, 2):
            raise ValueError("passes must be 1 or 2")
        dps = _collect_setting_dps(args)
        if dps:
            bridge.set_dps(dps)
        bridge.clean_rooms(room_ids, count=passes)
        return {
            "started": True,
            "rooms": [{"id": r["id"], "name": r["name"]} for r in room_objs],
            "passes": passes,
            "appliedSettings": {k: args[k] for k in ("suction", "water", "carpet_boost", "volume") if k in args},
            "status": _status_payload(bridge),
        }

    if name == "vacuum_clean":
        mode = str(args.get("mode", "smart"))
        if mode not in CLEAN_MODES:
            raise ValueError(f"Invalid mode '{mode}'. Valid: {CLEAN_MODES}")
        dps = _collect_setting_dps(args)
        if dps:
            bridge.set_dps(dps)
        bridge.start_clean(mode)
        return {
            "started": True,
            "mode": mode,
            "appliedSettings": {k: args[k] for k in ("suction", "water", "carpet_boost", "volume") if k in args},
            "status": _status_payload(bridge),
        }

    if name == "vacuum_clean_zones":
        zones = args.get("zones", [])
        if not zones:
            raise ValueError("zones must be a non-empty list")
        passes = int(args.get("passes", 1))
        if passes not in (1, 2):
            raise ValueError("passes must be 1 or 2")
        dps = _collect_setting_dps(args)
        if dps:
            bridge.set_dps(dps)
        bridge.clean_zones(zones, count=passes)
        return {"started": True, "zones": zones, "passes": passes, "status": _status_payload(bridge)}

    if name == "vacuum_goto":
        raw_silent = args.get("silent")
        silent = None if raw_silent is None else bool(raw_silent)
        effective_silent = (not bridge._is_actively_cleaning()) if silent is None else silent
        target_name = args.get("target")
        resolved_label = None
        if target_name is not None and str(target_name).strip():
            needle = str(target_name).strip()
            obj = resolve_object_by_name(bridge.enriched_objects(), needle)
            if obj is not None:
                x, y = int(obj["center"]["x"]), int(obj["center"]["y"])
                resolved_label = f"object:{obj['name']}"
            else:
                rooms_data = _rooms_payload(bridge)["rooms"]
                _, matched_rooms = _resolve_room_ids(bridge, [needle])
                rm = next((r for r in rooms_data if r["id"] == matched_rooms[0]["id"]), None)
                if not rm or "center" not in rm:
                    raise ValueError(f"Room '{needle}' has no map center coordinate")
                x, y = int(rm["center"]["x"]), int(rm["center"]["y"])
                resolved_label = f"room:{rm['name']}"
        elif args.get("x") is not None and args.get("y") is not None:
            x, y = int(args["x"]), int(args["y"])
        else:
            raise ValueError("Provide either (x, y) or target object/room name")
        bridge.goto_spot(x, y, silent=silent)
        return {
            "started": True,
            "target": {"x": x, "y": y, "label": resolved_label, "silent": effective_silent},
            "status": _status_payload(bridge),
        }

    if name == "vacuum_control":
        action = str(args.get("action", ""))
        if action == "pause":
            bridge.set_dp(2, True)
        elif action == "resume":
            bridge.set_dp(2, False)
        elif action == "stop":
            bridge.stop_clean()
        elif action == "dock":
            bridge.return_dock()
        elif action == "dust_now":
            bridge.start_dust_collection()
        elif action == "seek":
            bridge.set_dp(11, True)
        else:
            raise ValueError(f"Unknown control action: {action}")
        return {"ok": True, "action": action, "status": _status_payload(bridge)}

    raise KeyError(f"Unknown tool: {name}")


async def _handle_rpc_message(bridge: VacuumBridge, msg: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    if not isinstance(method, str):
        return ({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Invalid Request"}}, None)

    if method == "notifications/initialized" or method.startswith("notifications/"):
        return (None, None)

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        session_id = uuid.uuid4().hex
        return (
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "vacuum-cleaner", "version": "1.0.0"},
                    "instructions": (
                        "Controls the user's Sencor SRV 9185BK robot vacuum ('Silly') over local LAN. "
                        "Call vacuum_rooms before vacuum_clean_rooms, vacuum_clean_zones, or vacuum_goto to inspect room IDs, names, named map objects/furniture (with center/corners/cleanZone), and map bounds."
                    ),
                },
            },
            session_id,
        )

    if method == "ping":
        return ({"jsonrpc": "2.0", "id": req_id, "result": {}}, None)

    if method == "tools/list":
        return ({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}, None)

    if method == "tools/call":
        tool_name = params.get("name")
        tool_args = params.get("arguments") or {}
        if not isinstance(tool_name, str) or not isinstance(tool_args, dict):
            return ({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid tool call params"}}, None)
        try:
            result = await asyncio.to_thread(execute_tool, bridge, tool_name, tool_args)
            return (
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                        "structuredContent": result,
                        "isError": False,
                    },
                },
                None,
            )
        except KeyError as exc:
            return ({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": str(exc)}}, None)
        except Exception as exc:
            return (
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                },
                None,
            )

    return ({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}, None)


async def mcp_handler(req: web.Request) -> web.StreamResponse:
    if req.method == "DELETE":
        return web.Response(status=200)
    if req.method == "GET":
        return web.Response(status=405, headers={"Allow": "POST, DELETE"})

    bridge: VacuumBridge = req.app["bridge"]
    try:
        payload = await req.json()
    except Exception:
        return web.json_response(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
            status=400,
        )

    headers: dict[str, str] = {}
    incoming_sid = req.headers.get("Mcp-Session-Id")
    if incoming_sid:
        headers["Mcp-Session-Id"] = incoming_sid

    if isinstance(payload, list):
        responses = []
        for item in payload:
            if isinstance(item, dict):
                resp, sid = await _handle_rpc_message(bridge, item)
                if sid:
                    headers["Mcp-Session-Id"] = sid
                if resp is not None:
                    responses.append(resp)
        if not responses:
            return web.Response(status=202, headers=headers)
        return web.json_response(responses, headers=headers)

    if not isinstance(payload, dict):
        return web.json_response(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
            status=400,
        )

    resp, sid = await _handle_rpc_message(bridge, payload)
    if sid:
        headers["Mcp-Session-Id"] = sid
    if resp is None:
        return web.Response(status=202, headers=headers)
    return web.json_response(resp, headers=headers)
