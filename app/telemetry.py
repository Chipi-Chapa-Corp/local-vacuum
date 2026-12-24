import json
import sqlite3
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

from app.protocol import decode_faults

ACTIVE_CLEAN_STATUSES = {"cleaning", "zone_clean", "part_clean", "wall_follow", "spiral"}
CHARGING_STATUSES = {"charging", "charge_done", "goto_charge", "dust_collect", "dust_collecting"}
MAX_DP_LOG_ROWS = 50_000
MAX_BATTERY_ROWS = 20_000


class TelemetryStore:
    def __init__(self, db_path: Path, dp_names: dict[str, str]) -> None:
        self.db_path = db_path
        self.dp_names = dp_names
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

        self._active_run: dict[str, Any] | None = None
        self._last_battery: int | None = None
        self._last_status: str = ""
        self._off_dock_since: float | None = None
        self._off_dock_start_battery: int | None = None
        self._writes_since_prune = 0

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS dp_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    dp_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    value_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_dp_log_ts ON dp_log(ts DESC);
                CREATE INDEX IF NOT EXISTS idx_dp_log_dp ON dp_log(dp_id, ts DESC);

                CREATE TABLE IF NOT EXISTS dp_catalog (
                    dp_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    known INTEGER NOT NULL,
                    first_seen REAL NOT NULL,
                    last_seen REAL NOT NULL,
                    updates INTEGER NOT NULL,
                    last_value_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS battery_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    battery INTEGER NOT NULL,
                    status TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_battery_ts ON battery_samples(ts DESC);

                CREATE TABLE IF NOT EXISTS cleaning_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at REAL NOT NULL,
                    ended_at REAL NOT NULL,
                    mode TEXT NOT NULL,
                    target_json TEXT,
                    area_m2 REAL NOT NULL,
                    duration_min REAL NOT NULL,
                    battery_start INTEGER,
                    battery_end INTEGER,
                    suction TEXT,
                    water TEXT,
                    faults_json TEXT NOT NULL,
                    outcome TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_runs_started ON cleaning_runs(started_at DESC);
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def record_dps(
        self,
        changed: dict[str, Any],
        full_dps: dict[str, Any],
        *,
        active_target: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        if not changed:
            return
        with self._lock:
            for dp_id, val in changed.items():
                name = self.dp_names.get(dp_id, f"dp_{dp_id}")
                known = 1 if dp_id in self.dp_names else 0
                val_json = json.dumps(val, ensure_ascii=False)
                self._conn.execute(
                    "INSERT INTO dp_log (ts, dp_id, name, value_json) VALUES (?, ?, ?, ?)",
                    (ts, dp_id, name, val_json),
                )
                self._conn.execute(
                    """
                    INSERT INTO dp_catalog (dp_id, name, known, first_seen, last_seen, updates, last_value_json)
                    VALUES (?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(dp_id) DO UPDATE SET
                        name = excluded.name,
                        known = excluded.known,
                        last_seen = excluded.last_seen,
                        updates = dp_catalog.updates + 1,
                        last_value_json = excluded.last_value_json
                    """,
                    (dp_id, name, known, ts, ts, val_json),
                )

            status = str(full_dps.get("5", "") or "")
            bat_raw = full_dps.get("8")
            battery = int(bat_raw) if isinstance(bat_raw, (int, float)) and not isinstance(bat_raw, bool) else None

            if battery is not None and (battery != self._last_battery or status != self._last_status):
                self._conn.execute(
                    "INSERT INTO battery_samples (ts, battery, status) VALUES (?, ?, ?)",
                    (ts, battery, status),
                )
                self._last_battery = battery

            self._update_off_dock_locked(ts, status, battery)
            self._update_cleaning_run_locked(ts, full_dps, status, battery, active_target)
            self._last_status = status

            self._writes_since_prune += len(changed)
            if self._writes_since_prune >= 250:
                self._prune_locked()
                self._writes_since_prune = 0
            self._conn.commit()

    def _update_off_dock_locked(self, ts: float, status: str, battery: int | None) -> None:
        st_low = status.lower()
        if st_low in CHARGING_STATUSES or "dust" in st_low or "charge" in st_low:
            self._off_dock_since = None
            self._off_dock_start_battery = None
            return
        if st_low in ("sleep", "standby", "paused"):
            if self._off_dock_since is None:
                self._off_dock_since = ts
                self._off_dock_start_battery = battery
            elif self._off_dock_start_battery is None and battery is not None:
                self._off_dock_start_battery = battery
            elif battery is not None and self._off_dock_start_battery is not None and battery > self._off_dock_start_battery:
                self._off_dock_start_battery = battery
        elif st_low in ACTIVE_CLEAN_STATUSES:
            self._off_dock_since = None
            self._off_dock_start_battery = None

    def _update_cleaning_run_locked(
        self,
        ts: float,
        full_dps: dict[str, Any],
        status: str,
        battery: int | None,
        active_target: dict[str, Any] | None,
    ) -> None:
        cleaning_flag = bool(full_dps.get("1", False))
        is_active = cleaning_flag or status in ACTIVE_CLEAN_STATUSES
        faults = decode_faults(int(full_dps.get("28", 0) or 0))
        area = float(full_dps.get("7", 0) or 0)
        clean_time = float(full_dps.get("6", 0) or 0)

        if is_active:
            if self._active_run is None:
                self._active_run = {
                    "started_at": ts,
                    "mode": str(full_dps.get("4", "smart") or "smart"),
                    "target": active_target,
                    "peak_area": area,
                    "peak_time": clean_time,
                    "battery_start": battery,
                    "battery_end": battery,
                    "suction": str(full_dps.get("9", "") or ""),
                    "water": str(full_dps.get("10", "") or ""),
                    "faults": set(faults),
                }
            else:
                run = self._active_run
                run["peak_area"] = max(run["peak_area"], area)
                run["peak_time"] = max(run["peak_time"], clean_time)
                if battery is not None:
                    run["battery_end"] = battery
                if active_target and not run.get("target"):
                    run["target"] = active_target
                run["faults"].update(faults)
        elif self._active_run is not None and status != "paused":
            run = self._active_run
            self._active_run = None
            wall_min = max(0.0, (ts - run["started_at"]) / 60.0)
            dur_min = round(max(run["peak_time"], wall_min), 2)
            area_m2 = round(run["peak_area"], 2)
            if dur_min >= 0.25 or area_m2 >= 1.0 or run["faults"]:
                outcome = "fault" if run["faults"] else ("docked" if status in CHARGING_STATUSES else "stopped")
                self._conn.execute(
                    """
                    INSERT INTO cleaning_runs (
                        started_at, ended_at, mode, target_json, area_m2, duration_min,
                        battery_start, battery_end, suction, water, faults_json, outcome
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run["started_at"],
                        ts,
                        run["mode"],
                        json.dumps(run["target"], ensure_ascii=False) if run["target"] else None,
                        area_m2,
                        dur_min,
                        run["battery_start"],
                        battery if battery is not None else run["battery_end"],
                        run["suction"],
                        run["water"],
                        json.dumps(sorted(run["faults"])),
                        outcome,
                    ),
                )

    def _prune_locked(self) -> None:
        self._conn.execute(
            "DELETE FROM dp_log WHERE id NOT IN (SELECT id FROM dp_log ORDER BY id DESC LIMIT ?)",
            (MAX_DP_LOG_ROWS,),
        )
        self._conn.execute(
            "DELETE FROM battery_samples WHERE id NOT IN (SELECT id FROM battery_samples ORDER BY id DESC LIMIT ?)",
            (MAX_BATTERY_ROWS,),
        )

    def off_dock_alert(self, *, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else now
        with self._lock:
            if self._off_dock_since is None:
                return None
            idle_min = (ts - self._off_dock_since) / 60.0
            dropped = (
                (self._off_dock_start_battery - self._last_battery)
                if self._off_dock_start_battery is not None and self._last_battery is not None
                else 0
            )
            if dropped < 2 and idle_min < 20.0:
                return None
            return {
                "active": True,
                "status": self._last_status,
                "sinceTs": self._off_dock_since,
                "idleMin": round(idle_min, 1),
                "startBattery": self._off_dock_start_battery,
                "battery": self._last_battery,
                "droppedPct": max(0, dropped),
                "message": (
                    f"Asleep off dock for {round(idle_min)} min (battery {self._off_dock_start_battery}% → {self._last_battery}%)"
                    if dropped >= 2
                    else f"Idle off dock for {round(idle_min)} min ({self._last_battery}%)"
                ),
            }

    def analytics_payload(self, full_dps: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        with self._lock:
            run_rows = self._conn.execute(
                "SELECT * FROM cleaning_runs ORDER BY started_at DESC LIMIT 40"
            ).fetchall()
            bat_rows = self._conn.execute(
                "SELECT ts, battery, status FROM battery_samples WHERE ts >= ? ORDER BY ts ASC LIMIT 240",
                (ts - 86400,),
            ).fetchall()
            if not bat_rows:
                bat_rows = self._conn.execute(
                    "SELECT ts, battery, status FROM battery_samples ORDER BY ts DESC LIMIT 80"
                ).fetchall()
                bat_rows.reverse()
            cat_rows = self._conn.execute(
                "SELECT * FROM dp_catalog ORDER BY known ASC, CAST(dp_id AS INTEGER) ASC, dp_id ASC"
            ).fetchall()
            recent_dp_rows = self._conn.execute(
                "SELECT ts, dp_id, name, value_json FROM dp_log ORDER BY id DESC LIMIT 40"
            ).fetchall()

        runs = []
        fault_counter: Counter[str] = Counter()
        total_tracked_area = 0.0
        total_tracked_min = 0.0
        total_bat_drop = 0.0
        bat_area_sum = 0.0

        for r in run_rows:
            faults = json.loads(r["faults_json"])
            for f in faults:
                fault_counter[f] += 1
            area = float(r["area_m2"])
            dur = float(r["duration_min"])
            b_start = r["battery_start"]
            b_end = r["battery_end"]
            b_drop = (b_start - b_end) if b_start is not None and b_end is not None and b_start >= b_end else None
            total_tracked_area += area
            total_tracked_min += dur
            if b_drop is not None and area > 0:
                total_bat_drop += b_drop
                bat_area_sum += area
            runs.append(
                {
                    "id": r["id"],
                    "startedAt": r["started_at"],
                    "endedAt": r["ended_at"],
                    "mode": r["mode"],
                    "target": json.loads(r["target_json"]) if r["target_json"] else None,
                    "areaM2": area,
                    "durationMin": dur,
                    "minPerM2": round(dur / area, 2) if area > 0 else None,
                    "batteryStart": b_start,
                    "batteryEnd": b_end,
                    "batteryDrop": b_drop,
                    "suction": r["suction"],
                    "water": r["water"],
                    "faults": faults,
                    "outcome": r["outcome"],
                }
            )

        dp_catalog = []
        unknown_dps = []
        for c in cat_rows:
            entry = {
                "dpId": c["dp_id"],
                "name": c["name"],
                "known": bool(c["known"]),
                "firstSeen": c["first_seen"],
                "lastSeen": c["last_seen"],
                "updates": int(c["updates"]),
                "value": json.loads(c["last_value_json"]),
            }
            dp_catalog.append(entry)
            if not entry["known"]:
                unknown_dps.append(entry)

        recent_dps = [
            {
                "ts": row["ts"],
                "dpId": row["dp_id"],
                "name": row["name"],
                "value": json.loads(row["value_json"]),
            }
            for row in recent_dp_rows
        ]

        summary = {
            "lifetimeAreaM2": int(full_dps.get("29", 0) or 0),
            "lifetimeRuns": int(full_dps.get("30", 0) or 0),
            "lifetimeHours": round(int(full_dps.get("31", 0) or 0) / 60.0, 1),
            "trackedRuns": len(runs),
            "trackedAreaM2": round(total_tracked_area, 1),
            "avgAreaM2": round(total_tracked_area / len(runs), 1) if runs else 0.0,
            "avgDurationMin": round(total_tracked_min / len(runs), 1) if runs else 0.0,
            "avgMinPerM2": round(total_tracked_min / total_tracked_area, 2) if total_tracked_area > 0 else None,
            "avgBatteryPerM2": round(total_bat_drop / bat_area_sum, 2) if bat_area_sum > 0 else None,
            "topFaults": [{"fault": k, "count": v} for k, v in fault_counter.most_common(6)],
            "discoveredDps": len(dp_catalog),
            "unknownDpCount": len(unknown_dps),
        }

        return {
            "summary": summary,
            "offDockAlert": self.off_dock_alert(now=ts),
            "activeRun": (
                {
                    "startedAt": self._active_run["started_at"],
                    "mode": self._active_run["mode"],
                    "areaM2": round(self._active_run["peak_area"], 2),
                    "durationMin": round(max(self._active_run["peak_time"], (ts - self._active_run["started_at"]) / 60.0), 2),
                    "batteryStart": self._active_run["battery_start"],
                    "faults": sorted(self._active_run["faults"]),
                }
                if self._active_run
                else None
            ),
            "runs": runs,
            "batterySeries": [{"ts": r["ts"], "battery": r["battery"], "status": r["status"]} for r in bat_rows],
            "dpCatalog": dp_catalog,
            "unknownDps": unknown_dps,
            "recentDps": recent_dps,
            "rawDps": dict(full_dps),
        }
