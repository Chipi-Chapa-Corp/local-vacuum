import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import socket
import ssl
import struct
import threading
import time
import uuid
import zlib
from typing import Any, Callable

from app.tuya_cloud import (
    SMART_LIFE_PACKAGE,
    TuyaMobileMapClient,
    _mqtt_encode_str,
    _mqtt_packet,
    _mqtt_read_packet,
)

log = logging.getLogger("local-vacuum.p2p")

STUN_MAGIC_COOKIE = 0x2112A442
STUN_BINDING_REQUEST = 0x0001
STUN_BINDING_RESPONSE = 0x0101
STUN_XOR_COOKIE = 0x5354554E

KCP_CMD_PUSH = 81
KCP_CMD_ACK = 82
KCP_HEADER_LEN = 24
KCP_MAC_LEN = 20

IMM_MAGIC = 0x12345678
IMM_CAP_MSG = bytes.fromhex("7856341200000000000000000a0000000400000000000100")
IMM_INFO_MSG = bytes.fromhex("785634120200000000000000020000000400000000000000")

ALBUM_NAME = b"ipc_sweeper_robot"
ALBUM_STREAM_FILES = (b"map.bin.stream", b"cleanPath.bin.stream")
ALBUM_HEADER_LEN = 80
ALBUM_HIGH_CMD = 100
ALBUM_LOW_QUERY = 12
ALBUM_LOW_DOWNLOAD = 13
ALBUM_CONV_DATA = 5


def _stun_attr(attr_type: int, value: bytes) -> bytes:
    pad = (-len(value)) % 4
    return struct.pack(">HH", attr_type, len(value)) + value + (b"\x00" * pad)


def is_stun_packet(pkt: bytes) -> bool:
    return len(pkt) >= 20 and struct.unpack_from(">I", pkt, 4)[0] == STUN_MAGIC_COOKIE


def build_stun_binding_request(
    txid: bytes,
    local_ufrag: str,
    remote_ufrag: str,
    remote_pwd: str,
    tiebreaker: bytes | None = None,
) -> bytes:
    attrs = (
        _stun_attr(0x0006, f"{remote_ufrag}:{local_ufrag}".encode("utf-8"))
        + _stun_attr(0x0024, struct.pack(">I", 0x6E001EFF))
        + _stun_attr(0x8029, tiebreaker or os.urandom(8))
    )
    hdr = struct.pack(">HHI12s", STUN_BINDING_REQUEST, len(attrs) + 24, STUN_MAGIC_COOKIE, txid)
    mi = hmac.new(remote_pwd.encode("utf-8"), hdr + attrs, hashlib.sha1).digest()
    attrs_with_mi = attrs + _stun_attr(0x0008, mi)
    hdr2 = struct.pack(">HHI12s", STUN_BINDING_REQUEST, len(attrs_with_mi) + 8, STUN_MAGIC_COOKIE, txid)
    fp = (zlib.crc32(hdr2 + attrs_with_mi) & 0xFFFFFFFF) ^ STUN_XOR_COOKIE
    return hdr2 + attrs_with_mi + _stun_attr(0x8028, struct.pack(">I", fp))


def build_stun_binding_response(txid: bytes, addr: tuple[str, int], local_pwd: str) -> bytes:
    xport = addr[1] ^ 0x2112
    xip = struct.unpack(">I", socket.inet_aton(addr[0]))[0] ^ STUN_MAGIC_COOKIE
    attrs = _stun_attr(0x0020, struct.pack(">BBHI", 0, 1, xport, xip))
    hdr = struct.pack(">HHI12s", STUN_BINDING_RESPONSE, len(attrs) + 24, STUN_MAGIC_COOKIE, txid)
    mi = hmac.new(local_pwd.encode("utf-8"), hdr + attrs, hashlib.sha1).digest()
    attrs_with_mi = attrs + _stun_attr(0x0008, mi)
    hdr2 = struct.pack(">HHI12s", STUN_BINDING_RESPONSE, len(attrs_with_mi) + 8, STUN_MAGIC_COOKIE, txid)
    fp = (zlib.crc32(hdr2 + attrs_with_mi) & 0xFFFFFFFF) ^ STUN_XOR_COOKIE
    return hdr2 + attrs_with_mi + _stun_attr(0x8028, struct.pack(">I", fp))


