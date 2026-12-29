import datetime
import hashlib
import hmac
import json
import logging
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable

EMPTY_BODY_HASH = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
TOKEN_ENDPOINT = "/v1.0/token?grant_type=1"
DEFAULT_CLOUD_ORIGIN = "https://openapi.tuyaeu.com"
TOKEN_EXPIRED_CODES = frozenset({1010, 1011})

DEFAULT_MOBILE_ENDPOINT = "https://a1-eu.lifeaiot.com/api.json"
DEFAULT_MOBILE_MQTT_HOST = "m1-eu.lifeaiot.com"
DEFAULT_MOBILE_MQTT_PORT = 8883
SMART_LIFE_APP_ID = "ekmnwp9f5pnh3trdtpgy"
SMART_LIFE_APP_VERSION = "7.9.0"
SMART_LIFE_CH_KEY = "ec9709a4"
SMART_LIFE_TTID = f"sdk_international@{SMART_LIFE_APP_ID}"
SMART_LIFE_PACKAGE = "com.tuya.smartlife"
SMART_LIFE_NATIVE_KEY = (
    "com.tuya.smartlife_"
    "0F:C3:61:99:9C:C0:C3:5B:A8:AC:A5:7D:AA:55:93:A2:"
    "0C:F5:57:27:70:2E:A8:5A:D7:B3:22:89:49:F8:88:FE_"
    "jfg5rs5kkmrj5mxahugvucrsvw43t48x_"
    "r3me7ghmxjevrvnpemwmhw3fxtacphyg"
).encode("utf-8")
MOBILE_SIGN_KEYS = frozenset(
    {
        "a",
        "v",
        "lat",
        "lon",
        "lang",
        "deviceId",
        "appVersion",
        "ttid",
        "isH5",
        "h5Token",
        "os",
        "clientId",
        "postData",
        "time",
        "requestId",
        "et",
        "n4h5",
        "sid",
        "chKey",
        "sp",
    }
)

log = logging.getLogger("local-vacuum.cloud")


def sign_tuya_request(
    *,
    client_id: str,
    client_secret: str,
    method: str,
    endpoint: str,
    timestamp_ms: str,
    nonce: str,
    access_token: str = "",
) -> str:
    payload = (
        f"{client_id}{access_token}{timestamp_ms}{nonce}"
        f"{method.upper()}\n{EMPTY_BODY_HASH}\n\n{endpoint}"
    )
    return hmac.new(client_secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest().upper()


class TuyaCloudMapClient:
    def __init__(
        self,
        *,
        origin: str,
        client_id: str,
        client_secret: str,
        device_id: str,
        timeout: float = 6.0,
        http_get: Callable[[str, dict[str, str], float], bytes] | None = None,
    ) -> None:
        self.origin = (origin or DEFAULT_CLOUD_ORIGIN).rstrip("/")
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.device_id = device_id.strip()
        self.timeout = timeout
        self._http_get = http_get or self._default_http_get
        self._lock = threading.Lock()
        self._access_token: str = ""
        self._token_expires_at: float = 0.0
        self._last_hashes: dict[str, str] = {}

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.device_id)

    @staticmethod
    def _default_http_get(url: str, headers: dict[str, str], timeout: float) -> bytes:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    def _api_get(self, endpoint: str, *, access_token: str = "") -> dict[str, Any]:
        ts = str(int(time.time() * 1000))
        nonce = uuid.uuid4().hex
        sig = sign_tuya_request(
            client_id=self.client_id,
            client_secret=self.client_secret,
            method="GET",
            endpoint=endpoint,
            timestamp_ms=ts,
            nonce=nonce,
            access_token=access_token,
        )
        headers = {
            "client_id": self.client_id,
            "sign": sig,
            "t": ts,
            "nonce": nonce,
            "sign_method": "HMAC-SHA256",
        }
        if access_token:
            headers["access_token"] = access_token
        raw = self._http_get(self.origin + endpoint, headers, self.timeout)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError(f"Unexpected Tuya API response for {endpoint}")
        return data

    def _ensure_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            now = time.monotonic()
            if not force_refresh and self._access_token and now < self._token_expires_at - 120.0:
                return self._access_token
        resp = self._api_get(TOKEN_ENDPOINT)
        if not resp.get("success"):
            raise RuntimeError(f"Tuya token error ({resp.get('code')}): {resp.get('msg')}")
        result = resp.get("result") or {}
        token = str(result.get("access_token") or "")
        if not token:
            raise RuntimeError("Tuya token response missing access_token")
        ttl = max(300.0, float(result.get("expire_time") or 7200))
        with self._lock:
            self._access_token = token
            self._token_expires_at = time.monotonic() + ttl
        return token

    def fetch_realtime_map_urls(self) -> dict[str, str]:
        if not self.configured:
            raise RuntimeError("Tuya Cloud credentials are not configured")
        endpoint = f"/v1.0/users/sweepers/file/{self.device_id}/realtime-map"
        token = self._ensure_token()
        resp = self._api_get(endpoint, access_token=token)
        if not resp.get("success") and resp.get("code") in TOKEN_EXPIRED_CODES:
            token = self._ensure_token(force_refresh=True)
            resp = self._api_get(endpoint, access_token=token)
        if not resp.get("success"):
            raise RuntimeError(f"Tuya realtime-map error ({resp.get('code')}): {resp.get('msg')}")
        urls: dict[str, str] = {}
        for part in resp.get("result") or []:
            if not isinstance(part, dict):
                continue
            url = part.get("map_url")
            mtype = part.get("map_type")
            if not isinstance(url, str) or not url:
                continue
            if mtype == 0:
                urls["lay"] = url
            elif mtype == 1:
                urls["rou"] = url
        return urls

    def fetch_changed_binaries(self) -> list[tuple[str, bytes]]:
        urls = self.fetch_realtime_map_urls()
        changed: list[tuple[str, bytes]] = []
        for kind, fname in (("lay", "live_lay.bin"), ("rou", "live_rou.bin")):
            url = urls.get(kind)
            if not url:
                continue
            blob = self._http_get(url, {}, self.timeout)
            if len(blob) < 13:
                continue
            digest = hashlib.sha256(blob).hexdigest()
            with self._lock:
                if self._last_hashes.get(kind) == digest:
                    continue
                self._last_hashes[kind] = digest
            changed.append((fname, blob))
        return changed


