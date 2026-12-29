import base64
import struct
from typing import Any


def decompress_lz4_block(src: bytes, expected_size: int) -> bytes:
    out = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        lit_len = token >> 4
        if lit_len == 15:
            while i < n:
                b = src[i]
                i += 1
                lit_len += b
                if b != 255:
                    break
        out.extend(src[i : i + lit_len])
        i += lit_len
        if i >= n:
            break
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset == 0 or offset > len(out):
            raise ValueError("Invalid LZ4 match offset")
        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while i < n:
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        start = len(out) - offset
        for j in range(match_len):
            out.append(out[start + j])
    return bytes(out[:expected_size]) if expected_size > 0 else bytes(out)


def _checksum(data: bytes) -> int:
    return sum(data) & 0xFF


def encode_v0(cmd: int, payload: bytes = b"") -> str:
    body = bytes([cmd]) + payload
    frame = b"\xaa" + struct.pack(">H", len(body)) + body + bytes([_checksum(body)])
    return base64.b64encode(frame).decode("ascii")


def encode_v1(cmd: int, payload: bytes = b"", version: int = 0) -> str:
    body = bytes([cmd]) + payload
    frame = b"\xab" + bytes([version]) + struct.pack(">I", len(body)) + body + bytes([_checksum(body)])
    return base64.b64encode(frame).decode("ascii")


def decode_frame(b64_or_hex: str) -> tuple[int, int, bytes] | None:
    if not b64_or_hex:
        return None
    try:
        raw = base64.b64decode(b64_or_hex)
    except Exception:
        try:
            raw = bytes.fromhex(b64_or_hex)
        except Exception:
            return None
    if len(raw) < 5:
        return None
    if raw[0] == 0xAA:
        length = struct.unpack(">H", raw[1:3])[0]
        if len(raw) < 3 + length + 1:
            return None
        body = raw[3 : 3 + length]
        return 0, body[0], body[1:]
    if raw[0] == 0xAB and len(raw) >= 8:
        version = raw[1]
        length = struct.unpack(">I", raw[2:6])[0]
        if len(raw) < 6 + length + 1:
            return None
        body = raw[6 : 6 + length]
        return version + 1, body[0], body[1:]
    return None


def encode_voice_0x34(voice_id: int, md5_hex: str, url: str) -> str:
    md5_b = md5_hex.encode("utf-8")
    url_b = url.encode("utf-8")
    payload = (
        struct.pack(">I", voice_id)
        + bytes([len(md5_b)])
        + md5_b
        + struct.pack(">I", len(url_b))
        + url_b
    )
    return encode_v1(0x34, payload)


def decode_voice_0x35(b64_data: str) -> dict[str, Any] | None:
    parsed = decode_frame(b64_data)
    if not parsed or parsed[1] != 0x35:
        return None
    payload = parsed[2]
    if len(payload) < 6:
        return None
    language_id = struct.unpack(">I", payload[0:4])[0]
    status = payload[4]
    progress = payload[5]
    status_names = {0: "idle", 1: "downloading", 2: "installing", 3: "ready", 4: "failed"}
    return {
        "languageId": language_id,
        "status": status,
        "statusText": status_names.get(status, f"status_{status}"),
        "progress": progress,
    }


def encode_save_map_0x2a(slot: int = 1) -> str:
    return encode_v1(0x2A, bytes([slot]))


def encode_delete_map_0x2c(map_id: int) -> str:
    return encode_v1(0x2C, struct.pack(">I", map_id))


def encode_use_map_0x2e(map_id: int, url: str) -> str:
    url_b = url.encode("utf-8")
    payload = struct.pack(">II", map_id, len(url_b)) + url_b
    return encode_v1(0x2E, payload)


def encode_room_clean_0x14(room_ids: list[int], count: int = 1, mode: int = 0) -> str:
    payload = bytes([mode, count, len(room_ids)]) + bytes(room_ids)
    return encode_v0(0x14, payload)


def encode_partition_division_0x1c(room_id: int, x1: int, y1: int, x2: int, y2: int) -> str:
    payload = struct.pack(">Bhhhh", int(room_id), int(x1), int(y1), int(x2), int(y2))
    return encode_v0(0x1C, payload)


