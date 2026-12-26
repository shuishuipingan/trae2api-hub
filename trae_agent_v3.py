# -*- coding: utf-8 -*-
"""Trae CN agent-v3 transport: POST /api/agent/v3/create_agent_task (issue #35).

The llm_utils_chat SOLO endpoint is a degraded path for deepseek-v4.1-flash-1214
(~230k context, no vision, no Max).  The model's real profile lives on the
agent-v3 channel: solo_agent, mode_type=2, up to ~1M context, 128000 output and
image attachments uploaded through the IDE resource API.

This module owns the wire format only:

  * AES-256-GCM request-body encryption (key = BASE_KEY with the first 8 bytes
    XORed with the random x-request-pin salt, x-requested-at is the AAD);
  * flattening an OpenAI chat conversation into the single user_input prompt;
  * deciding which images belong to the *current* turn (only those are
    uploaded and marked [Image #N]; images from earlier turns stay as text
    placeholders and are never re-uploaded);
  * the same-account image upload pipeline (URL -> PUT with CRC32 -> commit);
  * native MCP tool declarations and run_mcp unwrapping;
  * SSE parsing for thought / tool_call / token_usage / turn_completion.

Gateway policy (account selection, retries, HTTP error mapping, usage
accounting) stays in trae_proxy.py.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from collections import OrderedDict
from contextlib import closing

AGENT_V3_ORIGIN = "https://api5-normal.mchost.guru"
TASK_PATH = "/api/agent/v3/create_agent_task"
INTERRUPT_PATH = "/api/agent/v3/interrupt"
UPLOAD_URL_PATH = "/api/ide/v1/get_resource_upload_url"
UPLOAD_COMMIT_PATH = "/api/ide/v1/commit_resource_upload_result"

#: Trae client built-in key (also recoverable from the official client and
#: llm-api).  The first 8 bytes are XORed with x-request-pin per request.
DEFAULT_BASE_KEY_HEX = (
    "6195f24ca4d430f8a4833de7db8dac37d148a084e7464a351ffa68585c16b955"
)
CLIENT_VERSION = "3.4.38"
CLIENT_VERSION_CODE = "20261124"
APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"

HISTORICAL_IMAGE_PLACEHOLDER = "[历史图片（早前轮次已发过，本轮未重新附上）]"
_IMAGE_MIME_EXT = {"image/png": "png", "image/jpeg": "jpg",
                   "image/webp": "webp", "image/gif": "gif"}


class AgentV3Error(ValueError):
    """The client request cannot be represented on the agent-v3 channel."""


class AgentV3ImageError(AgentV3Error):
    """An invalid or unsupported image in the request."""


class AgentV3RemoteError(RuntimeError):
    """Upstream agent-v3 business error delivered as an SSE event:error."""

    def __init__(self, code, message=""):
        self.code = code
        self.message = str(message or "")
        super().__init__("agent-v3 error %s: %s" % (code, self.message or "(no message)"))


class AgentV3EmptyResponse(RuntimeError):
    """The stream ended without usable content (e.g. silent task_completion=false)."""


# ---------------------------------------------------------------------------
# AES-256-GCM (request body encryption)
# ---------------------------------------------------------------------------
_PURE_TABLES = None


def _aes_tables():
    global _PURE_TABLES
    if _PURE_TABLES is None:
        import trae_client as _tc
        sbox = _tc._SBOX

        def xtime(x):
            return ((x << 1) ^ 0x1B) & 0xFF if x & 0x80 else (x << 1) & 0xFF

        def mul(x, n):
            r = 0
            while n:
                if n & 1:
                    r ^= x
                x = xtime(x)
                n >>= 1
            return r

        te0, te1, te2, te3 = [], [], [], []
        for x in range(256):
            s = sbox[x]
            s2, s3 = mul(s, 2), mul(s, 3)
            te0.append((s2 << 24) | (s << 16) | (s << 8) | s3)
            te1.append((s3 << 24) | (s2 << 16) | (s << 8) | s)
            te2.append((s << 24) | (s3 << 16) | (s2 << 8) | s)
            te3.append((s << 24) | (s << 16) | (s3 << 8) | s2)
        _PURE_TABLES = (sbox, te0, te1, te2, te3)
    return _PURE_TABLES


class _FastAES256(object):
    """Pure-Python AES-256 block encryption (T-tables) for the stdlib fallback."""

    def __init__(self, key):
        import trae_client as _tc
        self._sbox, self._te0, self._te1, self._te2, self._te3 = _aes_tables()
        self._rounds = []
        for rk in _tc._expand_key(key):
            self._rounds.append(tuple(int.from_bytes(rk[i:i + 4], "big")
                                      for i in (0, 4, 8, 12)))

    def encrypt_block(self, block):
        if len(block) != 16:
            raise ValueError("AES block must be 16 bytes")
        rk = self._rounds[0]
        w0 = int.from_bytes(block[0:4], "big") ^ rk[0]
        w1 = int.from_bytes(block[4:8], "big") ^ rk[1]
        w2 = int.from_bytes(block[8:12], "big") ^ rk[2]
        w3 = int.from_bytes(block[12:16], "big") ^ rk[3]
        te0, te1, te2, te3 = self._te0, self._te1, self._te2, self._te3
        for rnd in range(1, len(self._rounds) - 1):
            rk = self._rounds[rnd]
            n0 = (te0[(w0 >> 24) & 255] ^ te1[(w1 >> 16) & 255]
                  ^ te2[(w2 >> 8) & 255] ^ te3[w3 & 255] ^ rk[0])
            n1 = (te0[(w1 >> 24) & 255] ^ te1[(w2 >> 16) & 255]
                  ^ te2[(w3 >> 8) & 255] ^ te3[w0 & 255] ^ rk[1])
            n2 = (te0[(w2 >> 24) & 255] ^ te1[(w3 >> 16) & 255]
                  ^ te2[(w0 >> 8) & 255] ^ te3[w1 & 255] ^ rk[2])
            n3 = (te0[(w3 >> 24) & 255] ^ te1[(w0 >> 16) & 255]
                  ^ te2[(w1 >> 8) & 255] ^ te3[w2 & 255] ^ rk[3])
            w0, w1, w2, w3 = n0, n1, n2, n3
        sbox, rk = self._sbox, self._rounds[-1]

        def col(a, b, c, d, key_word):
            return ((sbox[(a >> 24) & 255] << 24) | (sbox[(b >> 16) & 255] << 16)
                    | (sbox[(c >> 8) & 255] << 8) | sbox[d & 255]) ^ key_word

        o0 = col(w0, w1, w2, w3, rk[0])
        o1 = col(w1, w2, w3, w0, rk[1])
        o2 = col(w2, w3, w0, w1, rk[2])
        o3 = col(w3, w0, w1, w2, rk[3])
        return b"".join(x.to_bytes(4, "big") for x in (o0, o1, o2, o3))


_GCM_R = 0xE1000000000000000000000000000000


def _gf_mul_raw(x, y):
    """Multiplication in GF(2^128) using the GCM bit order (MSB first)."""
    z = 0
    v = y
    for i in range(128):
        if x & (1 << (127 - i)):
            z ^= v
        if v & 1:
            v = (v >> 1) ^ _GCM_R
        else:
            v >>= 1
    return z


class _GHash(object):
    def __init__(self, h_int):
        self.h = h_int
        powers = []
        v = h_int
        for _ in range(128):
            powers.append(v)
            v = (v >> 1) ^ _GCM_R if v & 1 else v >> 1
        # Byte-position tables: byte pos p (from the LSB) covers bits 8p..8p+7.
        self.tables = []
        for pos in range(16):
            bits = [powers[127 - (8 * pos + j)] for j in range(8)]
            arr = [0] * 256
            for val in range(1, 256):
                low = val & -val
                arr[val] = arr[val ^ low] ^ bits[low.bit_length() - 1]
            self.tables.append(arr)

    def mul_h(self, x):
        tables = self.tables
        out = 0
        for pos in range(16):
            out ^= tables[pos][(x >> (8 * pos)) & 255]
        return out

    def mac(self, aad, ct):
        y = 0
        for off in range(0, len(aad), 16):
            block = aad[off:off + 16]
            if len(block) < 16:
                block = block + b"\0" * (16 - len(block))
            y = self.mul_h(y ^ int.from_bytes(block, "big"))
        for off in range(0, len(ct), 16):
            block = ct[off:off + 16]
            if len(block) < 16:
                block = block + b"\0" * (16 - len(block))
            y = self.mul_h(y ^ int.from_bytes(block, "big"))
        lengths = ((len(aad) * 8) << 64) | (len(ct) * 8)
        return self.mul_h(y ^ lengths)


def _ctr_xor(aes, nonce, start_counter, data):
    if not data:
        return b""
    n = len(data)
    blocks = (n + 15) // 16
    stream = bytearray()
    for i in range(blocks):
        counter = ((start_counter + i) & 0xFFFFFFFF).to_bytes(4, "big")
        stream.extend(aes.encrypt_block(nonce + counter))
    return (int.from_bytes(data, "big")
            ^ int.from_bytes(bytes(stream[:n]), "big")).to_bytes(n, "big")


def _pure_gcm_core(key, nonce, data, aad, encrypting):
    if len(nonce) != 12:
        raise ValueError("AES-GCM here requires a 12-byte nonce")
    aes = _FastAES256(key)
    h = int.from_bytes(aes.encrypt_block(b"\0" * 16), "big")
    ghash = _GHash(h)
    j0 = nonce + b"\0\0\0\1"
    s0 = aes.encrypt_block(j0)
    if encrypting:
        ct = _ctr_xor(aes, nonce, 2, data)
        mac = bytes(a ^ b for a, b in zip(s0, ghash.mac(aad, ct).to_bytes(16, "big")))
        return ct + mac
    if len(data) < 16:
        raise ValueError("ciphertext too short")
    ct, tag = data[:-16], data[-16:]
    mac = bytes(a ^ b for a, b in zip(s0, ghash.mac(aad, ct).to_bytes(16, "big")))
    if not hmac.compare_digest(mac, tag):
        raise ValueError("AES-GCM authentication failed")
    return _ctr_xor(aes, nonce, 2, ct)


def _pure_gcm_encrypt(key, nonce, plaintext, aad=b""):
    return _pure_gcm_core(key, nonce, plaintext, aad, True)


def _pure_gcm_decrypt(key, nonce, ciphertext_with_tag, aad=b""):
    return _pure_gcm_core(key, nonce, ciphertext_with_tag, aad, False)


def gcm_encrypt(key, nonce, plaintext, aad=b""):
    """AES-GCM encrypt returning ct||tag. Native backends when present, else pure."""
    backend = str(os.environ.get("TRAE_AGENT_V3_CRYPTO", "") or "").strip().lower()
    if backend != "pure":
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except Exception:                              # noqa: BLE001
            AESGCM = None
        if AESGCM is not None:
            return AESGCM(key).encrypt(nonce, plaintext, aad)
        try:
            from Cryptodome.Cipher import AES as _CAES
        except Exception:                              # noqa: BLE001
            _CAES = None
        if _CAES is not None:
            cipher = _CAES.new(key, _CAES.MODE_GCM, nonce=nonce)
            if aad:
                cipher.update(aad)
            ct, tag = cipher.encrypt_and_digest(plaintext)
            return ct + tag
    return _pure_gcm_encrypt(key, nonce, plaintext, aad)


def gcm_decrypt(key, nonce, ciphertext_with_tag, aad=b""):
    backend = str(os.environ.get("TRAE_AGENT_V3_CRYPTO", "") or "").strip().lower()
    if backend != "pure":
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except Exception:                              # noqa: BLE001
            AESGCM = None
        if AESGCM is not None:
            return AESGCM(key).decrypt(nonce, ciphertext_with_tag, aad)
        try:
            from Cryptodome.Cipher import AES as _CAES
        except Exception:                              # noqa: BLE001
            _CAES = None
        if _CAES is not None:
            cipher = _CAES.new(key, _CAES.MODE_GCM, nonce=nonce)
            if aad:
                cipher.update(aad)
            return cipher.decrypt_and_verify(ciphertext_with_tag[:-16],
                                             ciphertext_with_tag[-16:])
    return _pure_gcm_decrypt(key, nonce, ciphertext_with_tag, aad)


def _base_key():
    raw = (os.environ.get("TRAE_AGENT_V3_BASE_KEY")
           or os.environ.get("TRAE_BASE_KEY") or DEFAULT_BASE_KEY_HEX)
    try:
        key = bytes.fromhex(raw.strip())
    except ValueError:
        raise ValueError("BASE_KEY must be hex") from None
    if len(key) != 32:
        raise ValueError("BASE_KEY must be 32 bytes")
    return key


def derive_key(base_key, salt):
    if len(base_key) != 32:
        raise ValueError("BASE_KEY must be 32 bytes")
    if len(salt) != 8:
        raise ValueError("salt must be 8 bytes")
    key = bytearray(base_key)
    for i in range(8):
        key[i] ^= salt[i]
    return bytes(key)


def encrypt_payload(plaintext, *, base_key_hex=None, salt=None, nonce=None,
                    requested_at=None):
    """Encrypt a request body the way the Trae client does.

    Returns {"body": base64(nonce||ct||tag), "request_pin": hex(salt8),
             "requested_at": unix seconds string}.  The last two are the
             x-request-pin / x-requested-at headers (AAD = requested_at).
    """
    if isinstance(plaintext, str):
        plaintext = plaintext.encode("utf-8")
    key = bytes.fromhex(base_key_hex) if base_key_hex else _base_key()
    if len(key) != 32:
        raise ValueError("BASE_KEY must be 32 bytes")
    salt = os.urandom(8) if salt is None else bytes(salt)
    nonce = os.urandom(12) if nonce is None else bytes(nonce)
    ts = str(int(time.time()) if requested_at is None else int(requested_at))
    sealed = gcm_encrypt(derive_key(key, salt), nonce, bytes(plaintext),
                         ts.encode("ascii"))
    blob = nonce + sealed
    return {"body": base64.b64encode(blob).decode("ascii"),
            "request_pin": salt.hex(), "requested_at": ts}


def decrypt_payload(body_b64, request_pin, requested_at,
                    *, base_key_hex=None):
    """Inverse of encrypt_payload (debugging / offline verification)."""
    key = bytes.fromhex(base_key_hex) if base_key_hex else _base_key()
    salt = bytes.fromhex(str(request_pin))
    blob = base64.b64decode(body_b64)
    if len(blob) < 12 + 16:
        raise ValueError("encrypted body too short")
    return gcm_decrypt(derive_key(key, salt), blob[:12], blob[12:],
                       str(requested_at).encode("ascii"))


# ---------------------------------------------------------------------------
# Account identity / headers
# ---------------------------------------------------------------------------
def _as_map(account):
    if isinstance(account, dict):
        return account
    for name in ("to_desktop_dict", "to_dict"):
        fn = getattr(account, name, None)
        if callable(fn):
            try:
                data = fn()
                if isinstance(data, dict):
                    return data
            except Exception:                          # noqa: BLE001
                pass
    try:
        return dict(vars(account))
    except Exception:                                  # noqa: BLE001
        return {}


def _account_token(account):
    a = _as_map(account)
    for key in ("token", "access_token", "accessToken", "ide_token"):
        val = a.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    raise AgentV3Error("account access token is empty")


def _uid_of(a):
    """Account uid across raw objects, desktop dicts (userId) and dict views."""
    for key in ("uid", "userId", "user_id", "user_unique_id"):
        val = a.get(key)
        if val not in (None, ""):
            return str(val).strip()
    return ""


def _device_identity(account):
    import trae_fingerprint as fp
    a = _as_map(account)
    uid = _uid_of(a)
    extra = a.get("extra") if isinstance(a.get("extra"), dict) else {}
    raw_dev = (a.get("device_id") or extra.get("device_id")
               or os.environ.get("TRAE_DEVICE_ID") or "").strip()
    raw_mid = (a.get("machine_id") or extra.get("machine_id")
               or os.environ.get("TRAE_MACHINE_ID") or "").strip()
    # Issue #37: CN chat device must be 15 digits + 64-hex machine id.
    dev, mid = fp.cn_chat_device(uid, raw_dev, raw_mid)
    return uid, str(dev), str(mid)


def _client_version():
    return (os.environ.get("TRAE_AGENT_V3_IDE_VERSION") or CLIENT_VERSION).strip()


def _client_version_code():
    return (os.environ.get("TRAE_AGENT_V3_IDE_VERSION_CODE") or CLIENT_VERSION_CODE).strip()


def build_headers(account, request_pin=None, requested_at=None, *,
                  accept="text/event-stream", json_body=True):
    """Official Trae CN headers (+ request-pin/requested-at when encrypted)."""
    import trae_fingerprint as fp
    a = _as_map(account)
    token = _account_token(a)
    uid, dev, mid = _device_identity(a)
    version, code = _client_version(), _client_version_code()
    now_ms = int(time.time() * 1000)
    trace = uuid.uuid4().hex
    span = uuid.uuid4().hex[:16]
    try:
        brand = urllib.parse.quote(str(fp.trae_device_brand() or "All Series"), safe="")
        os_ver = str(fp.trae_os_version() or "Windows 11 Pro")
    except Exception:                                  # noqa: BLE001
        brand, os_ver = "All Series", "Windows 11 Pro"
    headers = {
        "Content-Type": "application/json" if json_body else "application/octet-stream",
        "Accept": accept,
        "User-Agent": "TraeClient/TTNet",
        "Authorization": "Cloud-IDE-JWT " + token,
        "X-Cloudide-Token": token,
        "X-Ide-Token": token,
        "X-Uid": uid,
        "X-App-Id": APP_ID,
        "App-Version": version,
        "X-App-Version": version,
        "X-Ide-Version": version,
        "X-Ide-Version-Code": code,
        "X-App-Version-Code": code,
        "X-Ide-Version-Type": "stable",
        "X-Plugin-Channel": "stable_cn",
        "Package-Type": "stable_cn",
        "X-Device-Id": dev,
        "X-Machine-Id": mid,
        "X-Device-Type": "windows",
        "X-Device-Cpu": "Intel",
        "X-OS-Version": os_ver,
        "X-Device-Brand": brand,
        "Request-Traffic-Type": "prod",
        "X-User-Region": "CN",
        "X-Harness": "1",
        "X-Bridge-Transport": "aha",
        "X-Agent-Host-Type": "0",
        "X-Lgw-Req-Sdk-Type": "3",
        "X-Custom-Trace-Id": trace,
        "Traceparent": "00-%s-%s-01" % (trace, span),
        "X-Flow-Traceparent": "04-%s-%s-01" % (trace, span),
        "X-Request-Id": "req_" + str(uuid.uuid4()),
        "X-Trae-Request-Id": str(uuid.uuid4()),
        # Trae CN 2026-12-26 起对 create_agent_task 做头校验：缺 X-Helios 或
        # X-Medusa 直接 403 {"code":4011,"message":"access_rejected [U002]"}。
        # 见 magpie-community/plugins#2998：两个头都带上（任意值）即恢复 200。
        "X-Helios": "1:trae2api:agent",
        "X-Medusa": "m" + uuid.uuid4().hex[:16],
    }
    if request_pin is not None:
        headers["X-Request-Pin"] = str(request_pin)
    if requested_at is not None:
        headers["X-Requested-At"] = str(requested_at)
        headers["X-Requested-At-Ms"] = str(now_ms)
    return headers


def _origin(account=None, origin=None):
    if origin:
        return str(origin).rstrip("/")
    a = _as_map(account)
    return str(os.environ.get("TRAE_AGENT_V3_ORIGIN")
               or a.get("agent_v3_origin") or AGENT_V3_ORIGIN).rstrip("/")


_urlopen = urllib.request.urlopen


# ---------------------------------------------------------------------------
# Image upload pipeline (must run as the same account that executes the task)
# ---------------------------------------------------------------------------
class _BoundedCache(object):
    def __init__(self, limit=2048):
        self.limit = limit
        self.data = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            value = self.data.get(key)
            if value is not None:
                self.data.move_to_end(key)
            return value

    def put(self, key, value):
        with self.lock:
            self.data[key] = value
            self.data.move_to_end(key)
            while len(self.data) > self.limit:
                self.data.popitem(last=False)

    def clear(self):
        with self.lock:
            self.data.clear()

    def __len__(self):
        return len(self.data)


IMAGE_CACHE = _BoundedCache()


def clear_image_cache():
    IMAGE_CACHE.clear()


def _image_limits():
    names = ("TRAE_AGENT_V3_MAX_IMAGE_BYTES", "TRAE_AGENT_V3_MAX_TOTAL_IMAGE_BYTES")
    values = []
    for name, default in zip(names, (8 * 1024 * 1024, 20 * 1024 * 1024)):
        raw = os.environ.get(name)
        try:
            value = int(raw) if raw else default
        except ValueError:
            raise AgentV3ImageError("%s must be a positive integer in bytes" % name) from None
        if value <= 0:
            raise AgentV3ImageError("%s must be a positive integer in bytes" % name)
        values.append(value)
    if values[0] > values[1]:
        raise AgentV3ImageError("%s cannot exceed %s" % names)
    return values[0], values[1]


def parse_inline_image(url, *, limit=None):
    """Parse an inline data:image/... URL into (bytes, mime, ext)."""
    if limit is None:
        limit, _ = _image_limits()
    if not isinstance(url, str) or not url.strip():
        raise AgentV3ImageError("image_url.url must be a non-empty string")
    if not url.startswith("data:"):
        raise AgentV3ImageError(
            "agent-v3 images require inline base64 data URLs (data:image/png;base64,...); "
            "remote URLs are not supported")
    header, sep, encoded = url.partition(",")
    if not sep or not encoded:
        raise AgentV3ImageError("invalid data URL in image")
    m = re.match(r"^data:(image/(?:png|jpeg|webp|gif));base64$", header.strip().lower())
    if not m:
        raise AgentV3ImageError("unsupported image data URL (png/jpeg/webp/gif base64 only)")
    mime = m.group(1)
    if len(encoded) > 4 * ((limit + 2) // 3):
        raise AgentV3ImageError("image size limit exceeded (%d bytes decoded)" % limit)
    try:
        data = base64.b64decode(encoded, validate=True)
    except Exception:                                  # noqa: BLE001
        raise AgentV3ImageError("invalid base64 data in image") from None
    if not data:
        raise AgentV3ImageError("empty image")
    if len(data) > limit:
        raise AgentV3ImageError("image size limit exceeded (%d bytes decoded)" % limit)
    return data, mime, _IMAGE_MIME_EXT[mime]


def _unwrap_envelope(obj):
    if not isinstance(obj, dict):
        return {}
    for key in ("Result", "result", "data", "Data"):
        inner = obj.get(key)
        if isinstance(inner, dict) and (inner.get("store_infos") or inner.get("upload_hosts")
                                        or inner.get("success_oids") or inner.get("override_resource_id")
                                        or inner.get("overrideResourceId")):
            return inner
    return obj


def _post_json(url, payload, headers, timeout, opener=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    fn = opener or _urlopen
    with fn(req, timeout=timeout) as resp:
        raw = resp.read()
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:                                  # noqa: BLE001
        return {}


def _first_upload_host(upload_hosts):
    if isinstance(upload_hosts, str):
        return upload_hosts
    if isinstance(upload_hosts, list):
        for host in upload_hosts:
            if isinstance(host, str) and host.strip():
                return host.strip()
            if isinstance(host, dict):
                for key in ("host", "url", "upload_host", "domain"):
                    if isinstance(host.get(key), str) and host[key].strip():
                        return host[key].strip()
    return ""


def _find_override_id(obj):
    if isinstance(obj, dict):
        for key in ("override_resource_id", "overrideResourceId"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for val in obj.values():
            found = _find_override_id(val)
            if found:
                return found
    elif isinstance(obj, list):
        for val in obj:
            found = _find_override_id(val)
            if found:
                return found
    return ""


def upload_image(account, data, mime, *, origin=None, timeout=60, opener=None):
    """Upload raw image bytes with the given account and return image_id.

    Flow (official IDE resource API):
      1. POST {origin}/api/ide/v1/get_resource_upload_url
             {"targets":["<uuid>.<ext>"],"biz_type":"image"}
         -> {session_key, store_infos:[{auth, store_uri}], upload_hosts}
      2. PUT https://<upload_host>/<store_uri> raw bytes with Authorization,
         Content-CRC32 (%08x) and Content-Type
      3. POST {origin}/api/ide/v1/commit_resource_upload_result
             {oids, success_oids, session_key, biz_type:"image"} (failure is non-fatal)
      4. image_id = override_resource_id || store_uri

    The image_id is scoped to the uploading account; results are cached by
    (uid, sha256(image)) so retries and later turns do not re-upload.
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise AgentV3ImageError("empty image data")
    data = bytes(data)
    mime = str(mime or "").lower()
    if mime not in _IMAGE_MIME_EXT:
        raise AgentV3ImageError("unsupported image MIME type: %s" % mime)
    uid, _, _ = _device_identity(account)
    digest = hashlib.sha256(data).hexdigest()
    cache_key = (uid, digest)
    cached = IMAGE_CACHE.get(cache_key)
    if cached:
        return cached
    base = _origin(account, origin)
    headers = build_headers(account, accept="application/json", json_body=True)
    filename = "%s.%s" % (uuid.uuid4(), _IMAGE_MIME_EXT[mime])
    try:
        meta = _post_json(base + UPLOAD_URL_PATH,
                          {"targets": [filename], "biz_type": "image"},
                          headers, timeout, opener)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(400).decode("utf-8", "replace")
        except Exception:                              # noqa: BLE001
            pass
        finally:
            try:
                exc.close()
            except Exception:                          # noqa: BLE001
                pass
        raise RuntimeError("image upload URL request failed: HTTP %s %s"
                           % (exc.code, detail[:200])) from exc
    except Exception as exc:                           # noqa: BLE001
        raise RuntimeError("image upload URL request failed: %s" % exc) from exc
    info = _unwrap_envelope(meta)
    stores = info.get("store_infos") or []
    store = stores[0] if isinstance(stores, list) and stores and isinstance(stores[0], dict) else {}
    store_uri = str(store.get("store_uri") or store.get("storeUri") or "").strip()
    auth = str(store.get("auth") or store.get("Authorization") or "").strip()
    session_key = str(info.get("session_key") or info.get("sessionKey") or "").strip()
    override = str(store.get("override_resource_id") or store.get("overrideResourceId")
                   or _find_override_id(info) or "").strip()
    if not store_uri:
        raise RuntimeError("image upload URL response has no store_uri")
    host = _first_upload_host(info.get("upload_hosts") or info.get("uploadHosts"))
    if store_uri.startswith("http://") or store_uri.startswith("https://"):
        put_url = store_uri
    else:
        if not host:
            raise RuntimeError("image upload URL response has no upload_hosts")
        if "://" not in host:
            host = "https://" + host
        put_url = host.rstrip("/") + "/" + store_uri.lstrip("/")
    crc = zlib.crc32(data) & 0xFFFFFFFF
    put_headers = {
        "Authorization": auth,
        "Content-CRC32": "%08x" % crc,
        "Content-Type": mime,
    }
    put_req = urllib.request.Request(put_url, data=data, headers=put_headers, method="PUT")
    try:
        with (opener or _urlopen)(put_req, timeout=timeout) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(400).decode("utf-8", "replace")
        except Exception:                              # noqa: BLE001
            pass
        finally:
            try:
                exc.close()
            except Exception:                          # noqa: BLE001
                pass
        raise RuntimeError("image upload failed: HTTP %s %s" % (exc.code, detail[:200])) from exc
    except Exception as exc:                           # noqa: BLE001
        raise RuntimeError("image upload failed: %s" % exc) from exc
    # Commit is advisory; a failed commit must not mask a successful PUT.
    try:
        committed = _post_json(base + UPLOAD_COMMIT_PATH, {
            "oids": [store_uri], "success_oids": [store_uri],
            "session_key": session_key, "biz_type": "image",
        }, headers, timeout, opener)
        override = _find_override_id(committed) or override
    except Exception:                                  # noqa: BLE001
        pass
    image_id = override or store_uri
    IMAGE_CACHE.put(cache_key, image_id)
    return image_id