def sign_tuya_mobile_request(params: dict[str, str], native_key: bytes = SMART_LIFE_NATIVE_KEY) -> str:
    norm = dict(params)
    if norm.get("postData"):
        md = hashlib.md5(norm["postData"].encode("utf-8")).hexdigest()
        norm["postData"] = md[8:16] + md[:8] + md[24:32] + md[16:24]
    sign_in = "||".join(f"{k}={norm[k]}" for k in sorted(norm) if k in MOBILE_SIGN_KEYS and norm[k])
    return hmac.new(native_key, sign_in.encode("utf-8"), hashlib.sha256).hexdigest()


def _aws_quote(value: str, safe: str = "-_.~") -> str:
    return urllib.parse.quote(value, safe=safe)


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def presign_tuya_s3_get(
    *,
    path: str,
    ak: str,
    sk: str,
    token: str,
    bucket: str,
    region: str,
    endpoint: str | None = None,
    amz_date: str | None = None,
    expires: int = 300,
) -> str:
    if not path.startswith("/"):
        path = "/" + path
    amz_date = amz_date or datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    date_stamp = amz_date[:8]
    host = f"{bucket}.{endpoint or region}"
    scope = f"{date_stamp}/{region}/s3/aws4_request"
    query = sorted(
        {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{ak}/{scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(expires),
            "X-Amz-Security-Token": token,
            "X-Amz-SignedHeaders": "host",
        }.items()
    )
    cqs = "&".join(f"{_aws_quote(k)}={_aws_quote(v)}" for k, v in query)
    canonical_path = _aws_quote(path, safe="/-_.~")
    canonical_request = f"GET\n{canonical_path}\n{cqs}\nhost:{host}\n\nhost\nUNSIGNED-PAYLOAD"
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n"
        f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
    )
    signing_key = _hmac_sha256(f"AWS4{sk}".encode("utf-8"), date_stamp)
    for part in (region, "s3", "aws4_request"):
        signing_key = _hmac_sha256(signing_key, part)
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"https://{host}{canonical_path}?{cqs}&X-Amz-Signature={signature}"


def _unpad_pkcs7(data: bytes) -> bytes:
    if not data:
        return data
    pad = data[-1]
    if 1 <= pad <= 16 and data.endswith(bytes([pad]) * pad):
        return data[:-pad]
    return data