def decode_partition_division_0x1d(b64_data: str) -> dict[str, Any] | None:
    parsed = decode_frame(b64_data)
    if not parsed or parsed[1] != 0x1D:
        return None
    payload = parsed[2]
    if not payload:
        return None
    ret = payload[0]
    return {"ret": ret, "success": ret == 1}


def encode_partition_merge_0x1e(room_ids: list[int]) -> str:
    if len(room_ids) < 2:
        raise ValueError("Need at least two rooms to merge")
    payload = bytes(int(r) for r in room_ids)
    return encode_v0(0x1E, payload)


def decode_partition_merge_0x1f(b64_data: str) -> dict[str, Any] | None:
    parsed = decode_frame(b64_data)
    if not parsed or parsed[1] != 0x1F:
        return None
    payload = parsed[2]
    if not payload:
        return None
    ret = payload[0]
    return {"ret": ret, "success": ret == 1}


def decode_room_clean_0x15(b64_data: str) -> dict[str, Any] | None:
    parsed = decode_frame(b64_data)
    if not parsed or parsed[1] != 0x15:
        return None
    payload = parsed[2]
    if len(payload) < 3:
        return None
    mode, count, n = payload[0], payload[1], payload[2]
    return {"mode": mode, "count": count, "roomIds": list(payload[3 : 3 + n])}


def encode_spot_clean_0x16(x: int, y: int) -> str:
    return encode_v0(0x16, struct.pack(">hh", x, y))


def decode_spot_clean_0x17(b64_data: str) -> dict[str, int] | None:
    parsed = decode_frame(b64_data)
    if not parsed or parsed[1] != 0x17:
        return None
    payload = parsed[2]
    if len(payload) < 4:
        return None
    x, y = struct.unpack(">hh", payload[0:4])
    return {"x": x, "y": y}


def encode_zone_clean_0x28(zones: list[dict[str, int]], count: int = 1) -> str:
    chunks = [bytes([count, len(zones)])]
    for z in zones:
        x1, y1 = int(z["x1"]), int(z["y1"])
        x2, y2 = int(z["x2"]), int(z["y2"])
        chunks.append(struct.pack(">Bhhhhhhhh", 4, x1, y1, x2, y1, x2, y2, x1, y2))
    return encode_v0(0x28, b"".join(chunks))


def decode_zone_clean_0x29(b64_data: str) -> dict[str, Any] | None:
    parsed = decode_frame(b64_data)
    if not parsed or parsed[1] != 0x29:
        return None
    payload = parsed[2]
    if len(payload) < 2:
        return None
    count, n = payload[0], payload[1]
    off = 2
    zones = []
    for _ in range(n):
        if off >= len(payload):
            break
        pts = payload[off]
        off += 1
        coords = []
        for _ in range(pts):
            if off + 4 > len(payload):
                break
            coords.append(struct.unpack(">hh", payload[off : off + 4]))
            off += 4
        if coords:
            xs = [c[0] for c in coords]
            ys = [c[1] for c in coords]
            zones.append({"x1": min(xs), "y1": min(ys), "x2": max(xs), "y2": max(ys)})
    return {"count": count, "zones": zones}


def encode_virtual_walls_0x12(walls: list[dict[str, int]]) -> str:
    chunks = [bytes([len(walls)])]
    for w in walls:
        chunks.append(struct.pack(">hhhh", int(w["x1"]), int(w["y1"]), int(w["x2"]), int(w["y2"])))
    return encode_v0(0x12, b"".join(chunks))


def decode_virtual_walls_0x13(b64_data: str) -> list[dict[str, int]] | None:
    parsed = decode_frame(b64_data)
    if not parsed or parsed[1] != 0x13:
        return None
    payload = parsed[2]
    if not payload:
        return []
    count = payload[0]
    walls = []
    for i in range(count):
        off = 1 + i * 8
        if off + 8 > len(payload):
            break
        x1, y1, x2, y2 = struct.unpack(">hhhh", payload[off : off + 8])
        walls.append({"x1": x1, "y1": y1, "x2": x2, "y2": y2})
    return walls


