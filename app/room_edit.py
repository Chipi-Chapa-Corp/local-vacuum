import base64
import math
from typing import Any

ROOM_PALETTE = [
    "#d6a447",
    "#45a97c",
    "#4c86e8",
    "#d9656b",
    "#9b72cf",
    "#3aa8b0",
    "#e08a4e",
    "#6eb85c",
    "#d46ea6",
    "#5c9ee6",
]


def _supercover_line(x0: int, y0: int, x1: int, y1: int) -> set[tuple[int, int]]:
    cells: set[tuple[int, int]] = {(x0, y0)}
    dx = abs(x1 - x0)
    dy = abs(y1 - y0)
    sx = 1 if x1 >= x0 else -1
    sy = 1 if y1 >= y0 else -1
    err = dx - dy
    cx, cy = x0, y0
    while cx != x1 or cy != y1:
        px, py = cx, cy
        e2 = 2 * err
        stepped_x = False
        stepped_y = False
        if e2 > -dy:
            err -= dy
            cx += sx
            stepped_x = True
        if e2 < dx:
            err += dx
            cy += sy
            stepped_y = True
        if stepped_x and stepped_y:
            cells.add((cx, py))
            cells.add((px, cy))
        cells.add((cx, cy))
    return cells


def _extend_endpoint(
    grid: bytes,
    cells: bytes | None,
    width: int,
    height: int,
    room_id: int,
    gx: float,
    gy: float,
    ux: float,
    uy: float,
    max_steps: int = 300,
) -> tuple[int, int]:
    def in_bounds(x: int, y: int) -> bool:
        return 0 <= x < width and 0 <= y < height

    def has_room_ahead(sx: float, sy: float, lookahead: int = 10) -> bool:
        for k in range(1, lookahead + 1):
            nx = int(round(sx + ux * k))
            ny = int(round(sy + uy * k))
            if not in_bounds(nx, ny):
                return False
            idx = ny * width + nx
            if grid[idx] == room_id:
                return True
            if grid[idx] > 0 and grid[idx] != room_id:
                return False
            if cells is not None and cells[idx] == 0:
                return False
        return False

    cur_x, cur_y = gx, gy
    ix = max(0, min(width - 1, int(round(cur_x))))
    iy = max(0, min(height - 1, int(round(cur_y))))
    if grid[iy * width + ix] != room_id and not has_room_ahead(cur_x, cur_y, lookahead=8):
        return ix, iy

    for _ in range(max_steps):
        cur_x += ux
        cur_y += uy
        nx = int(round(cur_x))
        ny = int(round(cur_y))
        if not in_bounds(nx, ny):
            return max(0, min(width - 1, nx)), max(0, min(height - 1, ny))
        idx = ny * width + nx
        if grid[idx] == room_id:
            continue
        if has_room_ahead(cur_x, cur_y, lookahead=10):
            continue
        cur_x += ux * 3.0
        cur_y += uy * 3.0
        return (
            max(0, min(width - 1, int(round(cur_x)))),
            max(0, min(height - 1, int(round(cur_y)))),
        )
    return max(0, min(width - 1, int(round(cur_x)))), max(0, min(height - 1, int(round(cur_y))))


def _connected_components(cells: set[tuple[int, int]]) -> list[list[tuple[int, int]]]:
    remaining = set(cells)
    comps: list[list[tuple[int, int]]] = []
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
        comps.append(comp)
    comps.sort(key=len, reverse=True)
    return comps


def _pick_new_room_id(existing_ids: set[int]) -> int:
    for candidate in range(1, 28):
        if candidate not in existing_ids:
            return candidate
    raise ValueError("Maximum room count reached (27)")