# ---------------------------------------------------------------------------
# Request body construction
# ---------------------------------------------------------------------------
def _is_system_role(role):
    return str(role or "").strip().lower() in ("system", "developer")


def _part_text(part):
    if isinstance(part, str):
        return part
    if not isinstance(part, dict):
        return ""
    ptype = str(part.get("type") or "").lower()
    if ptype in ("text", "input_text", "output_text"):
        val = part.get("text")
        if val is None:
            val = part.get("content")
        return "" if val is None else str(val)
    if "text" in part and not ptype:
        return str(part.get("text") or "")
    return ""


def _part_image_url(part):
    if isinstance(part, str) or not isinstance(part, dict):
        return None
    img = part.get("image_url")
    if isinstance(img, dict) and isinstance(img.get("url"), str):
        return img["url"]
    if isinstance(img, str):
        return img
    ptype = str(part.get("type") or "").lower()
    if ptype in ("image_url", "image", "input_image") or "image_url" in part:
        for key in ("url", "image", "data"):
            val = part.get(key)
            if isinstance(val, str) and val:
                return val
            if isinstance(val, dict) and isinstance(val.get("url"), str):
                return val["url"]
    return None


def _content_parts(content):
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return content
    if isinstance(content, dict):
        return [content]
    return [{"type": "text", "text": str(content)}]