def _decode_room_table(tail: bytes) -> list[dict[str, Any]]:
    if len(tail) < 2:
        return []
    count = tail[1]
    off = 2
    rooms = []
    for _ in range(count):
        if off + 47 > len(tail):
            break
        room_id, order, sweep_times, mop_times = struct.unpack(">HHHH", tail[off : off + 8])
        color_order = tail[off + 8]
        sweep_forbidden = tail[off + 9] == 1
        mop_forbidden = tail[off + 10] == 1
        suction = tail[off + 11]
        cistern = tail[off + 12]
        y_mop = tail[off + 13] == 1
        floor_material = tail[off + 14]
        name_len = tail[off + 26]
        name = ""
        if 0 < name_len <= 19 and off + 27 + name_len <= len(tail):
            name = tail[off + 27 : off + 27 + name_len].decode("utf-8", errors="ignore")
        vertex_count = tail[off + 46]
        rooms.append(
            {
                "id": room_id,
                "name": name or f"Room {room_id}",
                "order": order,
                "colorOrder": color_order,
                "suction": suction,
                "cistern": cistern,
                "sweepTimes": sweep_times,
                "mopTimes": mop_times,
                "sweepForbidden": sweep_forbidden,
                "mopForbidden": mop_forbidden,
                "yMop": y_mop,
                "floorMaterial": floor_material,
            }
        )
        off += 47 + vertex_count * 4
    return rooms


def decode_lay_bin(raw: bytes) -> dict[str, Any]:
    if len(raw) < 24:
        raise ValueError("lay.bin too short")
    version = raw[0]
    header_len = 26 if version == 3 else 24
    if len(raw) < header_len:
        raise ValueError("lay.bin v3 header too short")

    map_id = struct.unpack(">H", raw[1:3])[0]
    map_type = raw[3]
    width = struct.unpack(">H", raw[4:6])[0]
    height = struct.unpack(">H", raw[6:8])[0]
    ox, oy = struct.unpack(">hh", raw[8:12])
    resolution_raw = struct.unpack(">H", raw[12:14])[0]
    cx, cy = struct.unpack(">hh", raw[14:18])
    if version == 3:
        charge_dir = struct.unpack(">H", raw[18:20])[0]
        total_len = struct.unpack(">I", raw[20:24])[0]
        comp_len = struct.unpack(">H", raw[24:26])[0]
    else:
        charge_dir = None
        total_len = struct.unpack(">I", raw[18:22])[0]
        comp_len = struct.unpack(">H", raw[22:24])[0]

    if version >= 2:
        cx = cx - ox
        cy = oy - cy
        ox = -ox

    body = raw[header_len:]
    if comp_len > 0 and comp_len <= len(body):
        decompressed = decompress_lz4_block(body[:comp_len], total_len)
        extra_tail = body[comp_len:]
    else:
        decompressed = body[:total_len]
        extra_tail = body[total_len:]

    pixel_count = width * height
    cell_types = bytearray(pixel_count)
    room_grid = bytearray(pixel_count)
    room_pixel_counts: dict[int, int] = {}

    if version == 0:
        pixels = []
        for byte in decompressed:
            for shift in (6, 4, 2, 0):
                pixels.append((byte >> shift) & 0x03)
        pixels = pixels[:pixel_count]
        for idx, v in enumerate(pixels):
            if v == 0:
                cell_types[idx] = 3
            elif v == 1:
                cell_types[idx] = 1
        room_tail = extra_tail
    else:
        grid = decompressed[:pixel_count]
        pixels = list(grid)
        room_tail = decompressed[pixel_count:] if len(decompressed) > pixel_count else extra_tail
        if version == 1:
            for idx, b in enumerate(grid):
                kind = b & 0x03
                rid = (b >> 2) & 0x3F
                if kind == 1:
                    cell_types[idx] = 1
                elif kind == 0:
                    cell_types[idx] = 3
                    if rid < 60:
                        room_grid[idx] = rid
                        room_pixel_counts[rid] = room_pixel_counts.get(rid, 0) + 1
        else:
            for idx, b in enumerate(grid):
                kind = b & 0x07
                rid = (b >> 3) & 0x1F
                if kind == 1:
                    cell_types[idx] = 1
                elif kind == 2:
                    cell_types[idx] = 2
                    if rid < 28:
                        room_grid[idx] = rid
                        room_pixel_counts[rid] = room_pixel_counts.get(rid, 0) + 1
                elif kind == 7:
                    cell_types[idx] = 3
                    if rid < 28:
                        room_grid[idx] = rid
                        room_pixel_counts[rid] = room_pixel_counts.get(rid, 0) + 1

    resolution_m = (resolution_raw / 100.0) if resolution_raw > 0 else 0.05
    pixel_area_m2 = resolution_m * resolution_m
    embedded_rooms = _decode_room_table(room_tail)
    for r in embedded_rooms:
        r["areaM2"] = round(room_pixel_counts.get(r["id"], 0) * pixel_area_m2, 2)

    obstacle_count = sum(1 for c in cell_types if c == 1)
    floor_count = sum(1 for c in cell_types if c in (2, 3))

    return {
        "version": version,
        "mapId": map_id,
        "mapType": map_type,
        "width": width,
        "height": height,
        "originX": ox,
        "originY": oy,
        "resolution": resolution_raw,
        "resolutionM": resolution_m,
        "chargerX": cx,
        "chargerY": cy,
        "chargerDirection": charge_dir,
        "pixels": pixels,
        "cellTypesB64": base64.b64encode(bytes(cell_types)).decode("ascii"),
        "roomGridB64": base64.b64encode(bytes(room_grid)).decode("ascii"),
        "embeddedRooms": embedded_rooms,
        "obstaclePixels": obstacle_count,
        "floorAreaM2": round(floor_count * pixel_area_m2, 2),
        "tailHex": room_tail[:64].hex(),
    }


