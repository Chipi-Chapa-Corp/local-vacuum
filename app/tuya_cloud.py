import hashlib
import hmac
import json
import threading
import time
import urllib.request
import uuid
from typing import Any, Callable

EMPTY_BODY_HASH = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
TOKEN_ENDPOINT = "/v1.0/token?grant_type=1"
DEFAULT_CLOUD_ORIGIN = "https://openapi.tuyaeu.com"
TOKEN_EXPIRED_CODES = frozenset({1010, 1011})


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