def _render_message_parts(content, *, current, image_limit, image_remaining,
                          collected):
    """Return (text, remaining_bytes). Current-turn images are parsed + collected."""
    pieces = []
    for part in _content_parts(content):
        url = _part_image_url(part)
        if url is not None:
            if current:
                limit = min(image_limit, image_remaining)
                try:
                    data, mime, ext = parse_inline_image(url, limit=limit)
                except AgentV3ImageError as exc:
                    if image_remaining < image_limit and "size limit" in str(exc):
                        raise AgentV3ImageError(
                            "agent-v3 image size limit exceeded (request total %d bytes)"
                            % image_total_limit) from None
                    raise
                image_remaining -= len(data)
                collected["images"].append({"data": data, "mime": mime, "ext": ext,
                                            "sha256": hashlib.sha256(data).hexdigest()})
                pieces.append("[Image #%d]" % len(collected["images"]))
            else:
                pieces.append(HISTORICAL_IMAGE_PLACEHOLDER)
            continue
        text = _part_text(part)
        if text:
            pieces.append(text)
    return "\n".join(pieces), image_remaining


def flatten_messages(messages, *, image_limit=None, image_total_limit=None):
    """Serialize OpenAI messages into agent-v3's text input.

    Returns (prompt_text, current_images, system_prompt).

    Agent-v3 receives a single text input, not Chat-style messages. Keep the
    transcript as JSON Lines so each role, call ID and multiline result stays
    in its own record. A final tool result continues the active user task.

    Only the trailing contiguous run of role=user messages at the very end of
    the conversation is the current turn.  Images inside that run are parsed,
    kept as "[Image #N]" markers and returned for upload.  Images anywhere else
    (earlier turns, assistant/tool messages, or everything when the last
    message is not a user message) become a text placeholder and are never
    uploaded.  This mirrors the bug fixed by the issue reporter: re-sending old
    screenshots makes the model treat history as newly attached.
    """
    if image_limit is None or image_total_limit is None:
        lim, total = _image_limits()
        image_limit = lim if image_limit is None else image_limit
        image_total_limit = total if image_total_limit is None else image_total_limit
    if not isinstance(messages, list):
        raise AgentV3Error("messages must be an array")
    # Locate the trailing contiguous user segment (the current turn).
    turn_start = len(messages)
    if messages:
        last_role = str((messages[-1] or {}).get("role") or "").strip().lower() \
            if isinstance(messages[-1], dict) else ""
        if last_role == "user":
            turn_start = len(messages) - 1
            while turn_start > 0:
                prev = messages[turn_start - 1]
                if isinstance(prev, dict) and str(prev.get("role") or "").strip().lower() == "user":
                    turn_start -= 1
                else:
                    break
    collected = {"images": []}
    remaining = image_total_limit
    records, system_texts = [], []
    last_role = None
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        text, remaining = _render_message_parts(
            msg.get("content"), current=role == "user" and idx >= turn_start,
            image_limit=image_limit, image_remaining=remaining, collected=collected)
        if _is_system_role(role):
            text = text.strip()
            if text:
                system_texts.append(text)
            continue
        record = {"role": role, "content": text}
        if role == "assistant":
            calls = []
            for call in msg.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                args = fn.get("arguments")
                calls.append({"id": str(call.get("id") or ""),
                              "name": str(fn.get("name") or call.get("name") or "").strip(),
                              "arguments": "" if args is None else args})
            if calls:
                record["tool_calls"] = calls
        elif role in ("tool", "function"):
            record["tool_call_id"] = str(msg.get("tool_call_id") or "")
            if msg.get("name"):
                record["name"] = str(msg["name"])
        records.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
        last_role = role
    if not records:
        raise AgentV3Error("messages must contain a non-system message")
    prompt = "Conversation (oldest first; one JSON message per line):\n" + "\n".join(records)
    if last_role in ("tool", "function"):
        # Keep turn-dependent framing after the history for prefix caching.
        prompt += ("\nContinue the current user task using the tool results above. "
                   "There is no new user message.")
    return prompt, collected["images"], "\n\n".join(system_texts)