def decode_rou_bin(raw: bytes) -> dict[str, Any]:
    if len(raw) < 13:
        raise ValueError("rou.bin too short")
    version = raw[0]
    path_id = struct.unpack(">H", raw[1:3])[0]
    init_flag = raw[3]
    path_type = raw[4]
    count = struct.unpack(">I", raw[5:9])[0]
    direction = struct.unpack(">H", raw[9:11])[0]
    comp_len = struct.unpack(">H", raw[11:13])[0]
    body = raw[13:]
    if comp_len > 0 and comp_len <= len(body):
        pts_raw = decompress_lz4_block(body[:comp_len], count * 4)
    else:
        pts_raw = body[: count * 4]
    type_map = {0: "common", 1: "transitions", 2: "charge", 3: "mop"}
    points = []
    for off in range(0, len(pts_raw) - 3, 4):
        mx, my = struct.unpack(">hh", pts_raw[off : off + 4])
        pt_code = ((mx & 1) << 1) | (my & 1)
        points.append({"x": mx & ~1, "y": my & ~1, "type": type_map.get(pt_code, "common")})
    return {
        "version": version,
        "pathId": path_id,
        "initFlag": init_flag,
        "type": path_type,
        "direction": direction,
        "points": points,
    }


FAULT_LABELS = [
    "low_power",
    "poweroff",
    "wheel_trap",
    "cannot_upgrade",
    "collision_stuck",
    "dust_station_full",
    "tile_error",
    "lidar_speed_err",
    "lidar_cover",
    "lidar_point_err",
    "front_wall_dirty",
    "psd_dirty",
    "middle_sweep",
    "side_sweep",
    "fan_speed",
    "dustbox_out",
    "dustbox_full",
    "no_dust_box",
    "dustbox_fullout",
    "trapped",
    "pick_up",
    "no_dust_water_box",
    "water_box_empty",
    "forbid_area",
    "land_check",
    "findcharge_fail",
    "battery_err",
    "kit_wheel",
    "kit_lidar",
    "kit_water_pump",
]


def decode_faults(bitmap: int) -> list[str]:
    return [label for i, label in enumerate(FAULT_LABELS) if bitmap & (1 << i)]
