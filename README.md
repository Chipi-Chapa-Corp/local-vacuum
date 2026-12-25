# local-vacuum

Local-only control server, 2D/3D LiDAR map UI, voice studio, MCP server, and
single-device network tap for Tuya-based robot vacuums (tested on Sencor SRV
9185BK). No Tuya Cloud API credentials required at runtime.

## Features

- **Direct LAN control** (`tinytuya` v3.3): room/zone/spot cleaning, silent
  go-to-point with auto-restore of suction/water/carpet boost, manual steering,
  virtual walls, consumables, and fault decoding.
- **2D & 3D LiDAR map editor**: interactive room selection, inline room
  renaming, room split (`0x1C`/`0x1D`), room merge (`0x1E`/`0x1F`), draggable
  room seams, virtual walls, landmarks, cleaning heatmaps, and diff layers.
- **Realtime map & live robot position** (`app/tuya_cloud.py`): optional Tuya
  OpenAPI (`Sweeping Robot Open Service`) poller that fetches `lay.bin` and
  `rou.bin` only while the robot is moving (and on manual sync / room edits),
  keeping all robot control 100% direct LAN.
- **Local map/path tap** (`app/vacuum_tap.py`): experimental single-device ARP +
  `nftables` redirect for traffic inspection.
- **Voice studio**: build and push custom voice packs (`0x34`/`0x35`), edit
  individual cues, or play ad-hoc TTS clips on the robot speaker.
- **MCP server** (`/mcp`): expose vacuum status, rooms, cleaning, go-to-point,
  room split/merge/rename, voice playback, and analytics to AI assistants.

## Setup

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.json config.json
# Edit config.json with your device_id, ip, local_key, and public_base_url
.venv/bin/python -m app.server
```

Optional single-device map/path tap (requires root, `nft`, and `ip`):

```sh
sudo .venv/bin/python -m app.vacuum_tap \
  --interface eth0 \
  --device-mac 02:00:00:00:00:03 \
  --device-ip 192.0.2.50 \
  --gateway 192.0.2.1
```

Systemd unit templates are in `host/local-vacuum.service` and
`host/local-vacuum-tap.service`.

## Tests

```sh
.venv/bin/python -m unittest discover -s tests -v
```