def _selected_client_tools(payload):
    tools = payload.get("tools")
    choice = payload.get("tool_choice")
    choice_name = None
    if isinstance(choice, str):
        low = choice.strip().lower()
        if low == "none":
            return
        if low not in ("", "auto", "required", "any"):
            choice_name = choice.strip()
    elif isinstance(choice, dict):
        if choice.get("type") == "none":
            return
        fn = choice.get("function") if isinstance(choice.get("function"), dict) else choice
        choice_name = str(fn.get("name") or "").strip() or None
    seen = set()
    if isinstance(tools, list):
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            name = str(fn.get("name") or "").strip()
            if not name or name in seen or (choice_name and name != choice_name):
                continue
            seen.add(name)
            yield name, fn


_DISPATCH_TOOLS = {"ToolSearch", "DeferExecuteTool", "Agent", "SendMessage",
                   "new_context", "run_mcp"}


def _tool_label(name, declared):
    # The model sees full_label during discovery. Avoid teaching it a different
    # name from the transcript, except where Trae already owns the spelling.
    label = name
    if name in _DISPATCH_TOOLS:
        while label in declared:
            label = "client_" + label
    return label


def _tool_specs(payload):
    specs = []
    selected = dict(_selected_client_tools(payload))
    for name, fn in selected.items():
        desc = str(fn.get("description") or "")
        params = fn.get("parameters")
        if params is None:
            params = {"type": "object", "properties": {}}
        if isinstance(params, str):
            try:
                json.loads(params)
                schema = params
            except Exception:                          # noqa: BLE001
                schema = json.dumps({"type": "object", "properties": {}})
        else:
            schema = json.dumps(params, ensure_ascii=False)
        specs.append({"name": name, "full_label": _tool_label(name, selected),
                      "description": desc, "input_schema": schema})
    if not specs:
        return [], {}, []
    names = list(selected)
    return ([{"server_name": "client", "defer_loading_server_name": "client",
              "tools": specs}],
            {"client": names}, names)


def _first_user_basis(messages, explicit_session=None, scope=""):
    """Deterministic conversation basis: explicit session or first user text."""
    if explicit_session:
        return "agent-v3-session|%s|%s" % (str(scope or ""), str(explicit_session))
    first = ""
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, dict) or str(msg.get("role") or "").lower() != "user":
                continue
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                first = content.strip()
                break
            if isinstance(content, list):
                parts = []
                for part in content:
                    if isinstance(part, str):
                        parts.append(part)
                    elif isinstance(part, dict):
                        text = _part_text(part)
                        if text:
                            parts.append(text)
                        else:
                            url = _part_image_url(part)
                            if url:
                                parts.append("[image:%s]" % hashlib.sha256(
                                    str(url).encode("utf-8")).hexdigest()[:16])
                first = "\n".join(parts).strip()
                if first:
                    break
            elif isinstance(content, dict):
                first = (_part_text(content) or str(content.get("content") or "")).strip()
                if first:
                    break
    if not first:
        head = messages[:1] if isinstance(messages, list) and messages else messages
        first = json.dumps(head, ensure_ascii=False, sort_keys=True)
    return "agent-v3-first|%s|%s" % (str(scope or ""), first)


