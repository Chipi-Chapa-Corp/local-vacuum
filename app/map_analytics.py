import base64
import hashlib
import json
import math
import sqlite3
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

BIN_SIZE = 40  # 40 world units = 20 cm x 20 cm cells
MAX_MAP_EVENTS = 500


class MapAnalyticsStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()
        self._latest_diff: dict[str, Any] = {"available": False, "added": [], "removed": [], "baselineTs": None}

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS heatmap_bins (
                    bx INTEGER NOT NULL,
                    by INTEGER NOT NULL,
                    visits INTEGER NOT NULL DEFAULT 0,
                    dwell_score REAL NOT NULL DEFAULT 0,
                    fault_score REAL NOT NULL DEFAULT 0,
                    last_ts REAL NOT NULL,
                    PRIMARY KEY (bx, by)
                );

                CREATE TABLE IF NOT EXISTS ingested_paths (
                    digest TEXT PRIMARY KEY,
                    ts REAL NOT NULL,
                    point_count INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS map_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    kind TEXT NOT NULL,
                    label TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    x INTEGER NOT NULL,
                    y INTEGER NOT NULL,
                    detail_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_map_events_ts ON map_events(ts DESC);

                CREATE TABLE IF NOT EXISTS map_baseline (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    ts REAL NOT NULL,
                    filename TEXT,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    origin_x INTEGER NOT NULL,
                    origin_y INTEGER NOT NULL,
                    res_m REAL NOT NULL,
                    cells_b64 TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _to_bin(self, x: float, y: float) -> tuple[int, int]:
        return int(math.floor(x / BIN_SIZE)), int(math.floor(y / BIN_SIZE))

    def record_event(
        self,
        kind: str,
        label: str,
        x: int,
        y: int,
        *,
        severity: str = "info",
        detail: dict[str, Any] | None = None,
        add_fault_heat: float = 0.0,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else now
        det = detail or {}
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO map_events (ts, kind, label, severity, x, y, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ts, kind, label, severity, int(x), int(y), json.dumps(det, ensure_ascii=False)),
            )
            ev_id = int(cur.lastrowid or 0)
            if add_fault_heat > 0:
                bx, by = self._to_bin(x, y)
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        weight = add_fault_heat if (dx == 0 and dy == 0) else add_fault_heat * 0.45
                        self._upsert_bin_locked(bx + dx, by + dy, 0, 0.0, weight, ts)
            self._conn.execute(
                "DELETE FROM map_events WHERE id NOT IN (SELECT id FROM map_events ORDER BY id DESC LIMIT ?)",
                (MAX_MAP_EVENTS,),
            )
            self._conn.commit()
        return {
            "id": ev_id,
            "ts": ts,
            "kind": kind,
            "label": label,
            "severity": severity,
            "x": int(x),
            "y": int(y),
            "detail": det,
        }

    def _upsert_bin_locked(
        self,
        bx: int,
        by: int,
        visits: int,
        dwell_score: float,
        fault_score: float,
        ts: float,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO heatmap_bins (bx, by, visits, dwell_score, fault_score, last_ts)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(bx, by) DO UPDATE SET
                visits = heatmap_bins.visits + excluded.visits,
                dwell_score = heatmap_bins.dwell_score + excluded.dwell_score,
                fault_score = heatmap_bins.fault_score + excluded.fault_score,
                last_ts = excluded.last_ts
            """,
            (bx, by, visits, dwell_score, fault_score, ts),
        )

    def ingest_path(
        self,
        points: list[dict[str, Any]],
        *,
        source_key: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        if not points:
            return {"ingested": False, "points": 0, "hotspots": []}
        ts = time.time() if now is None else now
        raw_sig = source_key or json.dumps([(int(p["x"]), int(p["y"])) for p in points], separators=(",", ":"))
        digest = hashlib.sha256(raw_sig.encode("utf-8")).hexdigest()[:24]

        with self._lock:
            exists = self._conn.execute("SELECT 1 FROM ingested_paths WHERE digest = ?", (digest,)).fetchone()
            if exists:
                return {"ingested": False, "points": len(points), "hotspots": []}

            bin_acc: dict[tuple[int, int], list[float]] = {}
            sharp_turns: list[tuple[int, int]] = []
            prev_heading: float | None = None

            for idx, pt in enumerate(points):
                x, y = int(pt["x"]), int(pt["y"])
                b = self._to_bin(x, y)
                acc = bin_acc.get(b)
                if acc is None:
                    acc = [0.0, 0.0]
                    bin_acc[b] = acc
                acc[0] += 1.0

                if idx > 0:
                    px, py = int(points[idx - 1]["x"]), int(points[idx - 1]["y"])
                    dx, dy = x - px, y - py
                    step = math.hypot(dx, dy)
                    if step < 12.0:
                        acc[1] += 1.2
                    if step >= 4.0:
                        heading = math.atan2(dy, dx)
                        if prev_heading is not None:
                            delta = abs((heading - prev_heading + math.pi) % (2 * math.pi) - math.pi)
                            if delta >= math.radians(95):
                                acc[1] += 2.0
                                sharp_turns.append((x, y))
                        prev_heading = heading

            for (bx, by), (vis, dwell) in bin_acc.items():
                self._upsert_bin_locked(bx, by, int(vis), dwell, 0.0, ts)

            hotspots = self._cluster_spin_hotspots(sharp_turns, bin_acc)
            for hs in hotspots:
                self._conn.execute(
                    "INSERT INTO map_events (ts, kind, label, severity, x, y, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        ts,
                        "spin",
                        f"Struggle / spin spot ({hs['turns']} turns)",
                        "warn",
                        hs["x"],
                        hs["y"],
                        json.dumps(hs, ensure_ascii=False),
                    ),
                )

            self._conn.execute(
                "INSERT INTO ingested_paths (digest, ts, point_count) VALUES (?, ?, ?)",
                (digest, ts, len(points)),
            )
            self._conn.commit()
        return {"ingested": True, "points": len(points), "hotspots": hotspots}

    def _cluster_spin_hotspots(
        self,
        sharp_turns: list[tuple[int, int]],
        bin_acc: dict[tuple[int, int], list[float]],
    ) -> list[dict[str, Any]]:
        if not sharp_turns:
            return []
        clusters: list[list[tuple[int, int]]] = []
        radius = 75.0
        for x, y in sharp_turns:
            placed = False
            for cl in clusters:
                cx = sum(p[0] for p in cl) / len(cl)
                cy = sum(p[1] for p in cl) / len(cl)
                if math.hypot(x - cx, y - cy) <= radius:
                    cl.append((x, y))
                    placed = True
                    break
            if not placed:
                clusters.append([(x, y)])

        out = []
        for cl in clusters:
            if len(cl) < 3:
                continue
            cx = int(round(sum(p[0] for p in cl) / len(cl)))
            cy = int(round(sum(p[1] for p in cl) / len(cl)))
            bx, by = self._to_bin(cx, cy)
            dwell = bin_acc.get((bx, by), [0.0, 0.0])[1]
            out.append({"x": cx, "y": cy, "turns": len(cl), "dwell": round(dwell, 1)})
        out.sort(key=lambda h: h["turns"], reverse=True)
        return out[:8]

    def ensure_baseline(self, map_data: dict[str, Any], *, filename: str | None = None, now: float | None = None) -> None:
        if not map_data or not map_data.get("cellTypesB64"):
            return
        with self._lock:
            row = self._conn.execute("SELECT id FROM map_baseline WHERE id = 1").fetchone()
            if row is not None:
                return
        self.set_baseline(map_data, filename=filename, now=now)

    def set_baseline(self, map_data: dict[str, Any], *, filename: str | None = None, now: float | None = None) -> dict[str, Any]:
        if not map_data or not map_data.get("cellTypesB64"):
            raise ValueError("No map available to set as baseline")
        ts = time.time() if now is None else now
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO map_baseline (id, ts, filename, width, height, origin_x, origin_y, res_m, cells_b64)
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    ts = excluded.ts,
                    filename = excluded.filename,
                    width = excluded.width,
                    height = excluded.height,
                    origin_x = excluded.origin_x,
                    origin_y = excluded.origin_y,
                    res_m = excluded.res_m,
                    cells_b64 = excluded.cells_b64
                """,
                (
                    ts,
                    filename or map_data.get("file") or "baseline.bin",
                    int(map_data["width"]),
                    int(map_data["height"]),
                    int(map_data["originX"]),
                    int(map_data["originY"]),
                    float(map_data.get("resolutionM", 0.05)),
                    str(map_data["cellTypesB64"]),
                ),
            )
            self._conn.commit()
        self._latest_diff = {"available": True, "added": [], "removed": [], "baselineTs": ts}
        return {"ts": ts, "filename": filename or map_data.get("file")}

    def compute_diff(
        self,
        current_map: dict[str, Any] | None,
        rooms: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if not current_map or not current_map.get("cellTypesB64"):
            self._latest_diff = {"available": False, "added": [], "removed": [], "baselineTs": None}
            return self._latest_diff
        with self._lock:
            base = self._conn.execute("SELECT * FROM map_baseline WHERE id = 1").fetchone()
        if base is None:
            self.set_baseline(current_map)
            return self._latest_diff

        bw, bh = int(base["width"]), int(base["height"])
        box, boy = int(base["origin_x"]), int(base["origin_y"])
        b_cells = base64.b64decode(base["cells_b64"])

        cw, ch = int(current_map["width"]), int(current_map["height"])
        cox, coy = int(current_map["originX"]), int(current_map["originY"])
        res_m = float(current_map.get("resolutionM", 0.05))
        step = max(1, int(round(res_m * 200)))
        c_cells = base64.b64decode(current_map["cellTypesB64"])
        c_rooms = base64.b64decode(current_map["roomGridB64"]) if current_map.get("roomGridB64") else None
        room_names = {int(r["id"]): str(r["name"]) for r in rooms}

        def base_has_obs_near(wx: int, wy: int) -> bool:
            bgx = int(round((wx - box) / step))
            bgy = int(round((boy - wy) / step))
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    nx, ny = bgx + dx, bgy + dy
                    if 0 <= nx < bw and 0 <= ny < bh and b_cells[ny * bw + nx] == 1:
                        return True
            return False

        def base_was_floor(wx: int, wy: int) -> bool:
            bgx = int(round((wx - box) / step))
            bgy = int(round((boy - wy) / step))
            return 0 <= bgx < bw and 0 <= bgy < bh and b_cells[bgy * bw + bgx] in (2, 3)

        def curr_has_obs_near(wx: int, wy: int) -> bool:
            cgx = int(round((wx - cox) / step))
            cgy = int(round((coy - wy) / step))
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    nx, ny = cgx + dx, cgy + dy
                    if 0 <= nx < cw and 0 <= ny < ch and c_cells[ny * cw + nx] == 1:
                        return True
            return False

        added_pts: set[tuple[int, int]] = set()
        for gy in range(ch):
            wy = coy - gy * step
            for gx in range(cw):
                if c_cells[gy * cw + gx] != 1:
                    continue
                wx = cox + gx * step
                if base_was_floor(wx, wy) and not base_has_obs_near(wx, wy):
                    added_pts.add((gx, gy))

        removed_pts: set[tuple[int, int]] = set()
        for bgy in range(bh):
            wy = boy - bgy * step
            for bgx in range(bw):
                if b_cells[bgy * bw + bgx] != 1:
                    continue
                wx = box + bgx * step
                cgx = int(round((wx - cox) / step))
                cgy = int(round((coy - wy) / step))
                if 0 <= cgx < cw and 0 <= cgy < ch and c_cells[cgy * cw + cgx] in (2, 3) and not curr_has_obs_near(wx, wy):
                    removed_pts.add((cgx, cgy))

        def cluster_cells(pts: set[tuple[int, int]], kind: str, min_cells: int) -> list[dict[str, Any]]:
            rem = set(pts)
            out: list[dict[str, Any]] = []
            idx = 0
            while rem:
                start = rem.pop()
                q = deque([start])
                comp = [start]
                while q:
                    x, y = q.popleft()
                    for dy in (-1, 0, 1):
                        for dx in (-1, 0, 1):
                            if not dx and not dy:
                                continue
                            nb = (x + dx, y + dy)
                            if nb in rem:
                                rem.remove(nb)
                                comp.append(nb)
                                q.append(nb)
                if len(comp) < min_cells:
                    continue
                idx += 1
                xs = [cox + p[0] * step for p in comp]
                ys = [coy - p[1] * step for p in comp]
                x1, x2 = min(xs), max(xs) + step
                y1, y2 = min(ys) - step, max(ys)
                cx = int(round((x1 + x2) / 2))
                cy = int(round((y1 + y2) / 2))
                rid = None
                if c_rooms is not None:
                    for gx, gy in comp:
                        for dy in (-1, 0, 1):
                            for dx in (-1, 0, 1):
                                nx, ny = gx + dx, gy + dy
                                if 0 <= nx < cw and 0 <= ny < ch:
                                    r = int(c_rooms[ny * cw + nx])
                                    if 0 < r < 255:
                                        rid = r
                                        break
                            if rid is not None:
                                break
                        if rid is not None:
                            break
                out.append(
                    {
                        "id": f"diff_{kind}_{idx}",
                        "kind": kind,
                        "x1": x1,
                        "y1": y1,
                        "x2": x2,
                        "y2": y2,
                        "center": {"x": cx, "y": cy},
                        "areaM2": round(len(comp) * res_m * res_m, 2),
                        "cells": len(comp),
                        "roomId": rid,
                        "roomName": room_names.get(rid) if rid is not None else None,
                    }
                )
            out.sort(key=lambda d: d["cells"], reverse=True)
            return out[:24]

        self._latest_diff = {
            "available": True,
            "baselineTs": float(base["ts"]),
            "baselineFile": base["filename"],
            "added": cluster_cells(added_pts, "added", min_cells=2),
            "removed": cluster_cells(removed_pts, "removed", min_cells=3),
        }
        return self._latest_diff

    def clear_heatmap(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM heatmap_bins")
            self._conn.execute("DELETE FROM ingested_paths")
            self._conn.execute("DELETE FROM map_events")
            self._conn.commit()

    def layers_payload(self) -> dict[str, Any]:
        with self._lock:
            bin_rows = self._conn.execute(
                "SELECT bx, by, visits, dwell_score, fault_score, last_ts FROM heatmap_bins"
            ).fetchall()
            event_rows = self._conn.execute(
                "SELECT id, ts, kind, label, severity, x, y, detail_json FROM map_events ORDER BY ts DESC LIMIT 80"
            ).fetchall()
            base_row = self._conn.execute("SELECT ts, filename FROM map_baseline WHERE id = 1").fetchone()

        scored = []
        max_score = 1.0
        for r in bin_rows:
            score = float(r["visits"]) + float(r["dwell_score"]) * 1.8 + float(r["fault_score"]) * 4.5
            if score > max_score:
                max_score = score
            scored.append((r, score))

        heat_cells = []
        hotspots = []
        for r, score in scored:
            intensity = round(min(1.0, math.log1p(score) / math.log1p(max_score)), 3) if max_score > 0 else 0.0
            cx = int(r["bx"] * BIN_SIZE + BIN_SIZE // 2)
            cy = int(r["by"] * BIN_SIZE + BIN_SIZE // 2)
            cell = {
                "x": cx,
                "y": cy,
                "size": BIN_SIZE,
                "visits": int(r["visits"]),
                "dwell": round(float(r["dwell_score"]), 1),
                "faults": round(float(r["fault_score"]), 1),
                "intensity": intensity,
            }
            heat_cells.append(cell)
            if r["fault_score"] >= 1.5 or r["dwell_score"] >= 4.0:
                hotspots.append(cell)

        hotspots.sort(key=lambda c: (c["faults"], c["dwell"], c["visits"]), reverse=True)

        events = [
            {
                "id": int(e["id"]),
                "ts": float(e["ts"]),
                "kind": e["kind"],
                "label": e["label"],
                "severity": e["severity"],
                "x": int(e["x"]),
                "y": int(e["y"]),
                "detail": json.loads(e["detail_json"]),
            }
            for e in event_rows
        ]

        return {
            "binSize": BIN_SIZE,
            "heatmap": heat_cells,
            "hotspots": hotspots[:12],
            "events": events,
            "diff": self._latest_diff,
            "baseline": {"ts": float(base_row["ts"]), "filename": base_row["filename"]} if base_row else None,
        }
