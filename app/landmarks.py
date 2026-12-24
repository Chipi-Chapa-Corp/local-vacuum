import base64
import math
import uuid
from typing import Any

VALID_SHAPES = ("rect", "circle", "polygon")
DEFAULT_COLOR = "#a78bfa"
DEFAULT_HEIGHT = 42


def _clean_color(color: Any) -> str:
    if isinstance(color, str):
        c = color.strip()
        if len(c) in (4, 7) and c.startswith("#"):
            return c
    return DEFAULT_COLOR


def _clean_height(height: Any) -> int:
    try:
        h = int(round(float(height)))
    except (TypeError, ValueError):
        return DEFAULT_HEIGHT
    return max(0, min(140, h))


def _point_to_segment_dist2(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx = bx - ax
    dy = by - ay
    l2 = dx * dx + dy * dy
    if l2 < 1e-9:
        return (px - ax) ** 2 + (py - ay) ** 2
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    return (px - (ax + t * dx)) ** 2 + (py - (ay + t * dy)) ** 2


def simplify_polygon(points: list[tuple[int, int]], tolerance: float = 10.0) -> list[tuple[int, int]]:
    if len(points) <= 4 or tolerance <= 0:
        return points
    a = 0
    best = -1.0
    for i in range(1, len(points)):
        d = (points[i][0] - points[0][0]) ** 2 + (points[i][1] - points[0][1]) ** 2
        if d > best:
            best = d
            a = i
    b = a
    best = -1.0
    for i in range(len(points)):
        d = (points[i][0] - points[a][0]) ** 2 + (points[i][1] - points[a][1]) ** 2
        if d > best:
            best = d
            b = i
    if a == b:
        return points

    rotated = [points[(a + i) % len(points)] for i in range(len(points))]
    split = (b - a + len(points)) % len(points)
    e2 = tolerance * tolerance

    def rdp_open(seq: list[tuple[int, int]]) -> list[tuple[int, int]]:
        keep = [False] * len(seq)
        keep[0] = True
        keep[-1] = True
        stack = [(0, len(seq) - 1)]
        while stack:
            s, e = stack.pop()
            if e - s <= 1:
                continue
            ax, ay = seq[s]
            bx, by = seq[e]
            max_d = -1.0
            idx = -1
            for i in range(s + 1, e):
                d = _point_to_segment_dist2(seq[i][0], seq[i][1], ax, ay, bx, by)
                if d > max_d:
                    max_d = d
                    idx = i
            if max_d > e2 and idx != -1:
                keep[idx] = True
                stack.append((s, idx))
                stack.append((idx, e))
        return [seq[i] for i in range(len(seq)) if keep[i]]

    r1 = rdp_open(rotated[: split + 1])
    r2 = rdp_open(rotated[split:] + [rotated[0]])
    merged = r1[:-1] + r2[:-1]
    return merged if len(merged) >= 3 else points


def normalize_object(raw: dict[str, Any], *, keep_id: str | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Object must be a JSON object")
    name = str(raw.get("name", "")).strip()
    if not name:
        raise ValueError("Object name is required")
    shape = str(raw.get("shape", "rect")).strip().lower()
    if shape in ("freehand", "mesh", "poly"):
        shape = "polygon"
    if shape not in VALID_SHAPES:
        raise ValueError(f"Unsupported shape '{shape}'. Valid: {list(VALID_SHAPES)}")

    obj_id = str(keep_id or raw.get("id") or f"obj_{uuid.uuid4().hex[:8]}").strip()
    base: dict[str, Any] = {
        "id": obj_id,
        "name": name,
        "shape": shape,
        "color": _clean_color(raw.get("color")),
        "height": _clean_height(raw.get("height", DEFAULT_HEIGHT)),
    }

    if shape == "rect":
        x1 = int(round(float(raw["x1"])))
        y1 = int(round(float(raw["y1"])))
        x2 = int(round(float(raw["x2"])))
        y2 = int(round(float(raw["y2"])))
        min_x, max_x = min(x1, x2), max(x1, x2)
        min_y, max_y = min(y1, y2), max(y1, y2)
        if max_x - min_x < 5 or max_y - min_y < 5:
            raise ValueError("Rectangle is too small")
        base.update({"x1": min_x, "y1": min_y, "x2": max_x, "y2": max_y})
        return base

    if shape == "circle":
        cx = int(round(float(raw["cx"])))
        cy = int(round(float(raw["cy"])))
        radius = int(round(float(raw["radius"])))
        if radius < 5:
            raise ValueError("Circle radius is too small")
        base.update({"cx": cx, "cy": cy, "radius": radius})
        return base

    pts_raw = raw.get("points") or raw.get("vertices")
    if not isinstance(pts_raw, list) or len(pts_raw) < 3:
        raise ValueError("Polygon requires at least 3 points")
    pts: list[tuple[int, int]] = []
    for item in pts_raw:
        if isinstance(item, dict):
            px, py = int(round(float(item["x"]))), int(round(float(item["y"])))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            px, py = int(round(float(item[0]))), int(round(float(item[1])))
        else:
            raise ValueError("Invalid polygon point")
        if not pts or pts[-1] != (px, py):
            pts.append((px, py))
    if len(pts) > 1 and pts[0] == pts[-1]:
        pts.pop()
    if len(pts) < 3:
        raise ValueError("Polygon requires at least 3 distinct points")
    if len(pts) > 36:
        pts = simplify_polygon(pts, tolerance=10.0)
    base["points"] = [{"x": px, "y": py} for px, py in pts]
    return base


def _polygon_centroid_and_area(pts: list[tuple[int, int]]) -> tuple[float, float, float]:
    area2 = 0.0
    cx = 0.0
    cy = 0.0
    n = len(pts)
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        cross = x0 * y1 - x1 * y0
        area2 += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    if abs(area2) < 1e-6:
        mean_x = sum(p[0] for p in pts) / n
        mean_y = sum(p[1] for p in pts) / n
        return mean_x, mean_y, 0.0
    return cx / (3.0 * area2), cy / (3.0 * area2), abs(area2) * 0.5


def _lookup_room(
    x: int,
    y: int,
    map_data: dict[str, Any] | None,
    rooms: list[dict[str, Any]],
) -> tuple[int | None, str | None]:
    if not map_data or not map_data.get("roomGridB64"):
        return None, None
    grid = base64.b64decode(map_data["roomGridB64"])
    w = int(map_data["width"])
    h = int(map_data["height"])
    ox = int(map_data["originX"])
    oy = int(map_data["originY"])
    res_m = float(map_data.get("resolutionM", 0.05))
    step = max(1, int(round(res_m * 200)))
    gx = int(math.floor((x - ox) / step))
    gy = int(math.floor((oy - y) / step))
    if not (0 <= gx < w and 0 <= gy < h):
        return None, None
    rid = int(grid[gy * w + gx])
    if rid <= 0 or rid == 255:
        for r in range(1, 5):
            for dy in range(-r, r + 1):
                for dx in range(-r, r + 1):
                    nx, ny = gx + dx, gy + dy
                    if 0 <= nx < w and 0 <= ny < h:
                        cand = int(grid[ny * w + nx])
                        if 0 < cand < 255:
                            rid = cand
                            break
                if 0 < rid < 255:
                    break
            if 0 < rid < 255:
                break
    if rid <= 0 or rid == 255:
        return None, None
    name_by_id = {int(r["id"]): str(r["name"]) for r in rooms}
    return rid, name_by_id.get(rid, f"Room {rid}")


def enrich_object(
    obj: dict[str, Any],
    map_data: dict[str, Any] | None,
    rooms: list[dict[str, Any]],
) -> dict[str, Any]:
    res_m = float(map_data.get("resolutionM", 0.05)) if map_data else 0.05
    mpu = res_m / 10.0
    shape = obj["shape"]

    if shape == "rect":
        min_x, max_x = int(obj["x1"]), int(obj["x2"])
        min_y, max_y = int(obj["y1"]), int(obj["y2"])
        cx = int(round((min_x + max_x) / 2))
        cy = int(round((min_y + max_y) / 2))
        corners = {
            "topLeft": {"x": min_x, "y": max_y},
            "topRight": {"x": max_x, "y": max_y},
            "bottomLeft": {"x": min_x, "y": min_y},
            "bottomRight": {"x": max_x, "y": min_y},
        }
        area_m2 = round((max_x - min_x) * (max_y - min_y) * mpu * mpu, 2)
        extra: dict[str, Any] = {}
    elif shape == "circle":
        cx, cy, r = int(obj["cx"]), int(obj["cy"]), int(obj["radius"])
        min_x, max_x = cx - r, cx + r
        min_y, max_y = cy - r, cy + r
        corners = {
            "topLeft": {"x": min_x, "y": max_y},
            "topRight": {"x": max_x, "y": max_y},
            "bottomLeft": {"x": min_x, "y": min_y},
            "bottomRight": {"x": max_x, "y": min_y},
        }
        area_m2 = round(math.pi * (r * mpu) ** 2, 2)
        extra = {"radius": r, "radiusM": round(r * mpu, 2)}
    else:
        pts = [(int(p["x"]), int(p["y"])) for p in obj["points"]]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        fx, fy, area_u2 = _polygon_centroid_and_area(pts)
        cx, cy = int(round(fx)), int(round(fy))

        def nearest(tx: float, ty: float) -> dict[str, int]:
            bx, by = min(pts, key=lambda p: (p[0] - tx) ** 2 + (p[1] - ty) ** 2)
            return {"x": bx, "y": by}

        corners = {
            "topLeft": nearest(min_x, max_y),
            "topRight": nearest(max_x, max_y),
            "bottomLeft": nearest(min_x, min_y),
            "bottomRight": nearest(max_x, min_y),
        }
        area_m2 = round(area_u2 * mpu * mpu, 2)
        extra = {"vertices": [{"x": px, "y": py} for px, py in pts]}

    room_id, room_name = _lookup_room(cx, cy, map_data, rooms)
    return {
        **obj,
        "roomId": room_id,
        "roomName": room_name,
        "center": {"x": cx, "y": cy},
        "bounds": {"minX": min_x, "maxX": max_x, "minY": min_y, "maxY": max_y},
        "sizeM": {
            "width": round((max_x - min_x) * mpu, 2),
            "height": round((max_y - min_y) * mpu, 2),
        },
        "areaM2": area_m2,
        "corners": corners,
        "cleanZone": {"x1": min_x, "y1": min_y, "x2": max_x, "y2": max_y},
        **extra,
    }


def resolve_object_by_name(
    objects: list[dict[str, Any]],
    query: str,
) -> dict[str, Any] | None:
    needle = query.strip().lower()
    if not needle:
        return None
    exact = [o for o in objects if str(o.get("name", "")).strip().lower() == needle]
    if len(exact) == 1:
        return exact[0]
    by_id = [o for o in objects if str(o.get("id", "")).strip().lower() == needle]
    if len(by_id) == 1:
        return by_id[0]
    partial = [o for o in objects if needle in str(o.get("name", "")).strip().lower()]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = ", ".join(str(o["name"]) for o in partial)
        raise ValueError(f"Ambiguous object '{query}' matches: {names}")
    return None