def decrypt_tuya_mqtt_payload(payload: bytes, local_key: str) -> dict[str, Any] | None:
    if not payload:
        return None
    if payload.startswith(b"{"):
        parsed = json.loads(payload.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    key = local_key.encode("utf-8")[:16]
    if len(key) != 16:
        return None
    if payload.startswith(b"2.2") and len(payload) > 15:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        cipher = Cipher(algorithms.AES(key), modes.ECB())
        dec = cipher.decryptor()
        raw = _unpad_pkcs7(dec.update(payload[15:]) + dec.finalize())
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    if payload.startswith(b"2.3") and len(payload) > 39:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        aesgcm = AESGCM(key)
        for hdr_len in (11, 15):
            if len(payload) <= hdr_len + 28:
                continue
            iv = payload[hdr_len : hdr_len + 12]
            ct = payload[hdr_len + 12 :]
            for aad in (payload[:hdr_len], None):
                try:
                    raw = aesgcm.decrypt(iv, ct, aad)
                    parsed = json.loads(raw.decode("utf-8"))
                    if isinstance(parsed, dict):
                        return parsed
                except Exception:
                    continue
    return None


def extract_sweeper_map_push(msg: dict[str, Any]) -> tuple[int, str] | None:
    if msg.get("protocol") != 601:
        return None
    outer = msg.get("data")
    if not isinstance(outer, dict):
        return None
    inner = outer.get("data") if isinstance(outer.get("data"), dict) and "mapPath" in outer["data"] else outer
    map_path = inner.get("mapPath")
    if not isinstance(map_path, str) or not map_path.strip():
        return None
    raw_type = inner.get("mapType")
    if raw_type is None:
        map_type = 1 if "rou" in map_path.lower() else 0
    else:
        map_type = int(raw_type)
    return map_type, map_path.strip()


def _parse_iso_expiration(raw: Any) -> float:
    if not isinstance(raw, str) or not raw:
        return time.time() + 1800.0
    try:
        dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.timestamp()
    except Exception:
        return time.time() + 1800.0


class TuyaMobileMapClient:
    def __init__(
        self,
        *,
        device_id: str,
        local_key: str,
        sid: str = "",
        ecode: str = "",
        uid: str = "",
        device_id_fp: str = "",
        endpoint: str = DEFAULT_MOBILE_ENDPOINT,
        mqtt_host: str = DEFAULT_MOBILE_MQTT_HOST,
        mqtt_port: int = DEFAULT_MOBILE_MQTT_PORT,
        timeout: float = 10.0,
        http_post: Callable[[str, bytes, dict[str, str], float], bytes] | None = None,
        http_get: Callable[[str, dict[str, str], float], bytes] | None = None,
    ) -> None:
        self.device_id = device_id.strip()
        self.local_key = local_key.strip()
        self.sid = sid.strip()
        self.ecode = ecode.strip()
        self.uid = uid.strip()
        self.device_id_fp = device_id_fp.strip()
        self.endpoint = (endpoint or DEFAULT_MOBILE_ENDPOINT).strip()
        self.mqtt_host = (mqtt_host or DEFAULT_MOBILE_MQTT_HOST).strip()
        self.mqtt_port = int(mqtt_port or DEFAULT_MOBILE_MQTT_PORT)
        self.timeout = timeout
        self._http_post = http_post or self._default_http_post
        self._http_get = http_get or self._default_http_get
        self._lock = threading.Lock()
        self._storage: dict[str, Any] | None = None
        self._storage_expires_at: float = 0.0
        self._last_hashes: dict[str, str] = {}

    @property
    def configured(self) -> bool:
        return bool(self.device_id and self.sid and self.uid and self.device_id_fp)

    @property
    def mqtt_configured(self) -> bool:
        return bool(self.configured and self.ecode and self.local_key)

    @staticmethod
    def _default_http_post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> bytes:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    @staticmethod
    def _default_http_get(url: str, headers: dict[str, str], timeout: float) -> bytes:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    def mobile_call(self, api: str, version: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.configured:
            raise RuntimeError("Tuya mobile session is not configured")
        params: dict[str, str] = {
            "a": api,
            "v": version,
            "clientId": SMART_LIFE_APP_ID,
            "deviceId": self.device_id_fp,
            "appVersion": SMART_LIFE_APP_VERSION,
            "chKey": SMART_LIFE_CH_KEY,
            "ttid": SMART_LIFE_TTID,
            "lang": "en_US",
            "os": "Android",
            "et": "0",
            "time": str(int(time.time())),
            "requestId": str(uuid.uuid4()),
            "sdkVersion": SMART_LIFE_APP_VERSION,
            "deviceCoreVersion": SMART_LIFE_APP_VERSION,
            "osSystem": "14",
            "platform": "SM-M115F",
            "channel": "oem",
            "appRnVersion": "7.8",
            "timeZoneId": "Europe/Prague",
            "sid": self.sid,
        }
        if payload is not None:
            params["postData"] = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        params["sign"] = sign_tuya_mobile_request(params)
        body = urllib.parse.urlencode(params).encode("utf-8")
        raw = self._http_post(
            self.endpoint,
            body,
            {"Content-Type": "application/x-www-form-urlencoded"},
            self.timeout,
        )
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError(f"Unexpected Tuya mobile API response for {api}")
        if not data.get("success"):
            raise RuntimeError(f"Tuya mobile API {api} error ({data.get('errorCode')}): {data.get('errorMsg')}")
        return data

    def get_storage_config(self, *, force_refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            if not force_refresh and self._storage and now < self._storage_expires_at - 600.0:
                return self._storage
        resp = self.mobile_call(
            "thing.m.dev.storage.config.get",
            "1.0",
            {"type": "Common", "devId": self.device_id},
        )
        result = resp.get("result")
        if not isinstance(result, dict) or not result.get("ak") or not result.get("sk"):
            raise RuntimeError("Tuya storage config missing STS credentials")
        exp_ts = _parse_iso_expiration(result.get("expiration"))
        with self._lock:
            self._storage = result
            self._storage_expires_at = min(time.time() + 18000.0, exp_ts)
        return result

    def _download_raw_s3(self, map_path: str) -> bytes | None:
        for attempt in range(2):
            st = self.get_storage_config(force_refresh=(attempt > 0))
            common = ((st.get("pathConfig") or {}).get("common") or "").rstrip("/")
            if map_path.startswith("/"):
                full_path = map_path
            elif common:
                full_path = f"{common}/{map_path.lstrip('/')}"
            else:
                full_path = "/" + map_path.lstrip("/")
            url = presign_tuya_s3_get(
                path=full_path,
                ak=str(st["ak"]),
                sk=str(st["sk"]),
                token=str(st.get("token") or ""),
                bucket=str(st["bucket"]),
                region=str(st.get("region") or st.get("endpoint") or "tuyaeu.com"),
                endpoint=str(st.get("endpoint") or st.get("region") or "tuyaeu.com"),
            )
            try:
                return self._http_get(url, {}, self.timeout)
            except urllib.error.HTTPError as exc:
                code = exc.code
                exc.close()
                if code == 404:
                    return None
                if code == 403 and attempt == 0:
                    continue
                raise
        return None

    def _dedup_binary(self, kind: str, fname: str, blob: bytes) -> tuple[str, bytes] | None:
        if len(blob) < 13:
            return None
        digest = hashlib.sha256(blob).hexdigest()
        with self._lock:
            if self._last_hashes.get(kind) == digest:
                return None
            self._last_hashes[kind] = digest
        return fname, blob

    def download_s3_path(self, map_path: str, *, map_type: int | None = None) -> tuple[str, bytes] | None:
        blob = self._download_raw_s3(map_path)
        if not blob:
            return None
        if map_type == 1 or (map_type is None and "rou" in map_path.lower()):
            return self._dedup_binary("rou", "live_rou.bin", blob)
        return self._dedup_binary("lay", "live_lay.bin", blob)

    def fetch_changed_binaries(self) -> list[tuple[str, bytes]]:
        st = self.get_storage_config()
        common = ((st.get("pathConfig") or {}).get("common") or "").rstrip("/")
        if not common:
            return []
        changed: list[tuple[str, bytes]] = []
        for map_type, rel_path in ((0, f"{common}/layout/lay.bin"), (1, f"{common}/route/rou.bin")):
            item = self.download_s3_path(rel_path, map_type=map_type)
            if item is not None:
                changed.append(item)
        return changed

    def publish_dps(self, dps: dict[str, Any]) -> dict[str, Any]:
        return self.mobile_call(
            "thing.m.device.dp.publish",
            "1.0",
            {
                "gwId": self.device_id,
                "devId": self.device_id,
                "dps": json.dumps(dps, ensure_ascii=False, separators=(",", ":")),
            },
        )

    def fetch_latest_history_binaries(self) -> list[tuple[str, bytes]]:
        resp = self.mobile_call(
            "thing.m.dev.common.file.list",
            "2.0",
            {"devId": self.device_id, "fileType": "pic", "limit": 1, "offset": 0},
        )
        result = resp.get("result") or {}
        items = result.get("datas") if isinstance(result, dict) else []
        if not isinstance(items, list) or not items:
            return []
        latest = items[0]
        if not isinstance(latest, dict):
            return []
        rel_file = str(latest.get("file") or "").strip()
        extend = str(latest.get("extend") or "").strip()
        parts = extend.split("_")
        if not rel_file or len(parts) < 7:
            return []
        map_len = int(parts[5])
        path_len = int(parts[6])
        blob = self._download_raw_s3(rel_file)
        if not blob or len(blob) < map_len:
            return []
        changed: list[tuple[str, bytes]] = []
        if map_len >= 13:
            lay_item = self._dedup_binary("lay", "live_lay.bin", blob[:map_len])
            if lay_item is not None:
                changed.append(lay_item)
        if path_len >= 13 and len(blob) >= map_len + path_len:
            rou_item = self._dedup_binary("rou", "live_rou.bin", blob[map_len : map_len + path_len])
            if rou_item is not None:
                changed.append(rou_item)
        return changed


def _mqtt_encode_str(value: str) -> bytes:
    raw = value.encode("utf-8")
    return struct.pack(">H", len(raw)) + raw


def _mqtt_encode_rem_len(length: int) -> bytes:
    out = bytearray()
    while True:
        byte = length % 128
        length //= 128
        if length > 0:
            byte |= 0x80
        out.append(byte)
        if length == 0:
            break
    return bytes(out)


def _mqtt_packet(ptype: int, body: bytes) -> bytes:
    return bytes([ptype]) + _mqtt_encode_rem_len(len(body)) + body


def _read_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("MQTT broker closed connection")
        buf.extend(chunk)
    return bytes(buf)


def _mqtt_read_packet(sock: socket.socket) -> tuple[int, bytes]:
    first = _read_exact(sock, 1)[0]
    mult = 1
    rem_len = 0
    while True:
        b = _read_exact(sock, 1)[0]
        rem_len += (b & 0x7F) * mult
        if not (b & 0x80):
            break
        mult *= 128
        if mult > 128 * 128 * 128:
            raise ValueError("Malformed MQTT remaining length")
    body = _read_exact(sock, rem_len) if rem_len else b""
    return first, body


class TuyaMobileMqttSubscriber:
    def __init__(
        self,
        client: TuyaMobileMapClient,
        on_binary: Callable[[str, bytes, str], None],
        *,
        keepalive_sec: int = 60,
    ) -> None:
        self._client = client
        self._on_binary = on_binary
        self._keepalive_sec = keepalive_sec
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._sock_lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="tuya-mobile-mqtt", daemon=True)
        self.connected: bool = False
        self.last_error: str | None = None
        self.last_push_ts: float | None = None
        self.last_push_path: str | None = None

    def start(self) -> None:
        if not self._client.mqtt_configured:
            return
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._sock_lock:
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def _build_client_id(self) -> str:
        uid_hash = hashlib.md5((self._client.uid + "sdkfasodifca").encode("utf-8")).hexdigest()
        return f"{SMART_LIFE_PACKAGE}_mb_{self._client.device_id_fp}_{uid_hash}_DEFAULT"

    def _build_password(self) -> str:
        return hashlib.md5(self._client.ecode.encode("utf-8")).hexdigest()[8:24]

    def _connect_and_subscribe(self) -> socket.socket:
        raw_sock = socket.create_connection((self._client.mqtt_host, self._client.mqtt_port), timeout=10.0)
        ctx = ssl.create_default_context()
        tls_sock = ctx.wrap_socket(raw_sock, server_hostname=self._client.mqtt_host)
        tls_sock.settimeout(10.0)

        connect_body = (
            _mqtt_encode_str("MQTT")
            + bytes([4, 0xC2])
            + struct.pack(">H", self._keepalive_sec)
            + _mqtt_encode_str(self._build_client_id())
            + _mqtt_encode_str(self._client.sid)
            + _mqtt_encode_str(self._build_password())
        )
        tls_sock.sendall(_mqtt_packet(0x10, connect_body))
        ptype, body = _mqtt_read_packet(tls_sock)
        if ptype != 0x20 or len(body) < 2 or body[1] != 0:
            tls_sock.close()
            raise ConnectionError(f"MQTT CONNACK rejected: ptype=0x{ptype:02x} body={body.hex()}")

        topics = [
            f"smart/mb/in/{self._client.device_id}",
            f"smart/mb/{self._client.uid}",
            f"m/w/{self._client.device_id}",
            f"m/m/i/{self._client.device_id}",
        ]
        sub_body = struct.pack(">H", 1) + b"".join(_mqtt_encode_str(t) + bytes([0]) for t in topics)
        tls_sock.sendall(_mqtt_packet(0x82, sub_body))
        tls_sock.settimeout(5.0)
        return tls_sock

    def _handle_publish(self, ptype: int, body: bytes, sock: socket.socket) -> None:
        if len(body) < 2:
            return
        tlen = struct.unpack(">H", body[:2])[0]
        if len(body) < 2 + tlen:
            return
        topic = body[2 : 2 + tlen].decode("utf-8", errors="replace")
        qos = (ptype >> 1) & 0x03
        pos = 2 + tlen
        if qos > 0:
            if len(body) < pos + 2:
                return
            pkt_id = struct.unpack(">H", body[pos : pos + 2])[0]
            pos += 2
            if qos == 1:
                sock.sendall(_mqtt_packet(0x40, struct.pack(">H", pkt_id)))
        payload = body[pos:]
        msg: dict[str, Any] | None = None
        for key in (self._client.local_key, self._build_password(), self._client.ecode):
            if not key:
                continue
            try:
                msg = decrypt_tuya_mqtt_payload(payload, key)
            except Exception:
                msg = None
            if msg is not None:
                break
        if not msg:
            log.info("Tuya mobile MQTT undecoded frame on %s (%d bytes, head=%s)", topic, len(payload), payload[:16].hex())
            return
        push = extract_sweeper_map_push(msg)
        if push is not None:
            map_type, map_path = push
            self.last_push_ts = time.time()
            self.last_push_path = map_path
            try:
                downloaded = self._client.download_s3_path(map_path, map_type=map_type)
            except Exception as exc:
                self.last_error = str(exc)
                log.warning("Failed to download pushed map %s: %s", map_path, exc)
                return
            if downloaded is not None:
                fname, blob = downloaded
                self._on_binary(fname, blob, map_path)
            return
        proto = msg.get("protocol")
        if proto not in (None, 4):
            log.info("Tuya mobile MQTT protocol=%s on %s", proto, topic)

    def _run(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            sock: socket.socket | None = None
            try:
                sock = self._connect_and_subscribe()
                with self._sock_lock:
                    self._sock = sock
                self.connected = True
                self.last_error = None
                backoff = 2.0
                log.info("Tuya mobile MQTT connected to %s:%s", self._client.mqtt_host, self._client.mqtt_port)
                last_ping = time.monotonic()
                while not self._stop.is_set():
                    now = time.monotonic()
                    if now - last_ping >= max(15.0, self._keepalive_sec / 2.0):
                        sock.sendall(b"\xc0\x00")
                        last_ping = now
                    try:
                        ptype, body = _mqtt_read_packet(sock)
                    except socket.timeout:
                        continue
                    pkt_kind = ptype & 0xF0
                    if pkt_kind == 0x30:
                        self._handle_publish(ptype, body, sock)
                    elif pkt_kind == 0x90:
                        log.info("Tuya mobile MQTT subscribed (%s)", body[2:].hex())
            except Exception as exc:
                self.connected = False
                if not self._stop.is_set():
                    self.last_error = str(exc)
                    log.warning("Tuya mobile MQTT disconnected: %s", exc)
            finally:
                self.connected = False
                with self._sock_lock:
                    if self._sock is sock:
                        self._sock = None
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
            if not self._stop.is_set():
                self._stop.wait(backoff)
                backoff = min(30.0, backoff * 2.0)