def derive_conversation_id(messages, explicit_session=None, scope=""):
    """Stable per-conversation UUID (scope by API key/account to avoid collisions)."""
    basis = _first_user_basis(messages, explicit_session=explicit_session, scope=scope)
    raw = bytearray(hashlib.sha256(basis.encode("utf-8")).digest()[:16])
    raw[6] = (raw[6] & 0x0F) | 0x40
    raw[8] = (raw[8] & 0x3F) | 0x80
    h = bytes(raw).hex()
    return "%s-%s-%s-%s-%s" % (h[:8], h[8:12], h[12:16], h[16:20], h[20:32])


# Only digests, expiry times and provider history IDs live beyond one request.
_TOOL_HISTORY = _BoundedCache(limit=256)
_HISTORY_TTL = 1800
_HISTORY_LIMIT = 600


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _call_key(prefix, text, calls):
    """Match the assistant the client actually saw, ignoring wire formatting."""
    normalized = []
    for call in calls:
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            return None
        fn = call["function"]
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                return None
        normalized.append((call.get("id"), fn.get("name"), args))
    return _digest([prefix, text or "", normalized])


class ToolTurn:
    """Continue only the exact tool turn returned to this caller.

    conversation_id alone is insufficient: two requests can start with the
    same user text, or fork from an edited transcript. An incomplete or stale
    match always uses the caller's complete transcript.
    """

    def __init__(self):
        self.allowed = set()
        self.prefix = None
        self.ids = []
        self.next_role = "user"
        self.last_calls = []
        self.pending = set()
        self.full_body = None
        self.retry = None
        # Per-request execution state for streaming retry / cancellation.
        self.retry_4011_body = None   # callable -> rebuilt body bytes (rotated scope)
        self._retry_4011_open = None  # installed by open()
        self._4011_retried = False
        self.account = None
        self.task_id = None
        self.finished = False
        self.saw_visible = False
        self._interrupt_sent = False

    def prepare(self, messages, uid, scope, conversation, model, servers):
        scope_key = _digest([uid, str(scope or ""), conversation, model, servers])
        start = len(messages)
        while (start and isinstance(messages[start - 1], dict)
               and messages[start - 1].get("role") == "tool"):
            start -= 1
        has_results = 0 < start < len(messages)
        split = start - 1 if has_results else len(messages)
        # Feed the input once even when looking up a long conversation prefix.
        digest = hashlib.sha256(scope_key.encode())
        for i, msg in enumerate(messages):
            if i == split:
                previous = digest.hexdigest()
            digest.update(_digest(msg).encode())
        self.prefix = digest.hexdigest()
        if not has_results:
            return messages
        assistant = messages[split]
        if not isinstance(assistant, dict) or assistant.get("role") != "assistant":
            return messages
        calls = assistant.get("tool_calls") or []
        results = messages[start:]
        if not isinstance(calls, list) or not calls or len(calls) != len(results):
            return messages
        ids = [c.get("id") for c in calls if isinstance(c, dict)]
        returned = [m.get("tool_call_id") for m in results]
        if (not all(isinstance(k, str) and k for k in ids + returned)
                or len(set(ids)) != len(calls) or set(ids) != set(returned)):
            return messages
        key = _call_key(previous, assistant.get("content"), calls)
        entry = _TOOL_HISTORY.get(key)
        if not entry or entry[0] <= time.monotonic() or len(entry[1]) >= _HISTORY_LIMIT:
            return messages
        self.ids = list(entry[1])
        return [m for m in messages[:split] if isinstance(m, dict)
                and _is_system_role(m.get("role"))] + results

    def observe(self, history_id, message):
        """Accept only a complete user -> (assistant -> tools)* -> assistant run."""
        if not self.prefix:
            return
        role = message.get("role")
        if (not isinstance(history_id, str) or not history_id or len(history_id) > 128
                or history_id in self.ids or len(self.ids) >= _HISTORY_LIMIT
                or role != self.next_role):
            self.prefix = None
            return
        self.ids.append(history_id)
        if role == "assistant":
            self.last_calls = [c.get("id") for c in message.get("tool_calls") or []]
            if (not all(isinstance(k, str) and k for k in self.last_calls)
                    or len(set(self.last_calls)) != len(self.last_calls)):
                self.prefix = None
                return
            self.pending = set(self.last_calls)
            self.next_role = "tool"
        elif role == "tool":
            cid = message.get("tool_call_id")
            if not isinstance(cid, str) or cid not in self.pending:
                self.prefix = None
                return
            self.pending.remove(cid)
            self.last_calls = []
            if not self.pending:
                self.next_role = "assistant"
        else:
            self.next_role = "assistant"

    def save(self, content, calls):
        if self.prefix and calls and self.last_calls == [c["id"] for c in calls]:
            key = _call_key(self.prefix, content, calls)
            if key:
                _TOOL_HISTORY.put(key, (time.monotonic() + _HISTORY_TTL, tuple(self.ids)))

    def open(self, account, body_bytes, timeout):
        response = open_task(account, body_bytes, timeout=timeout)
        # Bind the exact set sent upstream to this response, including an empty
        # tool_choice. SlottedResponse forwards attributes for the other APIs.
        response.agent_v3_turn = self
        self.account = account
        self.task_id = None
        self.finished = False
        self.saw_visible = False
        self._interrupt_sent = False
        body_factory = self.retry_4011_body
        if callable(body_factory):
            def _open_retry_4011():
                raw = body_factory()
                fresh = open_task(account, raw, timeout=timeout)
                fresh.agent_v3_turn = self
                return fresh
            self._retry_4011_open = _open_retry_4011
        else:
            self._retry_4011_open = None
        if self.full_body:
            full_body, self.full_body = self.full_body, None

            def retry():
                raw = json.dumps(full_body(), ensure_ascii=False).encode("utf-8")
                return open_task(account, raw, timeout=timeout)

            self.retry = retry
        return response

    def interrupt_if_unfinished(self):
        """Free the upstream task if this response is abandoned before completion."""
        if (self.finished or self._interrupt_sent or not self.task_id
                or self.account is None):
            return False
        self._interrupt_sent = True
        try:
            return bool(interrupt_task(self.account, self.task_id))
        except Exception:                              # noqa: BLE001
            return False


def _render_variables(uid, device_id, model_key, prompt, system_prompt, now=None):
    now = now or datetime.datetime.now()
    weekday = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
               "Saturday", "Sunday"][now.weekday()]
    variables = {
        "agent_name": "Agent",
        "agent_type": "solo_agent",
        "is_solo_mode": True,
        "is_in_chat_mode": False,
        "is_in_plan_v2": True,
        "finish_tool_name": "finish",
        "response_can_be_text": True,
        "native_function_call": True,
        "is_auto_mode": False,
        "powered_by": model_key,
        "date": now.strftime("%Y-%m-%d"),
        # Keep the rendered system prompt byte-stable across turns within a
        # day.  A per-second current_time sits before the long transcript and
        # invalidates automatic prefix caching on every single request.
        "current_time": now.strftime("%Y%m%d") + " 00:00:00, " + weekday,
        "user_timezone": "Asia/Shanghai",
        "workspace_folder": "",
        "workspace_folders": "",
        "workspace_rule": "",
        "global_rule": "",
        "left_turns": None,
        "enable_multi_agent_reader": False,
        "sub_agents": None,
        "parent_agent_instruction": None,
        "user_auto_run_prompt": None,
        "custom_agent_prompt": system_prompt or None,
        "system_type": "Windows",
        "locale": "zh-cn",
        "language_settings": "zh-cn",
        "environment_context": "",
        "os_version": "Windows 11 Pro",
        "available_commands": None,
        "actived_environments": "",
        "supported_environments": "",
        "init_env_enabled": "true",
        "has_terminal_info": True,
        "max_terminals_count": 5,
        "available_terminals_count": 0,
        "available_terminals": "<available_terminal>\nNo available terminals. Running command will automatically create a new terminal.\n</available_terminal>",
        "terminal_shell_type": "powershell7+",
        "memory_info": None,
        "project_chat_memory_folder": "",
        "chat_memory_folder": "",
        "project_id_for_chat_memory": "",
        "enable_chat_memory_with_history": False,
        "enable_todo_list": True,
        "empty_todo_list": True,
        "current_filename": "",
        "brand": "Trae",
        "hash_workspace": False,
        "hash_code": 0,
        "hash_file": 0,
        "hash_folder": 0,
        "is_command": False,
        "identifier": "",
        "is_inline_chat": False,
        "badge_clickable": True,
        "workspace_path": "",
        "file_path": None,
        "is_workspace_folder_changed": False,
        "is_worktree": False,
        "home_dir": "",
        "unique_user_id": device_id or uid,
        "workspace_id": "",
        "user_data_dir": "",
        "skills_dir": None,
        "vm_session_base_dir": None,
        "work_dir": None,
        "upload_dir": None,
        "design_libraries_dir": None,
        "enable_terminal_tool": None,
        "enable_plan_mode": None,
        "language": "",
        "raw_input": prompt,
        "input": prompt,
        "doc_type": "",
        "sandbox_mode_enabled": "true",
        "sandbox_filesystem_config": "",
        "sandbox_network_config": None,
        "ralph_loop_context": None,
        "is_scheduled_task": None,
    }
    return variables