def plan_room_split(
    map_data: dict[str, Any],
    existing_room_ids: set[int],
    room_id: int,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    min_area_m2: float = 0.4,
) -> dict[str, Any]:
    w = int(map_data["width"])
    h = int(map_data["height"])
    ox = int(map_data["originX"])
    oy = int(map_data["originY"])
    res_m = float(map_data.get("resolutionM", 0.05))
    step = max(1, int(round(res_m * 200)))
    cell_area = res_m * res_m

    grid = bytearray(base64.b64decode(map_data["roomGridB64"]))
    cells = base64.b64decode(map_data["cellTypesB64"]) if map_data.get("cellTypesB64") else None
    room_cells: set[tuple[int, int]] = set()
    for idx, rid in enumerate(grid):
        if rid == room_id:
            gy, gx = divmod(idx, w)
            if gy < h:
                room_cells.add((gx, gy))
    if not room_cells:
        raise ValueError(f"Room {room_id} has no cells on map")

    gx1 = (x1 - ox) / step
    gy1 = (oy - y1) / step
    gx2 = (x2 - ox) / step
    gy2 = (oy - y2) / step
    seg_len = math.hypot(gx2 - gx1, gy2 - gy1)
    if seg_len < 2.0:
        raise ValueError("Cut line is too short")

    ux = (gx2 - gx1) / seg_len
    uy = (gy2 - gy1) / seg_len
    max_steps = max(w, h)
    egx1, egy1 = _extend_endpoint(grid, cells, w, h, room_id, gx1, gy1, -ux, -uy, max_steps=max_steps)
    egx2, egy2 = _extend_endpoint(grid, cells, w, h, room_id, gx2, gy2, ux, uy, max_steps=max_steps)

    barrier = _supercover_line(egx1, egy1, egx2, egy2)
    touched = barrier.intersection(room_cells)
    if not touched:
        raise ValueError("Cut line does not cross the selected room")

    comps = _connected_components(room_cells - touched)
    if len(comps) < 2:
        raise ValueError("Cut line must cross the room completely from edge to edge")

    keep_comp = comps[0]
    new_comp = comps[1]
    min_cells = max(12, int(round(min_area_m2 / cell_area)))
    if len(keep_comp) < min_cells or len(new_comp) < min_cells:
        raise ValueError("One of the resulting rooms would be too small")

    def centroid(pts: list[tuple[int, int]]) -> tuple[float, float]:
        n = len(pts)
        return (sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n)

    kc = centroid(keep_comp)
    nc = centroid(new_comp)

    def side(px: float, py: float) -> float:
        return (px - egx1) * (egy2 - egy1) - (py - egy1) * (egx2 - egx1)

    keep_sign = side(kc[0], kc[1])
    new_sign = side(nc[0], nc[1])
    use_side = (keep_sign * new_sign) < 0

    all_ids = set(existing_room_ids) | {r for r in grid if 0 < r < 255}
    new_room_id = _pick_new_room_id(all_ids)

    keep_set = set(keep_comp)
    new_set = set(new_comp)

    for extra in comps[2:]:
        ec = centroid(extra)
        if use_side:
            to_new = (side(ec[0], ec[1]) * new_sign) > 0
        else:
            d_keep = (ec[0] - kc[0]) ** 2 + (ec[1] - kc[1]) ** 2
            d_new = (ec[0] - nc[0]) ** 2 + (ec[1] - nc[1]) ** 2
            to_new = d_new < d_keep
        if to_new:
            new_set.update(extra)
        else:
            keep_set.update(extra)

    for gx, gy in touched:
        if use_side:
            s = side(gx, gy)
            to_new = (s * new_sign) > 0
        else:
            d_keep = (gx - kc[0]) ** 2 + (gy - kc[1]) ** 2
            d_new = (gx - nc[0]) ** 2 + (gy - nc[1]) ** 2
            to_new = d_new < d_keep
        if to_new:
            new_set.add((gx, gy))
        else:
            keep_set.add((gx, gy))

    for gx, gy in new_set:
        grid[gy * w + gx] = new_room_id

    ex1 = int(round(ox + egx1 * step))
    ey1 = int(round(oy - egy1 * step))
    ex2 = int(round(ox + egx2 * step))
    ey2 = int(round(oy - egy2 * step))

    return {
        "roomId": int(room_id),
        "newRoomId": new_room_id,
        "keepAreaM2": round(len(keep_set) * cell_area, 2),
        "newAreaM2": round(len(new_set) * cell_area, 2),
        "line": {"x1": ex1, "y1": ey1, "x2": ex2, "y2": ey2},
        "roomGridB64": base64.b64encode(bytes(grid)).decode("ascii"),
    }