def parse_sdp_answer(sdp: str) -> tuple[str, str, bytes]:
    ufrag_m = re.search(r"a=ice-ufrag:(\S+)", sdp)
    pwd_m = re.search(r"a=ice-pwd:(\S+)", sdp)
    key_m = re.search(r"a=aes-key:(\S+)", sdp)
    if not ufrag_m or not pwd_m or not key_m:
        raise ValueError("SDP answer missing ICE credentials or AES key")
    aes_key = bytes.fromhex(key_m.group(1))
    if len(aes_key) != 16:
        raise ValueError(f"Unexpected SDP AES key length: {len(aes_key)}")
    return ufrag_m.group(1), pwd_m.group(1), aes_key


def parse_host_candidate(candidate: str) -> tuple[str, int] | None:
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)\s+(\d+)\s+typ\s+host", candidate)
    if not m:
        return None
    return m.group(1), int(m.group(2))


def seal_imm(key: bytes, plain: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    iv = os.urandom(16)
    pad = 16 - (len(plain) % 16)
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return iv + enc.update(plain + bytes([pad]) * pad) + enc.finalize()


def unseal_imm(key: bytes, data: bytes) -> bytes:
    if len(data) < 32 or len(data) % 16 != 0:
        raise ValueError("Invalid IMM ciphertext length")
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    dec = Cipher(algorithms.AES(key), modes.CBC(data[:16])).decryptor()
    out = dec.update(data[16:]) + dec.finalize()
    pad = out[-1]
    if 1 <= pad <= 16 and out.endswith(bytes([pad]) * pad):
        return out[:-pad]
    return out


def encode_kcp_segment(
    aes_key: bytes,
    conv: int,
    cmd: int,
    sn: int,
    una: int,
    ts: int,
    payload: bytes = b"",
    *,
    frg: int = 0,
    wnd: int = 512,
) -> bytes:
    seg = struct.pack("<IBBHIIII", conv, cmd, frg, wnd, ts & 0xFFFFFFFF, sn, una, len(payload)) + payload
    return seg + hmac.new(aes_key, seg, hashlib.sha1).digest()


def parse_kcp_datagram(aes_key: bytes, pkt: bytes) -> list[tuple[int, int, int, int, int, int, int, bytes]]:
    if len(pkt) < KCP_HEADER_LEN + KCP_MAC_LEN:
        return []
    body = pkt[:-KCP_MAC_LEN]
    sig = pkt[-KCP_MAC_LEN:]
    expected = hmac.new(aes_key, body, hashlib.sha1).digest()
    if not hmac.compare_digest(sig, expected):
        return []
    segments: list[tuple[int, int, int, int, int, int, int, bytes]] = []
    off = 0
    while off + KCP_HEADER_LEN <= len(body):
        conv, cmd, frg, wnd, ts, sn, una, dlen = struct.unpack_from("<IBBHIIII", body, off)
        end = off + KCP_HEADER_LEN + dlen
        if end > len(body):
            break
        segments.append((conv, cmd, frg, wnd, ts, sn, una, body[off + KCP_HEADER_LEN : end]))
        off = end
    return segments


def build_imm_login(device_password: str, local_key: str) -> bytes:
    token = hashlib.md5(f"{device_password}||{local_key}".encode("utf-8")).hexdigest().encode("ascii")
    return struct.pack("<II", IMM_MAGIC, 1) + b"admin".ljust(32, b"\x00") + token.ljust(32, b"\x00") + (b"\x00" * 32)


def build_imm_command(req_id: int, high_cmd: int, low_cmd: int, payload: bytes) -> bytes:
    return struct.pack("<IIIHHI", IMM_MAGIC, req_id, 0, high_cmd, low_cmd, len(payload)) + payload


def build_query_album_command(req_id: int, album_name: bytes = ALBUM_NAME) -> bytes:
    payload = struct.pack("<I", 0) + album_name[:47].ljust(48, b"\x00") + (b"\x00" * 64)
    return build_imm_command(req_id, ALBUM_HIGH_CMD, ALBUM_LOW_QUERY, payload)


def build_start_download_command(
    req_id: int,
    files: tuple[bytes, ...] = ALBUM_STREAM_FILES,
    album_name: bytes = ALBUM_NAME,
) -> bytes:
    payload = (
        struct.pack("<II", 0, 0)
        + album_name[:47].ljust(48, b"\x00")
        + struct.pack("<II", 0, len(files))
        + b"".join(f[:47].ljust(48, b"\x00") for f in files)
    )
    return build_imm_command(req_id, ALBUM_HIGH_CMD, ALBUM_LOW_DOWNLOAD, payload)


def build_cancel_download_command(req_id: int) -> bytes:
    payload = struct.pack("<II", 0, 4) + (b"\x00" * 64)
    return build_imm_command(req_id, ALBUM_HIGH_CMD, ALBUM_LOW_DOWNLOAD, payload)


class AlbumStreamParser:
    def __init__(self) -> None:
        self._buf = bytearray()
        self._files: dict[str, bytearray] = {}

    def feed(self, data: bytes) -> list[tuple[str, bytes]]:
        self._buf.extend(data)
        completed: list[tuple[str, bytes]] = []
        while len(self._buf) >= ALBUM_HEADER_LEN:
            ver, stype, _task_id, pkt_idx, _status = struct.unpack_from("<IIIII", self._buf, 0)
            if ver != 1 or stype != 1000:
                sync_idx = self._buf.find(struct.pack("<II", 1, 1000), 1)
                if sync_idx == -1:
                    self._buf.clear()
                    break
                del self._buf[:sync_idx]
                continue
            chunk_len, total_size, _extra = struct.unpack_from("<III", self._buf, 68)
            if chunk_len > 256 * 1024 or total_size > 16 * 1024 * 1024:
                del self._buf[:8]
                continue
            frame_len = ALBUM_HEADER_LEN + chunk_len
            if len(self._buf) < frame_len:
                break
            raw_name = bytes(self._buf[20:68]).split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
            chunk = bytes(self._buf[ALBUM_HEADER_LEN:frame_len])
            del self._buf[:frame_len]
            if not raw_name or total_size == 0:
                continue
            cur = self._files.get(raw_name)
            if cur is None or (pkt_idx == 0 and len(cur) > 0):
                cur = bytearray()
                self._files[raw_name] = cur
            cur.extend(chunk)
            if len(cur) >= total_size:
                completed.append((raw_name, bytes(cur[:total_size])))
                del self._files[raw_name]
        return completed


class KcpConvState:
    def __init__(self) -> None:
        self.recv_una: int = 0
        self.segs: dict[int, tuple[int, bytes]] = {}
        self.cur_msg = bytearray()

    def push(self, sn: int, frg: int, data: bytes) -> list[bytes]:
        if sn >= self.recv_una and sn not in self.segs:
            self.segs[sn] = (frg, data)
        messages: list[bytes] = []
        while self.recv_una in self.segs:
            s_frg, s_data = self.segs.pop(self.recv_una)
            self.recv_una += 1
            self.cur_msg.extend(s_data)
            if s_frg == 0:
                messages.append(bytes(self.cur_msg))
                self.cur_msg.clear()
        return messages


def _detect_lan_ip(target_ip: str) -> str:
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((target_ip, 6668))
        return str(probe.getsockname()[0])
    finally:
        probe.close()


class TuyaP2pMapStreamer:
    def __init__(
        self,
        mobile_client: TuyaMobileMapClient,
        robot_ip: str,
        on_binary: Callable[[str, bytes, str], None],
        is_active: Callable[[], bool],
        *,
        refresh_interval_sec: float = 2.5,
    ) -> None:
        self._mobile = mobile_client
        self._robot_ip = robot_ip
        self._on_binary = on_binary
        self._is_active = is_active
        self._refresh_interval_sec = max(1.0, float(refresh_interval_sec))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._tail_until: float = 0.0
        self._last_hashes: dict[str, str] = {}
        self._thread = threading.Thread(target=self._run, name="tuya-p2p-map", daemon=True)
        self.connected: bool = False
        self.peer: str | None = None
        self.last_error: str | None = None
        self.last_frame_ts: float | None = None
        self.last_frame_name: str | None = None

    @property
    def configured(self) -> bool:
        return self._mobile.mqtt_configured and bool(self._robot_ip)

    def start(self) -> None:
        if not self.configured:
            return
        self.trigger(tail_sec=4.0)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def trigger(self, tail_sec: float = 8.0) -> None:
        with self._lock:
            self._tail_until = max(self._tail_until, time.monotonic() + tail_sec)
        self._wake.set()

    def _should_stay_connected(self) -> bool:
        if self._stop.is_set():
            return False
        if self._is_active():
            return True
        with self._lock:
            return time.monotonic() < self._tail_until

    def _emit_file(self, raw_name: str, blob: bytes) -> None:
        lower = raw_name.lower()
        if "map" in lower:
            kind, target = "lay", "live_lay.bin"
        elif "cleanpath" in lower:
            kind, target = "rou", "live_rou.bin"
        else:
            return
        if len(blob) < 13:
            return
        digest = hashlib.sha256(blob).hexdigest()
        with self._lock:
            if self._last_hashes.get(kind) == digest:
                return
            self._last_hashes[kind] = digest
        self.last_frame_ts = time.time()
        self.last_frame_name = raw_name
        self._on_binary(target, blob, raw_name)

    def _open_signaling_mqtt(self) -> socket.socket:
        uid_hash = hashlib.md5((self._mobile.uid + "sdkfasodifca").encode("utf-8")).hexdigest()
        cid = f"{SMART_LIFE_PACKAGE}_mb_{self._mobile.device_id_fp}_{uid_hash}_P2P"
        pwd = hashlib.md5(self._mobile.ecode.encode("utf-8")).hexdigest()[8:24]
        raw = socket.create_connection((self._mobile.mqtt_host, self._mobile.mqtt_port), timeout=10.0)
        tls_sock = ssl.create_default_context().wrap_socket(raw, server_hostname=self._mobile.mqtt_host)
        tls_sock.settimeout(6.0)
        connect_body = (
            _mqtt_encode_str("MQTT")
            + bytes([4, 0xC2])
            + struct.pack(">H", 60)
            + _mqtt_encode_str(cid)
            + _mqtt_encode_str(self._mobile.sid)
            + _mqtt_encode_str(pwd)
        )
        tls_sock.sendall(_mqtt_packet(0x10, connect_body))
        ptype, body = _mqtt_read_packet(tls_sock)
        if ptype != 0x20 or len(body) < 2 or body[1] != 0:
            tls_sock.close()
            raise ConnectionError(f"P2P MQTT CONNACK rejected: {body.hex()}")
        sub_body = struct.pack(">H", 1) + _mqtt_encode_str(f"/av/u/{self._mobile.uid}") + bytes([0])
        tls_sock.sendall(_mqtt_packet(0x82, sub_body))
        _mqtt_read_packet(tls_sock)
        return tls_sock

    def _run_session(self) -> None:
        ipc = self._mobile.mobile_call("thing.m.ipc.config.get", "2.0", {"devId": self._mobile.device_id})["result"]
        moto_id = str(ipc["motoId"])
        dev_pwd = str(ipc["password"])
        p2p_cfg = ipc["p2pConfig"]
        ices = p2p_cfg["ices"]
        sess = p2p_cfg["session"]
        local_ufrag = str(sess["iceUfrag"])
        local_pwd = str(sess["icePassword"])
        session_id = str(sess["sessionId"])
        now = int(time.time())
        trace_id = f"{str(uuid.uuid4()).upper()}_{self._mobile.device_id}_{now * 1000}"
        pub_topic = f"/av/moto/{moto_id}/u/{self._mobile.device_id}"

        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind(("0.0.0.0", 0))
        udp_port = udp.getsockname()[1]
        lan_ip = _detect_lan_ip(self._robot_ip)
        mqtt_sock: socket.socket | None = None
        pkt_id = 2

        def pub_302(sock: socket.socket, msg_type: str, msg_obj: dict[str, Any]) -> None:
            nonlocal pkt_id
            pkt_id += 1
            env = {
                "protocol": 302,
                "pv": "2.2",
                "t": int(time.time() * 1000),
                "data": {
                    "header": {
                        "from": self._mobile.uid,
                        "to": self._mobile.device_id,
                        "sub_dev_id": "",
                        "moto_id": moto_id,
                        "path": "mqtt",
                        "type": msg_type,
                        "is_pre": 0,
                        "p2p_skill": 1635,
                        "security_level": 3,
                        "sessionid": session_id,
                        "trace_id": trace_id,
                        "tid": "",
                        "seq": 0,
                        "rtx": 0,
                    },
                    "msg": msg_obj,
                },
            }
            pl = json.dumps(env, separators=(",", ":")).encode("utf-8")
            sock.sendall(_mqtt_packet(0x32, _mqtt_encode_str(pub_topic) + struct.pack(">H", pkt_id) + pl))

        try:
            mqtt_sock = self._open_signaling_mqtt()
            offer_aes_key = secrets.token_hex(8)
            sdp = "\r\n".join(
                [
                    "v=0",
                    f"o=- {now} 1 IN IP4 127.0.0.1",
                    "s=-",
                    "t=0 0",
                    "a=group:BUNDLE imm0",
                    f"a=msid-semantic: WMS {session_id}",
                    "m=application 9 imm 6001",
                    "c=IN IP4 0.0.0.0",
                    "a=rtcp:9 IN IP4 0.0.0.0",
                    f"a=ice-ufrag:{local_ufrag}",
                    f"a=ice-pwd:{local_pwd}",
                    "a=ice-options:trickle",
                    f"a=aes-key:{offer_aes_key.encode('ascii').hex()}",
                    "a=mid:imm0",
                    "a=rtpmap:6001 AES/KCP 330",
                    f"a=ssrc:0 cname:{self._mobile.uid}",
                    "",
                ]
            )
            pub_302(
                mqtt_sock,
                "offer",
                {
                    "sdp": sdp,
                    "preconnect": True,
                    "token": ices,
                    "log": p2p_cfg.get("log"),
                    "tcp_token": p2p_cfg.get("tcpRelay"),
                },
            )
            pub_302(
                mqtt_sock,
                "candidate",
                {"candidate": f"a=candidate:1 1 udp 2130706431 {lan_ip} {udp_port} typ host\r\n", "token": []},
            )

            remote_ufrag = ""
            remote_pwd = ""
            aes_key = b""
            peer: tuple[str, int] | None = None
            deadline = time.monotonic() + 7.0
            while time.monotonic() < deadline and not (remote_ufrag and peer):
                mqtt_sock.settimeout(max(0.2, deadline - time.monotonic()))
                pt, body = _mqtt_read_packet(mqtt_sock)
                if (pt & 0xF0) != 0x30 or len(body) < 2:
                    continue
                tlen = struct.unpack_from(">H", body, 0)[0]
                qos = (pt >> 1) & 3
                pos = 2 + tlen + (2 if qos else 0)
                if qos == 1 and len(body) >= 2 + tlen + 2:
                    ack_id = struct.unpack_from(">H", body, 2 + tlen)[0]
                    mqtt_sock.sendall(_mqtt_packet(0x40, struct.pack(">H", ack_id)))
                msg_raw = json.loads(body[pos:].decode("utf-8"))
                data_obj = msg_raw.get("data") or {}
                hdr = data_obj.get("header") or {}
                msg = data_obj.get("msg") or {}
                if hdr.get("sessionid") != session_id:
                    continue
                if hdr.get("type") == "answer":
                    remote_ufrag, remote_pwd, aes_key = parse_sdp_answer(str(msg.get("sdp") or ""))
                elif hdr.get("type") == "candidate":
                    cand = parse_host_candidate(str(msg.get("candidate") or ""))
                    if cand is not None:
                        peer = cand
                elif hdr.get("type") == "disconnect":
                    raise ConnectionError(f"Robot refused P2P offer: {msg}")

            if not remote_ufrag or not aes_key or peer is None:
                raise TimeoutError("Timed out waiting for robot P2P answer/candidate")

            txid = os.urandom(12)
            got_resp = False
            got_req = False
            ice_deadline = time.monotonic() + 4.0
            while time.monotonic() < ice_deadline and not (got_resp and got_req):
                if not got_resp:
                    udp.sendto(build_stun_binding_request(txid, local_ufrag, remote_ufrag, remote_pwd), peer)
                udp.settimeout(0.2)
                try:
                    pkt, src = udp.recvfrom(2048)
                except socket.timeout:
                    continue
                if not is_stun_packet(pkt):
                    continue
                mtype = struct.unpack_from(">H", pkt, 0)[0]
                if mtype == STUN_BINDING_REQUEST:
                    udp.sendto(build_stun_binding_response(pkt[8:20], src, local_pwd), src)
                    got_req = True
                elif mtype == STUN_BINDING_RESPONSE:
                    got_resp = True

            if not got_resp:
                raise TimeoutError(f"ICE STUN check to {peer} timed out")

            self.connected = True
            self.peer = f"{peer[0]}:{peer[1]}"
            self.last_error = None
            log.info("Tuya P2P connected directly to %s", self.peer)

            sn0 = 0
            req_id = 3
            unacked0: dict[int, bytes] = {}
            convs: dict[int, KcpConvState] = {0: KcpConvState(), ALBUM_CONV_DATA: KcpConvState()}
            album_parser = AlbumStreamParser()
            last_data_rx = time.monotonic()
            last_download_req = 0.0
            last_stun_ka = time.monotonic()
            last_mqtt_ping = time.monotonic()
            got_initial_files = False

            def send_kcp_push0(sn: int, sealed: bytes) -> None:
                ts = int(time.monotonic() * 1000) & 0xFFFFFFFF
                pkt_bytes = encode_kcp_segment(aes_key, 0, KCP_CMD_PUSH, sn, convs[0].recv_una, ts, sealed)
                udp.sendto(pkt_bytes, peer)

            def pump_udp(duration: float, *, wait_ack_sn: int | None = None) -> bool:
                nonlocal last_data_rx, got_initial_files
                end = time.monotonic() + duration
                last_rtx = time.monotonic()
                while time.monotonic() < end and not self._stop.is_set():
                    if wait_ack_sn is not None and wait_ack_sn not in unacked0:
                        return True
                    now_m = time.monotonic()
                    if unacked0 and now_m - last_rtx >= 0.15:
                        for s_sn, s_pl in list(unacked0.items()):
                            send_kcp_push0(s_sn, s_pl)
                        last_rtx = now_m
                    udp.settimeout(min(0.1, max(0.02, end - now_m)))
                    try:
                        pkt, src = udp.recvfrom(4096)
                    except socket.timeout:
                        continue
                    if is_stun_packet(pkt):
                        if struct.unpack_from(">H", pkt, 0)[0] == STUN_BINDING_REQUEST:
                            udp.sendto(build_stun_binding_response(pkt[8:20], src, local_pwd), src)
                        continue
                    for conv, cmd, frg, _wnd, ts, sn, una, seg in parse_kcp_datagram(aes_key, pkt):
                        if conv == 0:
                            for k in [k for k in unacked0 if k < una]:
                                del unacked0[k]
                            if cmd == KCP_CMD_ACK:
                                unacked0.pop(sn, None)
                        st = convs.setdefault(conv, KcpConvState())
                        if cmd == KCP_CMD_PUSH:
                            msgs = st.push(sn, frg, seg)
                            ack_pkt = encode_kcp_segment(aes_key, conv, KCP_CMD_ACK, sn, st.recv_una, ts)
                            udp.sendto(ack_pkt, peer)
                            for raw_msg in msgs:
                                try:
                                    dec = unseal_imm(aes_key, raw_msg)
                                except Exception:
                                    continue
                                if conv == ALBUM_CONV_DATA:
                                    last_data_rx = time.monotonic()
                                    for fname, blob in album_parser.feed(dec):
                                        got_initial_files = True
                                        self._emit_file(fname, blob)
                return wait_ack_sn is None or wait_ack_sn not in unacked0

            def send0_reliable(plain: bytes) -> None:
                nonlocal sn0
                sealed = seal_imm(aes_key, plain)
                cur = sn0
                sn0 += 1
                unacked0[cur] = sealed
                send_kcp_push0(cur, sealed)
                if not pump_udp(2.5, wait_ack_sn=cur):
                    raise TimeoutError(f"KCP control segment sn={cur} not acknowledged")

            send0_reliable(build_imm_login(dev_pwd, self._mobile.local_key))
            send0_reliable(IMM_CAP_MSG)
            send0_reliable(IMM_INFO_MSG)
            send0_reliable(build_query_album_command(req_id))
            req_id += 1
            pump_udp(0.25)

            send0_reliable(build_start_download_command(req_id))
            req_id += 1
            last_download_req = time.monotonic()

            while self._should_stay_connected():
                pump_udp(0.25)
                now_m = time.monotonic()
                if now_m - last_stun_ka >= 10.0:
                    udp.sendto(build_stun_binding_request(os.urandom(12), local_ufrag, remote_ufrag, remote_pwd), peer)
                    last_stun_ka = now_m
                if now_m - last_mqtt_ping >= 25.0 and mqtt_sock is not None:
                    try:
                        mqtt_sock.sendall(b"\xc0\x00")
                    except Exception:
                        pass
                    last_mqtt_ping = now_m
                active = self._is_active()
                if not active and got_initial_files and (now_m - last_data_rx) >= 0.8:
                    with self._lock:
                        if now_m >= self._tail_until:
                            break
                if active and (now_m - last_data_rx) >= self._refresh_interval_sec and (now_m - last_download_req) >= self._refresh_interval_sec:
                    send0_reliable(build_cancel_download_command(req_id))
                    req_id += 1
                    pump_udp(0.1)
                    send0_reliable(build_start_download_command(req_id))
                    req_id += 1
                    last_download_req = time.monotonic()

            try:
                send0_reliable(build_cancel_download_command(req_id))
            except Exception:
                pass
        finally:
            self.connected = False
            self.peer = None
            if mqtt_sock is not None:
                try:
                    pub_302(mqtt_sock, "disconnect", {"close_reason_local": 0, "close_reason": 4})
                except Exception:
                    pass
                try:
                    mqtt_sock.close()
                except Exception:
                    pass
            try:
                udp.close()
            except Exception:
                pass

    def _run(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            if not self._should_stay_connected():
                self._wake.clear()
                self._wake.wait(timeout=30.0)
                continue
            try:
                self._run_session()
                backoff = 2.0
            except Exception as exc:
                self.connected = False
                self.peer = None
                if not self._stop.is_set():
                    self.last_error = str(exc)
                    log.warning("Tuya P2P session ended: %s", exc)
                    self._stop.wait(backoff)
                    backoff = min(30.0, backoff * 2.0)