def build_task_body(account, payload, model_key, *, effort=None, uploader=None,
                    now=None, session_scope="", explicit_session=None,
                    conversation_id=None, turn=None):
    """Build the create_agent_task JSON body for a chat payload.

    Uploads only current-turn images, with the same account, through uploader
    (default upload_image).  Returns the body dict; raises AgentV3Error on an
    unrepresentable request and RuntimeError if a required upload fails.
    """
    a = _as_map(account)
    token = _account_token(a)
    uid, device_id, _ = _device_identity(a)
    if not isinstance(payload, dict):
        raise AgentV3Error("payload must be an object")
    if uploader is None:
        uploader = lambda acc, data, mime: upload_image(acc, data, mime)
    messages = payload.get("messages")
    conv_id = conversation_id or derive_conversation_id(
        messages, explicit_session=explicit_session, scope=session_scope)
    tool_servers, tool_names, selected = _tool_specs(payload)
    if turn is not None:
        turn.allowed = set(selected)
    if turn is not None and uid and tool_servers and isinstance(messages, list):
        messages = turn.prepare(messages, uid, session_scope, conv_id, model_key, tool_servers)
        if turn.ids:
            # Only a pure tool-result suffix can match, so no image is uploaded
            # twice if the provider no longer has the referenced history.
            turn.full_body = lambda: build_task_body(
                account, payload, model_key, effort=effort, uploader=uploader,
                now=now, conversation_id=conv_id)
    prompt, images, system_prompt = flatten_messages(messages)
    image_ids = []
    for image in images:
        image_id = uploader(account, image["data"], image["mime"])
        if not isinstance(image_id, str) or not image_id.strip():
            raise RuntimeError("image upload returned an empty image_id")
        image_ids.append(image_id.strip())
    # user_input text + only this turn's images; older images are text-only.
    user_messages = [{"type": "text", "text_content": prompt}]
    query_items = [{"type": "text", "data": {"content": prompt}}]
    for image_id in image_ids:
        user_messages.append({"type": "image", "image_id": image_id})
        query_items.append({"type": "image", "data": {"image_id": image_id}})
    query = json.dumps(query_items, ensure_ascii=False)
    system_prompt = system_prompt or ""
    raw_rules = []
    if system_prompt:
        raw_rules.append({"file_path": "SYSTEM_INSTRUCTIONS.md",
                          "content": system_prompt,
                          "rule_type": "always_apply"})
    # Reuse one conversation_id for the same conversation (and API key/scope):
    # Trae groups usage and provider prefix caches per conversation.  session_id
    # stays fresh per task turn, matching the official client.
    variables = _render_variables(uid, device_id, model_key, prompt,
                                  system_prompt, now=now)
    body = {
        "agent_id": None,
        "tunnel_id": None,
        "is_custom_model": False,
        "provider": "",
        "conversation_id": conv_id,
        "session_id": uuid.uuid4().hex[:24],
        "user_id": uid,
        "device_id": device_id,
        "ide_version": _client_version(),
        "plugin_channel": "stable_cn",
        "agent_type": "solo_agent",
        "function": "solo_agent",
        "config_name": model_key,
        "model_name": model_key,
        "config_source": 1,
        "agent_version": "v3",
        "mode_type": 2,
        "is_solo_mode": True,
        "session_type": "side_chat",
        "permission_profile_id": "auto_approval",
        "extra": {"auth_token": token, "user_scope": "marscode"},
        # The current clients put the structured parts in user_input.query;
        # older builds read a top-level query string.  Keep both copies.
        "query": query,
        "user_input": {
            "id": uuid.uuid4().hex[:24],
            "messages": user_messages,
            "query": query,
        },
        "history_id_list": list(turn.ids) if turn else [],
        "missing_history": None,
        # Trae CN 2026-12-26 起要求 available_tool_list >= 10 项（官方 3.4.44
        # 客户端带 113 个内置工具）。空数组会 403 4011 access_rejected [U002]。
        # 真实工具仍走 mcp_tool_list / mcp_tool_name；这里补占位槽满足准入门槛。
        # 见 misakano7545/traework2api-panel#44。
        "available_tool_list": ["__trae_client_tool_slot_%d" % _i
                                 for _i in range(16)],
        "mcp_tool_list": tool_servers,
        "mcp_tool_name": tool_names,
        "render_context": {
            "variables": json.dumps(variables, ensure_ascii=False),
            "references": {},
        },
        "request_seq": 1,
        "queue_id": None,
        "custom_agent_list": [],
        "custom_subagent_info": {},
        "extra_config": {
            "disable_parallel_agent": True,
            "enable_todo_list": True,
            "enable_core_memory": False,
            "enable_ask_user_question_tool_user_config": True,
            "enable_init_command_user_config": False,
            "enable_chat_memory_user_config": False,
            "enable_cloud_memory_client_config": False,
            "disable_exit_plan_mode_tool": True,
            "visible_session_ids": None,
            "hooks_configured": False,
        },
        "skill_list": [],
        "skill_list_changed": False,
        "access_type": 0,
        "is_remote_req": False,
        "mcp_folder_base_path": "",
        "enable_decouple_model_extra_config": True,
        "history_message_limit": _HISTORY_LIMIT,
        "raw_rules": raw_rules,
    }
    if effort:
        body["reasoning_effort_level"] = str(effort)
    return body


def open_task(account, body_bytes, *, timeout=180, origin=None, opener=None,
              **encrypt_kwargs):
    """Encrypt and POST the task; returns the HTTP response object (SSE)."""
    enc = encrypt_payload(body_bytes, **encrypt_kwargs)
    headers = build_headers(account, enc["request_pin"], enc["requested_at"])
    url = _origin(account, origin) + TASK_PATH
    req = urllib.request.Request(url, data=enc["body"].encode("ascii"),
                                 headers=headers, method="POST")
    return (opener or _urlopen)(req, timeout=timeout)


