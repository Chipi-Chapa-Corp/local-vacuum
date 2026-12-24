import hashlib
import io
import json
import subprocess
import tarfile
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

PRESET_LABELS: dict[str, str] = {
    "maxim_18_memes.tar.gz": "Maxim 18+ & Memes",
    "stock_english.tar.gz": "Stock English",
}

GROUP_ORDER: dict[str, int] = {
    "cleaning": 0,
    "modes": 1,
    "dock": 2,
    "status": 3,
    "alerts": 4,
    "pack": 5,
}

SENCOR_CUE_MAP: dict[str, tuple[str, str, str | None]] = {
    "Q006.mp3": ("Start cleaning", "cleaning", None),
    "Q007.mp3": ("Pause", "cleaning", None),
    "Q013.mp3": ("Pause (alt)", "cleaning", None),
    "Q008.mp3": ("Resume cleaning", "cleaning", None),
    "Q016.mp3": ("Resume cleaning (alt)", "cleaning", None),
    "Q010.mp3": ("Cleaning completed", "cleaning", None),
    "Q065.mp3": ("Room cleaning", "cleaning", None),
    "Q044.mp3": ("Area cleaning", "cleaning", None),
    "Q009.mp3": ("Spot cleaning", "cleaning", None),
    "Q030.mp3": ("Spot cleaning (alt)", "cleaning", None),
    "Q109.mp3": ("Start mopping", "cleaning", None),
    "Q159.mp3": ("Resume mopping", "cleaning", None),
    "Q047.mp3": ("Start scheduled cleaning", "cleaning", None),
    "Q023.mp3": ("New area detected, start cleaning and mapping area", "cleaning", None),
    "Q048.mp3": ("Relocating, please wait", "cleaning", None),
    "Q003.mp3": ("Ready for cleaning", "cleaning", None),
    "Q185.mp3": ("Suction off", "modes", None),
    "Q186.mp3": ("Quiet suction", "modes", None),
    "Q187.mp3": ("Standard suction", "modes", None),
    "Q188.mp3": ("Strong suction", "modes", None),
    "Q189.mp3": ("Max suction", "modes", None),
    "Q181.mp3": ("Mopping off", "modes", None),
    "Q182.mp3": ("Low mopping", "modes", None),
    "Q183.mp3": ("Standard mopping", "modes", None),
    "Q184.mp3": ("High mopping", "modes", None),
    "Q064.mp3": ("Sweep up mode", "modes", None),
    "Q012.mp3": ("Return to charging dock", "dock", None),
    "Q312.mp3": ("Return to auto-clean station", "dock", None),
    "Q014.mp3": ("Charging", "dock", None),
    "Q165.mp3": ("Charging (alt)", "dock", None),
    "Q080.mp3": ("Dust collection started", "dock", "dust_now"),
    "Q011.mp3": ("Low battery, return to charging dock", "dock", None),
    "Q017.mp3": ("Low battery, please try again later", "dock", None),
    "Q042.mp3": ("Low battery, turn off", "dock", None),
    "Q043.mp3": ("Not possible to turn off robot vacuum at the charging dock", "dock", None),
    "Q152.mp3": ("Dust collecting, please try again later", "dock", None),
    "Q166.mp3": ("Too frequent dust collection, please try again later", "dock", None),
    "Q045.mp3": ("Hi, here I am", "status", "seek"),
    "Q107.mp3": ("Music (volume cue)", "status", None),
    "Q001.mp3": ("Hello, enjoy smart living with Sencor", "status", None),
    "Q100.mp3": ("I'm awake", "status", None),
    "Q022.mp3": ("Goodbye", "status", None),
    "Q055.mp3": ("Robot restart", "status", None),
    "Q061.mp3": ("Mop installed", "status", None),
    "Q062.mp3": ("Mop removed", "status", None),
    "Q021.mp3": ("Dustbin installed", "status", None),
    "Q020.mp3": ("Dustbin removed", "status", None),
    "Q004.mp3": ("Wi-Fi connection activated", "status", None),
    "Q005.mp3": ("Ready for Wi-Fi connection", "status", None),
    "Q079.mp3": ("Connecting to Wi-Fi, please wait", "status", None),
    "Q015.mp3": ("Wi-Fi connection failed", "status", None),
    "Q103.mp3": ("Incorrect password", "status", None),
    "Q018.mp3": ("Start firmware update", "status", None),
    "Q0123.mp3": ("Upgrading, please don't turn off the robot", "status", None),
    "Q019.mp3": ("Upgrading succeeded", "status", None),
    "Q070.mp3": ("Upgrading failed", "status", None),
    "Q024.mp3": ("Dustbin isn't installed", "alerts", None),
    "Q082.mp3": ("Dust bag is full, please empty", "alerts", None),
    "Q083.mp3": ("Dust bag not inserted", "alerts", None),
    "Q151.mp3": ("The cover of the auto-clean station is not well closed", "alerts", None),
    "Q163.mp3": ("Please check whether the auto-clean station duct is blocked", "alerts", None),
    "Q034.mp3": ("Robot is stuck, please restart in another area", "alerts", None),
    "Q035.mp3": ("Please place the vacuum on a flat surface", "alerts", None),
    "Q125.mp3": ("Please place the vacuum on a flat surface (alt)", "alerts", None),
    "Q126.mp3": ("Unable to reach destination, please select a new destination", "alerts", None),
    "Q127.mp3": ("Please place outside of no-go areas and restart", "alerts", None),
    "Q129.mp3": ("Place the robot off the carpet before mopping", "alerts", None),
    "Q039.mp3": ("Return to charging dock failed. Cleaning station not located", "alerts", None),
    "Q339.mp3": ("Failed to return to the auto-clean station, please put the robot back to the auto-clean station", "alerts", None),
    "Q072.mp3": ("Relocalizing failed", "alerts", None),
    "Q073.mp3": ("Relocalizing failed (alt)", "alerts", None),
    "Q128.mp3": ("Charging error", "alerts", None),
    "Q031.mp3": ("Bumper stuck", "alerts", None),
    "Q120.mp3": ("Laser bumper stuck", "alerts", None),
    "Q037.mp3": ("Main brush error", "alerts", None),
    "Q135.mp3": ("Main brush error (alt)", "alerts", None),
    "Q038.mp3": ("Side brush error", "alerts", None),
    "Q137.mp3": ("Side brush error (alt)", "alerts", None),
    "Q040.mp3": ("Left wheel error", "alerts", None),
    "Q041.mp3": ("Right wheel error", "alerts", None),
    "Q138.mp3": ("Fan error", "alerts", None),
    "Q028.mp3": ("Infrared anti-collision sensor error", "alerts", None),
    "Q029.mp3": ("Wall follow sensor error", "alerts", None),
    "Q117.mp3": ("Anti-falling sensor error", "alerts", None),
    "Q130.mp3": ("Laser error", "alerts", None),
    "Q131.mp3": ("Laser error (alt)", "alerts", None),
    "Q139.mp3": ("Laser error (alt 2)", "alerts", None),
}