def plan_room_merge(
    map_data: dict[str, Any],
    room_id_a: int,
    room_id_b: int,
) -> dict[str, Any]:
    if room_id_a == room_id_b:
        raise ValueError("Select two different rooms to merge")
    w = int(map_data["width"])
    h = int(map_data["height"])
    res_m = float(map_data.get("resolutionM", 0.05))
    cell_area = res_m * res_m

    grid = bytearray(base64.b64decode(map_data["roomGridB64"]))
    cells_a: set[tuple[int, int]] = set()
    cells_b: set[tuple[int, int]] = set()
    for idx, rid in enumerate(grid):
        if rid == room_id_a:
            gy, gx = divmod(idx, w)
            if gy < h:
                cells_a.add((gx, gy))
        elif rid == room_id_b:
            gy, gx = divmod(idx, w)
            if gy < h:
                cells_b.add((gx, gy))

    if not cells_a or not cells_b:
        raise ValueError("Both rooms must exist on the map")

    adjacent = False
    smaller, larger = (cells_a, cells_b) if len(cells_a) <= len(cells_b) else (cells_b, cells_a)
    for gx, gy in smaller:
        for dy in range(-3, 4):
            for dx in range(-3, 4):
                if (gx + dx, gy + dy) in larger:
                    adjacent = True
                    break
            if adjacent:
                break
        if adjacent:
            break
    if not adjacent:
        raise ValueError("Only adjacent rooms can be merged")

    keep_id, drop_id = (room_id_a, room_id_b) if len(cells_a) >= len(cells_b) else (room_id_b, room_id_a)
    drop_cells = cells_b if keep_id == room_id_a else cells_a
    for gx, gy in drop_cells:
        grid[gy * w + gx] = keep_id

    merged_area = round((len(cells_a) + len(cells_b)) * cell_area, 2)
    return {
        "keepId": int(keep_id),
        "dropId": int(drop_id),
        "mergedAreaM2": merged_area,
        "roomGridB64": base64.b64encode(bytes(grid)).decode("ascii"),
    }


def pick_room_color(existing_colors: set[str], room_id: int) -> str:
    lowered = {c.lower() for c in existing_colors if c}
    for color in ROOM_PALETTE:
        if color.lower() not in lowered:
            return color
    return ROOM_PALETTE[room_id % len(ROOM_PALETTE)]


def plan_move_room_wall(
    map_data: dict[str, Any],
    existing_room_ids: set[int],
    room_id_a: int,
    room_id_b: int,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    min_area_m2: float = 0.4,
) -> dict[str, Any]:
    w = int(map_data["width"])
    h = int(map_data["height"])
    orig_grid = base64.b64decode(map_data["roomGridB64"])
    orig_a = {idx for idx, rid in enumerate(orig_grid[: w * h]) if rid == room_id_a}
    orig_b = {idx for idx, rid in enumerate(orig_grid[: w * h]) if rid == room_id_b}

    merge_plan = plan_room_merge(map_data, room_id_a, room_id_b)
    keep_id = int(merge_plan["keepId"])
    drop_id = int(merge_plan["dropId"])
    merged_map = {**map_data, "roomGridB64": merge_plan["roomGridB64"]}
    remaining_ids = (set(existing_room_ids) - {drop_id}) | {keep_id}

    split_plan = plan_room_split(
        merged_map,
        remaining_ids,
        keep_id,
        x1,
        y1,
        x2,
        y2,
        min_area_m2=min_area_m2,
    )
    new_id = int(split_plan["newRoomId"])
    final_grid = base64.b64decode(split_plan["roomGridB64"])
    keep_cells = {idx for idx, rid in enumerate(final_grid[: w * h]) if rid == keep_id}
    new_cells = {idx for idx, rid in enumerate(final_grid[: w * h]) if rid == new_id}

    score_direct = len(keep_cells & orig_a) + len(new_cells & orig_b)
    score_swapped = len(keep_cells & orig_b) + len(new_cells & orig_a)
    if score_direct >= score_swapped:
        id_map = {keep_id: room_id_a, new_id: room_id_b}
    else:
        id_map = {keep_id: room_id_b, new_id: room_id_a}

    return {
        "keepId": keep_id,
        "dropId": drop_id,
        "newRoomId": new_id,
        "mergeRoomGridB64": merge_plan["roomGridB64"],
        "mergedAreaM2": merge_plan["mergedAreaM2"],
        "roomGridB64": split_plan["roomGridB64"],
        "keepAreaM2": split_plan["keepAreaM2"],
        "newAreaM2": split_plan["newAreaM2"],
        "line": split_plan["line"],
        "inheritFrom": id_map,
    }