def interrupt_task(account, task_id, *, timeout=None, opener=None, origin=None):
    """Best-effort POST /api/agent/v3/interrupt for a task created by turn.open.

    The official client sends {"task_id": <task_created.task_id>} to this
    endpoint when the user stops a turn.  Calling it on client disconnect frees
    the upstream task instead of leaving it running (and occupying account
    concurrency) after this process stopped reading its stream.
    """
    tid = str(task_id or "").strip()
    if not tid:
        return False
    if timeout is None:
        try:
            timeout = float(os.environ.get("TRAE_AGENT_V3_INTERRUPT_TIMEOUT") or 3)
        except (TypeError, ValueError):
            timeout = 3.0
    base = _origin(account, origin)
    headers = build_headers(account, accept="application/json", json_body=True)
    data = json.dumps({"task_id": tid}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(base + INTERRUPT_PATH, data=data, headers=headers, method="POST")
    with (opener or _urlopen)(req, timeout=max(0.5, timeout)) as resp:
        try:
            raw = resp.read(4096)
        except Exception:                              # noqa: BLE001
            raw = b""
    if not raw:
        return True
    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
    except Exception:                                  # noqa: BLE001
        return True
    code = parsed.get("code") if isinstance(parsed, dict) else None
    if code not in (None, 0, "0", "200"):
        raise AgentV3RemoteError(code, str(parsed.get("message") or "")[:200])
    return True


# ---------------------------------------------------------------------------
# SSE parsing
# ---------------------------------------------------------------------------
def iter_events(resp):
    """Yield (event_name, data_obj_or_text) from a Trae agent-v3 SSE stream."""
    event = None
    data_lines = []
    saw_event = False

    def emit():
        nonlocal event, data_lines
        if event is None and not data_lines:
            return None
        name = event or ""
        raw = "\n".join(data_lines)
        event, data_lines = None, []
        try:
            data = json.loads(raw) if raw.strip() else {}
        except Exception:                              # noqa: BLE001
            data = raw
        return name, data

    for raw_line in resp:
        line = raw_line.decode("utf-8", "replace") if isinstance(raw_line, (bytes, bytearray)) else str(raw_line)
        line = line.rstrip("\r\n")
        if line == "":
            item = emit()
            if item is not None:
                yield item
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            saw_event = True
            event = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
        else:
            # Tolerate a raw JSON body (HTTP 200 error pages).
            if not saw_event and not data_lines and line.strip().startswith("{"):
                data_lines.append(line.strip())
    item = emit()
    if item is not None:
        yield item


def error_fields(data):
    """Read the business code and message from a flat or nested Trae error."""
    error = data.get("error")
    nested = error if isinstance(error, dict) else {}
    code = data.get("code")
    if code in (None, ""):
        code = nested.get("code")
    message = (data.get("message") or data.get("msg") or nested.get("message")
               or nested.get("msg") or (error if isinstance(error, str) else ""))
    return code, message


def is_u002(code, message):
    """4011 also covers explicit access denials, which must never be replayed."""
    return (str(code) == "4011" and isinstance(message, str)
            and bool(re.match(r"\s*access_rejected\s*\[U002\](?:\s|$)", message, re.I)))


def _open_turn_retry(opener, *, history=False):
    """Preserve explicit denials on either retry, before HTTPError becomes a transport error."""
    try:
        return opener()
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            with exc:
                raw = exc.read(64 * 1024)
            obj = json.loads(raw.decode("utf-8", "replace"))
        except (OSError, ValueError, http.client.HTTPException):
            obj = {}
        code, message = error_fields(obj if isinstance(obj, dict) else {})
        if history and not is_u002(code, message):
            raise  # Preserve the history retry's handling of other HTTP failures.
        if code in (None, 0, "0"):
            code = exc.code
        message = message or raw[:200].decode("utf-8", "replace")
        raise AgentV3RemoteError(code, str(message)[:300]) from exc


def _turn_events(resp, turn):
    """Retry an expired provider history (4000105) or stuck conversation (4011) once.

    Explicit U002 denials stop immediately on the original stream and both retries.
    Both retries happen strictly before any model delta reaches the caller:
    - 4000105 (history invalid): falls back to the full transcript.
    - 4011 before any client-visible delta: calls /api/agent/v3/interrupt for
      this task's task_id (so the old task does not keep occupying the account),
      then asks turn._retry_4011_open() (a fresh conversation_id) once.
      A second 4011 (or any 4011 after output started) is yielded to the caller
      unchanged so upstream rate limits are surfaced instead of amplified.
    """
    for event, data in iter_events(resp):
        code = None
        if event in ("error", "") and isinstance(data, dict):
            wire_code, message = error_fields(data)
            if is_u002(wire_code, message):
                raise AgentV3RemoteError(wire_code, message)
            code = str(wire_code)
        if turn and turn.retry:
            if code == "4000105":
                retry, turn.retry = turn.retry, None
                turn.ids.clear()
                with closing(_open_turn_retry(retry, history=True)) as fresh:
                    # Check the replacement stream for U002 without enabling another retry.
                    yield from _turn_events(fresh, turn=None)
                return
            if event in ("history", "thought", "tool_call", "message", "output",
                         "token_usage", "turn_completion", "done", "chat_done"):
                turn.retry = None
        if turn and isinstance(data, dict) and event == "task_created":
            tid = data.get("task_id")
            if isinstance(tid, str) and tid.strip():
                turn.task_id = tid.strip()
        if (turn and code == "4011" and not turn.saw_visible
                and not turn._4011_retried and callable(turn._retry_4011_open)):
            turn._4011_retried = True
            old_tid, turn.task_id = turn.task_id, None
            turn._interrupt_sent = False
            if old_tid:
                try:
                    interrupt_task(turn.account, old_tid)
                except Exception:                      # noqa: BLE001
                    pass
            turn.ids.clear()
            turn.prefix = None
            turn.next_role = "user"
            turn.last_calls = []
            turn.pending = set()
            turn.finished = False
            # The caller owns the original response. This retry owns its stream.
            with closing(_open_turn_retry(turn._retry_4011_open)) as fresh:
                yield from _turn_events(fresh, turn)
            return
        yield event, data


def _history_step(data):
    """Read only the protocol markers, never infer a step from generated prose."""
    try:
        history = data["history_data"]
        if isinstance(history, str):
            history = json.loads(history)
        messages = history["messages"]
        if isinstance(messages, str):
            messages = json.loads(messages)
        message, = messages["raw_messages"]
        calls = message.get("tool_calls") or []
        if not isinstance(calls, list) or not all(isinstance(c, dict) for c in calls):
            raise ValueError
        return history.get("history_id"), message
    except (KeyError, TypeError, ValueError, AttributeError):
        return None, {}


def _visible_events(resp, turn, has_tools):
    """Separate Trae's discovery step from the assistant's client-facing turn.

    ToolSearch and dispatch share an agent_run_id. Their identifying history
    arrives *after* the thought deltas. Hold just a short preamble when the
    provider emits step history. Long answers resume incremental delivery.
    """
    pending = []
    hold = False
    chars = visible = 0
    for event, data in _turn_events(resp, turn):
        if has_tools and isinstance(data, dict) and data.get("parent_agent_run_id"):
            if turn:
                turn.prefix = None
            if event in ("history", "thought", "tool_call", "message", "output"):
                continue
        if has_tools and event == "history":
            history_id, message = _history_step(data)
            if turn:
                turn.observe(history_id, message)
            role = message.get("role")
            calls = message.get("tool_calls") or []
            names = [c["function_call"].get("name") if isinstance(c.get("function_call"), dict)
                     else None for c in calls]
            if role == "assistant" and names and all(n == "ToolSearch" for n in names):
                pending.clear()
            elif role == "assistant" and "DeferExecuteTool" in names:
                # Keep client-facing progress, not the dispatcher's reasoning.
                pending = [("thought", {"thought": item.get("thought")})
                           for _, item in pending if item.get("thought")]
            yield from pending
            pending.clear()
            hold = role in ("user", "tool")
            chars = visible = 0
            continue
        if hold and event == "thought" and isinstance(data, dict):
            if not pending:
                started = time.monotonic()
            pending.append((event, data))
            visible += len(str(data.get("thought") or ""))
            chars += len(str(data.get("reasoning_content") or ""))
            if (visible < 160 and chars < 4096 and len(pending) < 1024
                    and time.monotonic() - started < 2):
                continue
            yield from pending
            pending.clear()
            hold = False
            continue
        if event in ("output", "message", "turn_completion", "done", "chat_done"):
            yield from pending
            pending.clear()
            hold = False
        yield event, data


def _merge_tool_args(fragments):
    """Merge create_agent_task tool_call argument fragments into a JSON object.

    Trae streams either cumulative snapshots or per-key deltas.  Strings are
    cumulative-or-appended per key; non-string values take the last raw value.
    """
    acc = {}
    order = []
    for fragment in fragments:
        if isinstance(fragment, dict):
            obj = fragment
        else:
            try:
                obj = json.loads(str(fragment))
            except Exception:                          # noqa: BLE001
                continue
        if not isinstance(obj, dict):
            continue
        for key, val in obj.items():
            if key not in acc:
                acc[key] = {"s": "", "raw": None, "str": False}
                order.append(key)
            slot = acc[key]
            if isinstance(val, str):
                if val == "":
                    continue
                slot["str"] = True
                cur = slot["s"]
                if cur and val.startswith(cur):
                    slot["s"] = val
                else:
                    slot["s"] += val
            else:
                slot["raw"] = val
    if not order:
        # Last valid JSON fragment wins when nothing parsed as an object.
        for fragment in reversed(fragments):
            try:
                parsed = json.loads(str(fragment))
            except Exception:                          # noqa: BLE001
                continue
            if isinstance(parsed, dict):
                return parsed
        return {}
    out = {}
    for key in order:
        slot = acc[key]
        if slot["str"]:
            out[key] = slot["s"]
        elif slot["raw"] is not None:
            out[key] = slot["raw"]
    return out


def _unwrap_tool_call(tool_name, args_obj, allowed_names=None):
    """run_mcp{"server_name","tool_name","args"} -> (real_name, real_args)."""
    name = str(tool_name or "").strip()
    if name == "run_mcp" and isinstance(args_obj, dict):
        if args_obj.get("server_name") not in (None, "", "client"):
            return None, {}
        inner = args_obj.get("tool_name") or args_obj.get("name")
        if inner:
            inner_name = str(inner).strip()
            if allowed_names and inner_name not in allowed_names:
                # Older tasks used client_<name> for every tool. An exact
                # declaration always wins over that legacy interpretation.
                for reserved in _DISPATCH_TOOLS.intersection(allowed_names):
                    if inner_name == _tool_label(reserved, allowed_names):
                        inner_name = reserved
                        break
                else:
                    if inner_name.startswith("client_"):
                        inner_name = inner_name[7:]
            args = args_obj.get("args")
            if args is None:
                args = args_obj.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:                      # noqa: BLE001
                    args = {"arguments": args}
            if not isinstance(args, dict):
                args = {}
            return inner_name, args
    if name in _DISPATCH_TOOLS:
        return None, {}
    return name, args_obj if isinstance(args_obj, dict) else {}


def iter_deltas(resp, allowed_names=None):
    """Yield (delta, finish_reason, usage) from a create_agent_task SSE stream.

    delta keys mirror the SOLO generator: content / reasoning_content / tool_calls.
    Only advertise calls to tools offered by the client for this request.

    If the consumer stops early (client disconnect, error, cancellation) while
    the upstream task has not finished, POST /api/agent/v3/interrupt for the
    task_id so the account is not left occupied by an abandoned task.
    """
    turn = getattr(resp, "agent_v3_turn", None)
    try:
        yield from _iter_deltas_core(resp, allowed_names=allowed_names)
    finally:
        if turn is not None:
            try:
                turn.interrupt_if_unfinished()
            except Exception:                          # noqa: BLE001
                pass


def _iter_deltas_core(resp, allowed_names=None):
    turn = getattr(resp, "agent_v3_turn", None)
    allowed = turn.allowed if turn else set(allowed_names or ())
    progress = []
    has_text = False
    tool_slots = {}   # toolcall_id -> {id, agent_run_id, name, fragments}
    tool_order = []
    usage = None
    finish_reason = None
    saw_turn_completion = False
    task_completion = None
    first_event = True
    for event, data in _visible_events(resp, turn, bool(allowed)):
        if first_event:
            first_event = False
            if not event and isinstance(data, str) and data.lstrip().startswith("{"):
                try:
                    data = json.loads(data)
                except Exception:                      # noqa: BLE001
                    pass
            if not event and isinstance(data, dict) and (data.get("code") is not None
                                                         or data.get("error") is not None):
                code = data.get("code")
                message = data.get("message") or data.get("msg") or ""
                if isinstance(data.get("error"), dict):
                    code = code or data["error"].get("code")
                    message = message or data["error"].get("message") or ""
                raise AgentV3RemoteError(code, message)
        if not isinstance(data, dict):
            if event == "error":
                raise AgentV3RemoteError(None, str(data))
            continue
        if event == "error":
            code = data.get("code")
            message = data.get("message") or data.get("msg") or ""
            if isinstance(data.get("error"), dict):
                code = data.get("code", data["error"].get("code"))
                message = data.get("message") or data["error"].get("message") or ""
            raise AgentV3RemoteError(code, message)
        if event == "thought":
            reasoning = data.get("reasoning_content")
            thought = data.get("thought")
            delta = {}
            if isinstance(reasoning, str) and reasoning:
                delta["reasoning_content"] = reasoning
            if isinstance(thought, str) and thought:
                delta["content"] = thought
                if turn and turn.prefix:
                    progress.append(thought)
                has_text = True
            if delta:
                if turn:
                    turn.saw_visible = True
                yield delta, None, None
            continue
        if event in ("output", "message"):
            delta = {}
            reasoning = data.get("reasoning_content")
            text = data.get("response") or data.get("content")
            if isinstance(reasoning, str) and reasoning:
                delta["reasoning_content"] = reasoning
            if isinstance(text, str) and text:
                delta["content"] = text
                if turn and turn.prefix:
                    progress.append(text)
                has_text = True
            if delta:
                if turn:
                    turn.saw_visible = True
                yield delta, None, None
            continue
        if event == "tool_call":
            tcid = str(data.get("toolcall_id") or data.get("tool_call_id")
                       or data.get("toolCallId") or "").strip()
            name = str(data.get("tool_name") or data.get("name") or "").strip()
            agent_run_id = str(data.get("agent_run_id") or "")
            if not tcid and not name:
                continue
            slot_key = tcid or ("name:" + name)
            slot = tool_slots.get(slot_key)
            if slot is None:
                slot = {"id": tcid or ("call_" + uuid.uuid4().hex[:24]),
                        "name": name, "agent_run_id": agent_run_id,
                        "fragments": [], "local": True}
                tool_slots[slot_key] = slot
                tool_order.append(slot_key)
            if data.get("require_local_execution") is False:
                slot["local"] = False
            if name:
                slot["name"] = name
            if agent_run_id:
                slot["agent_run_id"] = agent_run_id
            args = data.get("arguments")
            if args is not None and args != "":
                if isinstance(args, (dict, list)):
                    slot["fragments"].append(args)
                else:
                    slot["fragments"].append(str(args))
            elif data.get("args") is not None:
                slot["fragments"].append(data["args"])
            continue
        if event == "token_usage":
            # The task endpoint can report cache hits under several aliases
            # (cache_read_input_tokens / prompt_cache_hit_tokens / cached_tokens
            # and nested prompt_tokens_details).  Keep every prompt-side field
            # and merge multiple token_usage frames instead of overwriting.
            src = data.get("usage") if isinstance(data.get("usage"), dict) else data
            numeric_keys = ("prompt_tokens", "completion_tokens", "total_tokens",
                            "reasoning_tokens", "cache_creation_input_tokens",
                            "cache_read_input_tokens", "cached_tokens",
                            "prompt_cache_hit_tokens", "prompt_cache_miss_tokens")
            incoming = {}
            bad = False
            for key in numeric_keys:
                if src.get(key) is None:
                    continue
                if isinstance(src.get(key), bool):
                    bad = True
                    break
                try:
                    value = int(src.get(key))
                except (TypeError, ValueError):
                    bad = True
                    break
                if value < 0:
                    bad = True
                    break
                incoming[key] = value
            if not bad:
                if "prompt_tokens" not in incoming and src.get("input_tokens") is not None:
                    try:
                        incoming["prompt_tokens"] = max(0, int(src.get("input_tokens") or 0))
                    except (TypeError, ValueError):
                        bad = True
                if "completion_tokens" not in incoming and src.get("output_tokens") is not None:
                    try:
                        incoming["completion_tokens"] = max(0, int(src.get("output_tokens") or 0))
                    except (TypeError, ValueError):
                        bad = True
            if not bad and incoming:
                if usage is None:
                    usage = {}
                for key in ("credits", "credit", "original_credits"):
                    if src.get(key) is not None:
                        try:
                            incoming[key] = int(src.get(key) or 0)
                        except (TypeError, ValueError):
                            incoming[key] = src.get(key)
                if src.get("billable") is not None:
                    incoming["billable"] = bool(src.get("billable"))
                for key in ("prompt_tokens_details", "completion_tokens_details"):
                    if isinstance(src.get(key), dict):
                        incoming[key] = dict(src[key])
                for key, value in incoming.items():
                    if key in ("prompt_tokens_details", "completion_tokens_details") \
                            and isinstance(usage.get(key), dict) and isinstance(value, dict):
                        merged = dict(usage[key])
                        merged.update(value)
                        usage[key] = merged
                    else:
                        usage[key] = value
                if "total_tokens" not in usage:
                    usage["total_tokens"] = (int(usage.get("prompt_tokens") or 0)
                                             + int(usage.get("completion_tokens") or 0))
            continue
        if event == "turn_completion":
            saw_turn_completion = True
            if turn:
                turn.finished = True
            if "task_completion" in data:
                task_completion = bool(data.get("task_completion"))
            reason = data.get("finish_reason") or data.get("stop_reason") or ""
            reason = str(reason or "").strip().lower()
            if reason in ("stop", "end_turn", "tool_use", "tool_calls", "length",
                          "max_tokens", "content_filter"):
                finish_reason = {"end_turn": "stop", "tool_use": "tool_calls",
                                 "max_tokens": "length"}.get(reason, reason)
            continue
        if event in ("done", "chat_done"):
            saw_turn_completion = True
            if turn:
                turn.finished = True
            reason = data.get("finish_reason") or data.get("stop_reason") or ""
            reason = str(reason or "").strip().lower()
            if reason:
                finish_reason = {"end_turn": "stop", "tool_use": "tool_calls",
                                 "max_tokens": "length"}.get(reason, reason)
            continue
        # task_created / model_config / agent_status / context_usage / history /
        # metadata / timing_cost / progress_notice: bookkeeping only.
    calls = []
    for key in tool_order:
        slot = tool_slots[key]
        if not slot["local"]:
            continue
        raw_args = _merge_tool_args(slot["fragments"])
        name, args = _unwrap_tool_call(slot["name"], raw_args, allowed)
        if name not in allowed:
            continue
        calls.append({"index": len(calls), "id": slot["id"] or ("call_" + uuid.uuid4().hex[:24]),
                      "type": "function",
                      "function": {"name": name,
                                   "arguments": json.dumps(args, ensure_ascii=False)}})
    if calls:
        if not saw_turn_completion and finish_reason is None:
            # Some gateways close right after tool_call events; accept when task_completion
            # was explicitly false? No: still require a terminal signal.
            if not saw_turn_completion:
                raise AgentV3EmptyResponse("agent-v3 stream ended before turn_completion")
        if finish_reason in (None, "stop", "tool_calls"):
            finish_reason = "tool_calls"
        elif finish_reason == "length":
            pass
        else:
            finish_reason = "tool_calls"
        if turn:
            turn.saw_visible = True
            turn.finished = True
        if turn and finish_reason == "tool_calls":
            turn.save("".join(progress), calls)
        yield {"tool_calls": calls}, None, None
        yield {}, finish_reason, None
        if usage is not None:
            yield None, None, usage
        return
    if not saw_turn_completion:
        raise AgentV3EmptyResponse("agent-v3 stream ended before turn_completion")
    if not has_text:
        if tool_order:
            raise AgentV3EmptyResponse("agent-v3 returned no allowed tool calls or visible content")
        if task_completion is False:
            raise AgentV3EmptyResponse("agent-v3 turn ended with task_completion=false and no content")
        raise AgentV3EmptyResponse("agent-v3 returned empty content")
    if finish_reason in (None, "tool_calls"):
        finish_reason = "stop"
    yield {}, finish_reason, None
    if usage is not None:
        yield None, None, usage


def collect_chat(resp, allowed_names=None):
    """Consume the SSE stream into a chat result dict (non-stream callers)."""
    text, reasoning, calls, usage, finish = [], [], [], {}, "stop"
    try:
        for delta, reason, counts in iter_deltas(resp, allowed_names=allowed_names):
            if delta:
                if "content" in delta:
                    text.append(delta["content"])
                if "reasoning_content" in delta:
                    reasoning.append(delta["reasoning_content"])
                if "tool_calls" in delta:
                    calls = delta["tool_calls"]
            if counts is not None:
                usage = counts
            if reason:
                finish = reason
    finally:
        try:
            resp.close()
        except Exception:                              # noqa: BLE001
            pass
    return {"content": "".join(text), "reasoning": "".join(reasoning),
            "tool_calls": calls, "finish_reason": finish, "usage": usage}