SENCOR_CUE_ORDER: dict[str, int] = {name: i for i, name in enumerate(SENCOR_CUE_MAP)}

DEFAULT_CUES: list[dict[str, Any]] = [
    {"id": Path(fn).stem, "label": label, "group": group, "filename": fn, "archivePath": f"./{fn}", "robotTrigger": trigger}
    for fn, (label, group, trigger) in SENCOR_CUE_MAP.items()
]

AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".aac", ".m4a", ".flac", ".pcm"}


class VoiceStudio:
    def __init__(self, voices_dir: Path) -> None:
        self.voices_dir = voices_dir
        self.cues_dir = voices_dir / "cues"
        self.stock_dir = voices_dir / "stock"
        self.presets_dir = voices_dir / "presets"
        self.cues_dir.mkdir(parents=True, exist_ok=True)
        self.stock_dir.mkdir(parents=True, exist_ok=True)
        self.presets_dir.mkdir(parents=True, exist_ok=True)
        self.manifest_path = voices_dir / "studio.json"
        self.state = self._load_manifest()
        bundled = self.voices_dir / "stock_english.tar.gz"
        if not self.state.get("sourceArchive") and bundled.exists():
            self.import_archive(bundled.name, bundled.read_bytes(), persist_archive=False)

    def _load_manifest(self) -> dict[str, Any]:
        if self.manifest_path.exists():
            try:
                loaded = json.loads(self.manifest_path.read_text())
                if isinstance(loaded, dict) and isinstance(loaded.get("cues"), list):
                    return loaded
            except Exception:
                pass
        return {
            "sourceArchive": None,
            "archiveFormat": "tar.gz",
            "voiceId": 99,
            "lastBuiltFile": None,
            "lastBuiltMd5": None,
            "lastBuiltAt": None,
            "cues": [
                {
                    **c,
                    "source": "stock",
                    "hasAudio": False,
                    "muted": False,
                    "size": 0,
                    "updatedAt": None,
                }
                for c in DEFAULT_CUES
            ],
        }

    def save(self) -> None:
        self.manifest_path.write_text(json.dumps(self.state, indent=2, ensure_ascii=False))

    def _find_cue(self, cue_id: str) -> dict[str, Any]:
        for c in self.state["cues"]:
            if c["id"] == cue_id:
                return c
        raise KeyError(f"Unknown cue: {cue_id}")

    def cue_path(self, cue_id: str) -> Path:
        cue = self._find_cue(cue_id)
        return self.cues_dir / Path(cue["filename"]).name

    def snapshot(self) -> dict[str, Any]:
        cues_out = []
        for c in self.state["cues"]:
            name = Path(c["filename"]).name
            p = self.cues_dir / name
            exists = p.exists() and p.stat().st_size > 0
            cues_out.append(
                {
                    **c,
                    "hasAudio": exists,
                    "hasStock": (self.stock_dir / name).exists(),
                    "size": p.stat().st_size if exists else 0,
                }
            )
        return {
            "sourceArchive": self.state.get("sourceArchive"),
            "archiveFormat": self.state.get("archiveFormat", "tar.gz"),
            "voiceId": int(self.state.get("voiceId", 99)),
            "lastBuiltFile": self.state.get("lastBuiltFile"),
            "lastBuiltMd5": self.state.get("lastBuiltMd5"),
            "lastBuiltAt": self.state.get("lastBuiltAt"),
            "hasStockPack": bool(self.state.get("sourceArchive")),
            "presets": self.list_presets(),
            "cues": cues_out,
        }

    def list_presets(self) -> list[dict[str, str]]:
        found: dict[str, Path] = {}
        stock = self.voices_dir / "stock_english.tar.gz"
        if stock.exists():
            found[stock.name] = stock
        if self.presets_dir.exists():
            for p in sorted(self.presets_dir.glob("*.tar.gz")):
                found[p.name] = p
        ordered = sorted(found.keys(), key=lambda fn: (0 if fn == "maxim_18_memes.tar.gz" else 1 if fn == "stock_english.tar.gz" else 2, fn))
        return [
            {
                "id": fn,
                "label": PRESET_LABELS.get(fn, Path(fn).stem.replace("_", " ").title()),
            }
            for fn in ordered
        ]

    def load_preset(self, preset_id: str) -> dict[str, Any]:
        safe = Path(preset_id).name
        candidates = [self.presets_dir / safe, self.voices_dir / safe]
        for p in candidates:
            if p.exists() and p.is_file():
                return self.import_archive(safe, p.read_bytes(), persist_archive=False)
        raise FileNotFoundError(f"Preset not found: {safe}")

    def synthesize_maxim_tts(self, text: str) -> bytes:
        clean = text.strip()
        if not clean:
            raise ValueError("Text is empty")
        if len(clean) > 300:
            raise ValueError("Keep text under 300 characters")
        payload = urllib.parse.urlencode({"msg": clean, "lang": "Maxim", "source": "ttsmp3"}).encode()
        req = urllib.request.Request(
            "https://ttsmp3.com/makemp3_new.php",
            data=payload,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://ttsmp3.com/"},
        )
        resp = json.loads(urllib.request.urlopen(req, timeout=15).read())
        if resp.get("Error") != 0 or not resp.get("URL"):
            raise RuntimeError(resp.get("Text") or "Maxim TTS synthesis failed")
        raw = urllib.request.urlopen(
            urllib.request.Request(resp["URL"], headers={"User-Agent": "Mozilla/5.0"}),
            timeout=15,
        ).read()
        return self.transcode_to_mp3_bytes(raw)

    def transcode_to_mp3_bytes(self, raw_bytes: bytes) -> bytes:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                "pipe:0",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-b:a",
                "64k",
                "-f",
                "mp3",
                "pipe:1",
            ],
            input=raw_bytes,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            raise RuntimeError(proc.stderr.decode("utf-8", errors="ignore").strip() or "ffmpeg conversion failed")
        return proc.stdout

    def _transcode_to_mp3(self, raw_bytes: bytes, dest: Path) -> None:
        dest.write_bytes(self.transcode_to_mp3_bytes(raw_bytes))

    def set_cue_audio(self, cue_id: str, raw_bytes: bytes) -> dict[str, Any]:
        cue = self._find_cue(cue_id)
        dest = self.cues_dir / Path(cue["filename"]).name
        backup = self.cues_dir / f".unmuted_{dest.name}"
        if backup.exists():
            backup.unlink()
        if dest.suffix.lower() == ".mp3":
            self._transcode_to_mp3(raw_bytes, dest)
        else:
            dest.write_bytes(raw_bytes)
        cue["source"] = "custom"
        cue["muted"] = False
        cue["hasAudio"] = True
        cue["size"] = dest.stat().st_size
        cue["updatedAt"] = time.time()
        self.save()
        return self.snapshot()

    def reset_cue(self, cue_id: str) -> dict[str, Any]:
        cue = self._find_cue(cue_id)
        name = Path(cue["filename"]).name
        stock_src = self.stock_dir / name
        if not stock_src.exists():
            raise FileNotFoundError(f"No stock audio stored for {cue_id}")
        dest = self.cues_dir / name
        backup = self.cues_dir / f".unmuted_{name}"
        if backup.exists():
            backup.unlink()
        raw = stock_src.read_bytes()
        dest.write_bytes(raw)
        cue["source"] = "stock"
        cue["muted"] = False
        cue["hasAudio"] = True
        cue["size"] = len(raw)
        cue["updatedAt"] = time.time()
        self.save()
        return self.snapshot()

    def toggle_mute_cue(self, cue_id: str) -> dict[str, Any]:
        cue = self._find_cue(cue_id)
        name = Path(cue["filename"]).name
        dest = self.cues_dir / name
        backup = self.cues_dir / f".unmuted_{name}"
        stock_src = self.stock_dir / name
        if cue.get("muted"):
            cue["muted"] = False
            if backup.exists():
                dest.write_bytes(backup.read_bytes())
                backup.unlink()
                cue["source"] = cue.get("prevSource", "stock")
                cue["hasAudio"] = True
                cue["size"] = dest.stat().st_size
            elif stock_src.exists():
                dest.write_bytes(stock_src.read_bytes())
                cue["source"] = "stock"
                cue["hasAudio"] = True
                cue["size"] = dest.stat().st_size
            else:
                if dest.exists():
                    dest.unlink()
                cue["source"] = "stock"
                cue["hasAudio"] = False
                cue["size"] = 0
            cue["updatedAt"] = time.time()
            self.save()
            return self.snapshot()
        if dest.exists() and dest.stat().st_size > 0:
            backup.write_bytes(dest.read_bytes())
            cue["prevSource"] = cue.get("source", "stock")
        return self.silence_cue(cue_id)

    def silence_cue(self, cue_id: str) -> dict[str, Any]:
        cue = self._find_cue(cue_id)
        dest = self.cues_dir / Path(cue["filename"]).name
        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=16000:cl=mono",
                "-t",
                "0.12",
                "-b:a",
                "64k",
                "-f",
                "mp3",
                str(dest),
            ],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.decode("utf-8", errors="ignore").strip() or "ffmpeg silence failed")
        cue["source"] = "muted"
        cue["muted"] = True
        cue["hasAudio"] = True
        cue["size"] = dest.stat().st_size
        cue["updatedAt"] = time.time()
        self.save()
        return self.snapshot()

    def import_archive(self, filename: str, raw_bytes: bytes, persist_archive: bool = True) -> dict[str, Any]:
        safe = Path(filename).name
        archive_path = self.voices_dir / safe
        if persist_archive:
            archive_path.write_bytes(raw_bytes)

        extracted: list[tuple[str, bytes]] = []
        fmt = "tar.gz"
        if zipfile.is_zipfile(io.BytesIO(raw_bytes)):
            fmt = "zip"
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                for info in zf.infolist():
                    if not info.is_dir() and Path(info.filename).suffix.lower() in AUDIO_EXTS:
                        extracted.append((info.filename, zf.read(info.filename)))
        else:
            try:
                with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:*") as tf:
                    fmt = "tar.gz" if safe.endswith((".gz", ".tgz")) else "tar"
                    for member in tf.getmembers():
                        if member.isfile() and Path(member.name).suffix.lower() in AUDIO_EXTS:
                            f = tf.extractfile(member)
                            if f:
                                extracted.append((member.name, f.read()))
            except tarfile.TarError:
                pass

        if extracted:
            new_cues = []
            seen_ids: set[str] = set()
            now = time.time()
            for idx, (arc_name, data) in enumerate(extracted):
                base = Path(arc_name).name
                stem = Path(arc_name).stem
                dest = self.cues_dir / base
                dest.write_bytes(data)
                (self.stock_dir / base).write_bytes(data)
                backup = self.cues_dir / f".unmuted_{base}"
                if backup.exists():
                    backup.unlink()

                mapped = SENCOR_CUE_MAP.get(base)
                if mapped:
                    label, group, trigger = mapped
                    cue_id = stem if stem not in seen_ids else f"{stem}_{idx}"
                else:
                    label = stem.replace("_", " ").replace("-", " ").title()
                    group = "pack"
                    trigger = None
                    cue_id = f"cue_{idx}_{stem}"
                seen_ids.add(cue_id)

                new_cues.append(
                    {
                        "id": cue_id,
                        "label": label,
                        "group": group,
                        "filename": base,
                        "archivePath": arc_name,
                        "robotTrigger": trigger,
                        "source": "stock",
                        "hasAudio": True,
                        "muted": False,
                        "size": len(data),
                        "updatedAt": now,
                    }
                )

            new_cues.sort(
                key=lambda c: (
                    GROUP_ORDER.get(c["group"], 99),
                    SENCOR_CUE_ORDER.get(c["filename"], 9999),
                    c["filename"],
                )
            )
            self.state["cues"] = new_cues
            self.state["sourceArchive"] = safe
            self.state["archiveFormat"] = fmt
            self.save()

        return {
            "file": safe,
            "size": len(raw_bytes),
            "md5": hashlib.md5(raw_bytes).hexdigest(),
            "extractedCount": len(extracted),
            "studio": self.snapshot(),
        }

    def next_voice_id(self) -> int:
        vid = int(self.state.get("voiceId", 99)) + 1
        self.state["voiceId"] = vid
        self.save()
        return vid

    def silence_mp3_bytes(self) -> bytes:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=16000:cl=mono",
                "-t",
                "0.12",
                "-b:a",
                "64k",
                "-f",
                "mp3",
                "pipe:1",
            ],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            raise RuntimeError(proc.stderr.decode("utf-8", errors="ignore").strip() or "ffmpeg silence failed")
        return proc.stdout

    def build_overlay_pack(self, entries: dict[str, bytes]) -> dict[str, Any]:
        ts = int(time.time())
        out_name = "_play_now.tar.gz"
        out_path = self.voices_dir / out_name
        with tarfile.open(out_path, "w:gz", compresslevel=1) as tf:
            root_info = tarfile.TarInfo("./")
            root_info.type = tarfile.DIRTYPE
            root_info.mode = 0o755
            root_info.mtime = ts
            tf.addfile(root_info)
            for arc_name, data in sorted(entries.items()):
                info = tarfile.TarInfo(arc_name)
                info.size = len(data)
                info.mode = 0o644
                info.mtime = ts
                tf.addfile(info, io.BytesIO(data))
        raw = out_path.read_bytes()
        vid = self.next_voice_id()
        primary = entries.get("./Q045.mp3", b"")
        return {
            "file": out_name,
            "size": len(raw),
            "md5": hashlib.md5(raw).hexdigest(),
            "voiceId": vid,
            "durationSec": max(0.5, len(primary) / 8000.0),
        }

    def build_single_cue_pack(self, mp3_bytes: bytes, arc_name: str = "./Q045.mp3") -> dict[str, Any]:
        return self.build_overlay_pack({arc_name: mp3_bytes})

    def ensure_full_pack(self) -> dict[str, Any]:
        last_file = self.state.get("lastBuiltFile")
        last_at = self.state.get("lastBuiltAt") or 0
        latest_cue_at = max((c.get("updatedAt") or 0 for c in self.state["cues"]), default=0)
        if last_file and last_at >= latest_cue_at:
            p = self.voices_dir / last_file
            if p.exists() and p.stat().st_size > 0:
                raw = p.read_bytes()
                return {
                    "file": last_file,
                    "size": len(raw),
                    "md5": hashlib.md5(raw).hexdigest(),
                    "voiceId": self.next_voice_id(),
                }
        return self.build_pack()

    def _prune_old_packs(self, keep: int = 2) -> None:
        built = sorted(self.voices_dir.glob("silly_voice_*"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in built[keep:]:
            try:
                old.unlink()
            except OSError:
                pass

    def build_pack(self) -> dict[str, Any]:
        fmt = self.state.get("archiveFormat", "tar.gz")
        ts = int(time.time())
        files_to_pack: list[tuple[str, Path]] = []
        for c in self.state["cues"]:
            p = self.cues_dir / Path(c["filename"]).name
            if p.exists() and p.stat().st_size > 0:
                arc_name = c.get("archivePath") or f"./{p.name}"
                files_to_pack.append((arc_name, p))
        if not files_to_pack:
            raise ValueError("No audio cues ready to pack yet. Upload at least one cue or import a stock voice pack.")

        if fmt == "zip":
            out_name = f"silly_voice_{ts}.zip"
            out_path = self.voices_dir / out_name
            with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for arc_name, src in files_to_pack:
                    zf.write(src, arcname=arc_name)
        else:
            mode = "w:gz" if fmt == "tar.gz" else "w"
            ext = "tar.gz" if fmt == "tar.gz" else "tar"
            out_name = f"silly_voice_{ts}.{ext}"
            out_path = self.voices_dir / out_name
            open_kwargs: dict[str, Any] = {"compresslevel": 1} if fmt == "tar.gz" else {}
            with tarfile.open(out_path, mode, **open_kwargs) as tf:
                if any(arc.startswith("./") for arc, _ in files_to_pack):
                    root_info = tarfile.TarInfo("./")
                    root_info.type = tarfile.DIRTYPE
                    root_info.mode = 0o755
                    root_info.mtime = ts
                    tf.addfile(root_info)
                for arc_name, src in sorted(files_to_pack, key=lambda x: x[0]):
                    tf.add(src, arcname=arc_name)

        raw = out_path.read_bytes()
        md5_hex = hashlib.md5(raw).hexdigest()
        self.state["voiceId"] = int(self.state.get("voiceId", 99)) + 1
        self.state["lastBuiltFile"] = out_name
        self.state["lastBuiltMd5"] = md5_hex
        self.state["lastBuiltAt"] = time.time()
        self.save()
        self._prune_old_packs()
        return {
            "file": out_name,
            "size": len(raw),
            "md5": md5_hex,
            "voiceId": self.state["voiceId"],
            "cueCount": len(files_to_pack),
        }
