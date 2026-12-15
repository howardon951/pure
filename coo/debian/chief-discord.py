#!/usr/bin/env python3
"""Suckless, zero-dependency two-way Discord bridge for #chief <-> tmux assistant:1.1.

Pure Python stdlib (RFC 6455 TLS WebSocket + Discord REST API v10).
Never prints or logs bot tokens or webhook URLs.
"""

import base64
import hashlib
import json
import mimetypes
import os
import random
import re
import select
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

HOME = os.path.expanduser("~")
DEFAULT_WEBHOOK_FILE = os.path.join(HOME, ".config", "hermes", "chief-discord-webhook")
DEFAULT_META_FILE = os.path.join(HOME, ".config", "hermes", "chief-discord.meta")
DEFAULT_ENV_FILE = os.path.join(HOME, ".config", "hermes", "chief-discord.env")
DEFAULT_DATA_DIR = os.path.join(HOME, ".local", "share", "chief-discord")
DEFAULT_TMUX_ENGINE = os.path.join(HOME, ".config", "debian", "tmux-ai-engine.py")
DEFAULT_TARGET = "assistant:1.1"
DEFAULT_SERVICE_NAME = "chief-discord.service"

DISCORD_API = "https://discord.com/api/v10"
DISCORD_USER_AGENT = "DiscordBot (https://github.com/ssyuand/pure, 1.0)"
# GUILDS (1<<0) | GUILD_MESSAGES (1<<9) | MESSAGE_CONTENT (1<<15) = 33281
GATEWAY_INTENTS = (1 << 0) | (1 << 9) | (1 << 15)
MAX_CHUNK_CHARS = 1900
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # 20 MiB

ALLOWED_IMG_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff", ".tif", ".heic", ".avif",
}
CONTENT_TYPE_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/heic": ".heic",
    "image/avif": ".avif",
}

_SENSITIVE_VALUES = []


def register_secret(val):
    s = (val or "").strip()
    if s and len(s) >= 8 and s not in _SENSITIVE_VALUES:
        _SENSITIVE_VALUES.append(s)


def redact_secrets(text):
    out = str(text or "")
    for sec in _SENSITIVE_VALUES:
        if sec in out:
            out = out.replace(sec, "[REDACTED]")
    out = re.sub(r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\S+", "[REDACTED_WEBHOOK]", out)
    out = re.sub(r"Bot\s+[A-Za-z0-9._-]{20,}", "Bot [REDACTED]", out)
    return out


def log_info(msg):
    ts = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    sys.stderr.write(f"[{ts}] [chief-discord] {redact_secrets(msg)}\n")
    sys.stderr.flush()


def parse_kv_file(path):
    data = {}
    if not path or not os.path.isfile(path):
        return data
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                ln = raw.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                k = k.strip()
                v = v.strip()
                if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
                    v = v[1:-1]
                if k:
                    data[k] = v
    except OSError:
        pass
    return data


def atomic_write_private(path, content_bytes, mode=0o600):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{random.randint(1000, 9999)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.fchmod(fd, mode)
        os.write(fd, content_bytes)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def load_config(data_dir=None, meta_file=None, env_file=None, webhook_file=None):
    m_path = meta_file or os.environ.get("CHIEF_DISCORD_META", DEFAULT_META_FILE)
    e_path = env_file or os.environ.get("CHIEF_DISCORD_ENV", DEFAULT_ENV_FILE)
    w_path = webhook_file or os.environ.get("CHIEF_DISCORD_WEBHOOK_FILE", DEFAULT_WEBHOOK_FILE)
    d_dir = data_dir or os.environ.get("CHIEF_DISCORD_DATA_DIR", DEFAULT_DATA_DIR)

    merged = {}
    merged.update(parse_kv_file(m_path))
    merged.update(parse_kv_file(e_path))
    for k in (
        "DISCORD_BOT_TOKEN",
        "DISCORD_CHANNEL_ID",
        "DISCORD_GUILD_ID",
        "DISCORD_ALLOWED_USER_IDS",
        "CHIEF_DISCORD_TARGET",
    ):
        if os.environ.get(k):
            merged[k] = os.environ[k].strip()

    token = merged.get("DISCORD_BOT_TOKEN", "").strip()
    if token:
        register_secret(token)

    webhook_url = ""
    if os.path.isfile(w_path):
        try:
            webhook_url = open(w_path, "r", encoding="utf-8").read().strip()
            if webhook_url:
                register_secret(webhook_url)
        except OSError:
            webhook_url = ""

    allowed_raw = merged.get("DISCORD_ALLOWED_USER_IDS", "").strip()
    allowed_ids = {x.strip() for x in re.split(r"[,\s]+", allowed_raw) if x.strip()}

    return {
        "token": token,
        "channel_id": merged.get("DISCORD_CHANNEL_ID", "").strip(),
        "guild_id": merged.get("DISCORD_GUILD_ID", "").strip(),
        "allowed_user_ids": allowed_ids,
        "webhook_url": webhook_url,
        "webhook_file": w_path,
        "meta_file": m_path,
        "env_file": e_path,
        "data_dir": d_dir,
        "media_dir": os.path.join(d_dir, "media"),
        "history_file": os.path.join(d_dir, "history.jsonl"),
        "target": merged.get("CHIEF_DISCORD_TARGET", DEFAULT_TARGET).strip() or DEFAULT_TARGET,
    }


def ensure_data_dirs(cfg):
    os.makedirs(cfg["data_dir"], mode=0o700, exist_ok=True)
    os.makedirs(cfg["media_dir"], mode=0o700, exist_ok=True)
    try:
        os.chmod(cfg["data_dir"], 0o700)
        os.chmod(cfg["media_dir"], 0o700)
    except OSError:
        pass


# -----------------------------------------------------------------------------
# Chunking & Attachment Safety
# -----------------------------------------------------------------------------
def split_message_chunks(text, limit=MAX_CHUNK_CHARS):
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks = []
    rest = text
    while rest:
        if len(rest) <= limit:
            chunks.append(rest)
            break
        window = rest[:limit]
        cut = window.rfind("\n\n")
        if cut < limit // 3:
            cut = window.rfind("\n")
        if cut < limit // 3:
            cut = window.rfind(" ")
        if cut <= 0:
            cut = limit
        chunk = rest[:cut].rstrip()
        if not chunk:
            chunk = rest[:limit]
            cut = limit
        chunks.append(chunk)
        rest = rest[cut:].lstrip("\n")
    return chunks


def validate_and_build_media_path(att, msg_id, idx, media_dir):
    """Validate an attachment dict strictly.

    Returns (ok: bool, dest_path_or_reason: str).
    Rejects path traversal, non-images, and oversized (>20MB) attachments.
    """
    if not isinstance(att, dict):
        return False, "invalid attachment object"

    raw_name = str(att.get("filename") or "")
    if not raw_name:
        return False, "empty filename"
    if "\x00" in raw_name or "/" in raw_name or "\\" in raw_name or ".." in raw_name:
        return False, f"unsafe filename rejected: {raw_name!r}"

    size = att.get("size")
    if size is not None:
        try:
            size_i = int(size)
        except (TypeError, ValueError):
            return False, "invalid size"
        if size_i < 0 or size_i > MAX_ATTACHMENT_BYTES:
            return False, f"attachment exceeds 20MB cap ({size_i} bytes)"

    ctype = str(att.get("content_type") or "").split(";", 1)[0].strip().lower()
    stem, ext = os.path.splitext(raw_name)
    ext_l = ext.lower()
    is_img = ctype.startswith("image/") or ext_l in ALLOWED_IMG_EXTS
    if not is_img:
        return False, f"non-image attachment ignored ({ctype or ext_l or 'unknown'})"

    if ext_l not in ALLOWED_IMG_EXTS:
        ext_l = CONTENT_TYPE_EXT.get(ctype, ".png")

    safe_msg = re.sub(r"[^0-9A-Za-z_-]", "", str(msg_id or "msg"))[:32] or "msg"
    safe_stem = re.sub(r"[^0-9A-Za-z._-]", "_", stem).strip("._-")[:48] or "image"
    fname = f"{safe_msg}_{int(idx)}_{safe_stem}{ext_l}"

    media_real = os.path.realpath(media_dir)
    dest = os.path.realpath(os.path.join(media_real, fname))
    if not dest.startswith(media_real + os.sep):
        return False, "destination escaped media_dir"
    return True, dest


def download_image_attachment(att, msg_id, idx, media_dir, timeout=20):
    ok, dest_or_reason = validate_and_build_media_path(att, msg_id, idx, media_dir)
    if not ok:
        return None, dest_or_reason

    dest = dest_or_reason
    if os.path.isfile(dest) and os.path.getsize(dest) > 0:
        return dest, "cached"

    url = str(att.get("url") or att.get("proxy_url") or "").strip()
    if not url or not url.startswith(("https://", "http://")):
        return None, "missing attachment URL"

    os.makedirs(media_dir, mode=0o700, exist_ok=True)
    tmp = f"{dest}.{os.getpid()}.part"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": DISCORD_USER_AGENT})
        total = 0
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit() and int(cl) > MAX_ATTACHMENT_BYTES:
                return None, f"Content-Length exceeds 20MB cap ({cl})"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.fchmod(fd, 0o600)
                while True:
                    buf = resp.read(65536)
                    if not buf:
                        break
                    total += len(buf)
                    if total > MAX_ATTACHMENT_BYTES:
                        raise ValueError("stream exceeded 20MB cap")
                    os.write(fd, buf)
            finally:
                os.close(fd)
        if total == 0:
            os.unlink(tmp)
            return None, "empty download"
        os.replace(tmp, dest)
        return dest, "downloaded"
    except Exception as exc:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        return None, f"download failed: {redact_secrets(exc)}"


# -----------------------------------------------------------------------------
# History Store (JSONL deduplicated by message ID)
# -----------------------------------------------------------------------------
def _sort_key_record(rec):
    mid = str(rec.get("id") or "")
    if mid.isdigit():
        return (0, int(mid), str(rec.get("ts") or ""))
    return (1, 0, str(rec.get("ts") or ""))


def read_history(history_file):
    records = []
    if not history_file or not os.path.isfile(history_file):
        return records
    try:
        with open(history_file, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                s = ln.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        records.append(obj)
                except json.JSONDecodeError:
                    continue
    except OSError:
        pass
    return records


def merge_history_records(new_records, history_file):
    existing = read_history(history_file)
    by_id = {}
    order_fallback = []

    def _absorb(rec):
        rid = str(rec.get("id") or "").strip()
        if not rid:
            order_fallback.append(rec)
            return
        if rid in by_id:
            prev = by_id[rid]
            merged = dict(prev)
            merged.update({k: v for k, v in rec.items() if v not in (None, "", [])})
            imgs = []
            for p in list(prev.get("images") or []) + list(rec.get("images") or []):
                if p and p not in imgs:
                    imgs.append(p)
            merged["images"] = imgs
            by_id[rid] = merged
        else:
            by_id[rid] = dict(rec)

    for r in existing:
        _absorb(r)
    for r in new_records:
        _absorb(r)

    all_recs = sorted(by_id.values(), key=_sort_key_record) + order_fallback
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in all_recs).encode("utf-8")
    atomic_write_private(history_file, payload, mode=0o600)
    return len(all_recs)


def normalize_discord_message(msg, media_dir, source="gateway", download_media=True):
    mid = str(msg.get("id") or "").strip()
    author = msg.get("author") or {}
    author_name = (
        author.get("global_name")
        or author.get("username")
        or msg.get("author_name")
        or "unknown"
    )
    author_id = str(author.get("id") or "")
    is_bot = bool(author.get("bot"))
    is_webhook = bool(msg.get("webhook_id"))
    ts = str(msg.get("timestamp") or datetime.now().astimezone().isoformat(timespec="seconds"))
    content = str(msg.get("content") or "")
    ch_id = str(msg.get("channel_id") or "")

    images = []
    rejected = []
    for idx, att in enumerate(msg.get("attachments") or []):
        if download_media:
            path, info = download_image_attachment(att, mid, idx, media_dir)
            if path:
                images.append(path)
            else:
                rejected.append(info)
        else:
            ok, dest_or_reason = validate_and_build_media_path(att, mid, idx, media_dir)
            if ok:
                images.append(dest_or_reason)
            else:
                rejected.append(dest_or_reason)

    record = {
        "id": mid,
        "ts": ts,
        "author": str(author_name),
        "author_id": author_id,
        "is_bot": is_bot,
        "is_webhook": is_webhook,
        "channel_id": ch_id,
        "content": content,
        "images": images,
        "source": source,
    }
    return record, rejected


# -----------------------------------------------------------------------------
# Discord REST API Helpers (Pure stdlib)
# -----------------------------------------------------------------------------
def discord_json_request(method, url, token=None, payload=None, timeout=15):
    headers = {"User-Agent": DISCORD_USER_AGENT}
    if token:
        headers["Authorization"] = f"Bot {token}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw.decode("utf-8")) if raw else {})
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        raise RuntimeError(f"HTTP {e.code}: {redact_secrets(body[:240])}") from None
    except Exception as e:
        raise RuntimeError(f"Request failed: {redact_secrets(e)}") from None


def build_multipart_body(payload_dict, file_paths):
    boundary = f"----ChiefDiscord{os.getpid()}{random.randint(100000, 999999)}"
    parts = []

    pj = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="payload_json"\r\n'
        f"Content-Type: application/json\r\n\r\n".encode("utf-8")
        + pj
        + b"\r\n"
    )

    for idx, fpath in enumerate(file_paths):
        fname = os.path.basename(fpath)
        ctype = mimetypes.guess_type(fname)[0] or "application/octet-stream"
        with open(fpath, "rb") as f:
            fbytes = f.read()
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="files[{idx}]"; filename="{fname}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
            + fbytes
            + b"\r\n"
        )

    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return boundary, b"".join(parts)


def discord_send_request(url, token, content, file_paths=None, timeout=30):
    headers = {"User-Agent": DISCORD_USER_AGENT}
    if token:
        headers["Authorization"] = f"Bot {token}"

    payload = {}
    if content:
        payload["content"] = content

    if file_paths:
        boundary, body = build_multipart_body(payload, file_paths)
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    else:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw.decode("utf-8")) if raw else {})
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        raise RuntimeError(f"HTTP {e.code}: {redact_secrets(err_body[:240])}") from None
    except Exception as e:
        raise RuntimeError(f"Send failed: {redact_secrets(e)}") from None


# -----------------------------------------------------------------------------
# Dynamic Island #chief Chat Preview Toast
# -----------------------------------------------------------------------------
def format_island_preview(direction, text, image_count=0, max_chars=36):
    """Format a safe, compact Dynamic Island chat preview (supports CJK, strips tmux style tags)."""
    prefix = "Discord <- " if direction == "in" else "Discord -> "
    s = re.sub(r"\s+", " ", (text or "").replace("\r", " ").replace("\n", " ")).strip()
    # Strip tmux style blocks (#[...]) and neutralize any unclosed #[ or #{
    s = re.sub(r"#\[[^\]]*\]", "", s)
    s = s.replace("#[", "##[").replace("#{", "##{")
    s = re.sub(r"\s+", " ", s).strip()

    img_n = max(0, int(image_count or 0))
    if not s:
        if img_n == 1:
            return f"{prefix}[img]"
        if img_n > 1:
            return f"{prefix}[img x{img_n}]"
        return ""

    suffix = ""
    if img_n == 1:
        suffix = " +img"
    elif img_n > 1:
        suffix = f" +img x{img_n}"

    budget = max(8, int(max_chars) - len(suffix))
    if len(s) > budget:
        s = s[: max(1, budget - 1)].rstrip() + "…"
    return f"{prefix}{s}{suffix}"


def _island_toast(direction, text, image_count=0, engine_path=DEFAULT_TMUX_ENGINE):
    """Best-effort non-blocking Dynamic Island preview toast (never breaks messaging)."""
    preview = format_island_preview(direction, text, image_count=image_count)
    if not preview or not os.path.isfile(engine_path):
        return False
    try:
        r = subprocess.run(
            [sys.executable, engine_path, "toast", "--tone", "info", preview, "6000"],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        return r.returncode == 0
    except Exception:
        return False


# -----------------------------------------------------------------------------
# Inbound Forwarding & Anti-Loop Guard
# -----------------------------------------------------------------------------
def format_tmux_forward_message(record):
    author = record.get("author") or "syuan"
    text = (record.get("content") or "").replace("\r\n", "\n").strip()
    images = list(record.get("images") or [])
    reply_hint = "(reply in #chief via ~/.config/debian/chief-discord.py send)"

    # Prefer single-line compact format when user text is single-line so tmux send-keys -l
    # avoids unnecessary bracketed-paste multiline mode in agy while preserving full context.
    if "\n" not in text:
        parts = [f"[Discord #chief | {author}] {text}" if text else f"[Discord #chief | {author}] (image attachment)"]
        for p in images:
            parts.append(f"[Attached image: {p}]")
        parts.append(reply_hint)
        return " ".join(parts)

    lines = [f"[Discord #chief | {author}] {text}"]
    for p in images:
        lines.append(f"[Attached image: {p}]")
    lines.append(reply_hint)
    return "\n".join(lines)


def send_to_tmux_pane(target, text, engine_path=DEFAULT_TMUX_ENGINE):
    if os.path.isfile(engine_path):
        r = subprocess.run(
            [sys.executable, engine_path, "send", target, "--stdin"],
            input=text,
            text=True,
            capture_output=True,
            timeout=15,
        )
        return r.returncode == 0, (r.stderr or r.stdout or "").strip()

    # Fallback direct paste/send + C-m submit if engine is unavailable
    if "\n" in text:
        buf_name = f"__chief_discord_{os.getpid()}"
        p1 = subprocess.run(["tmux", "load-buffer", "-b", buf_name, "-"], input=text, text=True, capture_output=True, timeout=5)
        if p1.returncode != 0:
            return False, p1.stderr.strip()
        p2 = subprocess.run(["tmux", "paste-buffer", "-p", "-d", "-b", buf_name, "-t", target], capture_output=True, text=True, timeout=5)
        time.sleep(0.35)
    else:
        p2 = subprocess.run(["tmux", "send-keys", "-t", target, "-l", "--", text], capture_output=True, text=True, timeout=5)
        time.sleep(0.15)
    p3 = subprocess.run(["tmux", "send-keys", "-t", target, "C-m"], capture_output=True, text=True, timeout=5)
    return (p2.returncode == 0 and p3.returncode == 0), (p2.stderr or p3.stderr).strip()


def process_gateway_message(msg, cfg, forward_fn=None, download_media=True, notify_fn=None):
    """Process a Discord MESSAGE_CREATE payload with strict channel filter + anti-loop guard."""
    expected_ch = str(cfg.get("channel_id") or "").strip()
    msg_ch = str(msg.get("channel_id") or "").strip()
    if not expected_ch or msg_ch != expected_ch:
        return {"action": "ignored_channel", "channel_id": msg_ch}

    ensure_data_dirs(cfg)
    record, rejected = normalize_discord_message(
        msg,
        cfg["media_dir"],
        source="gateway",
        download_media=download_media,
    )
    merge_history_records([record], cfg["history_file"])

    # Anti-loop guard: record bot/webhook messages to history, NEVER forward to tmux
    if record["is_bot"] or record["is_webhook"]:
        return {"action": "recorded_only_bot", "record": record, "rejected_attachments": rejected}

    allowed = cfg.get("allowed_user_ids") or set()
    if allowed and record["author_id"] not in allowed:
        return {"action": "recorded_only_unallowed_user", "record": record, "rejected_attachments": rejected}

    if not record["content"].strip() and not record["images"]:
        return {"action": "recorded_only_empty", "record": record, "rejected_attachments": rejected}

    formatted = format_tmux_forward_message(record)
    fn = forward_fn or send_to_tmux_pane
    ok, detail = fn(cfg["target"], formatted)
    if ok:
        if notify_fn is not None:
            notify_fn("in", record["content"], len(record["images"]))
        elif forward_fn is None:
            _island_toast("in", record["content"], len(record["images"]))
    return {
        "action": "forwarded" if ok else "forward_failed",
        "ok": ok,
        "detail": detail,
        "formatted": formatted,
        "record": record,
        "rejected_attachments": rejected,
    }


# -----------------------------------------------------------------------------
# Minimal RFC 6455 TLS WebSocket Client (Zero External Dependencies)
# -----------------------------------------------------------------------------
class SimpleTLSWebSocket:
    OP_CONT = 0x0
    OP_TEXT = 0x1
    OP_BIN = 0x2
    OP_CLOSE = 0x8
    OP_PING = 0x9
    OP_PONG = 0xA

    def __init__(self, url, timeout=15):
        self.url = url
        self.timeout = timeout
        self.sock = None
        self.closed = False
        self.close_code = None

    def connect(self):
        parsed = urllib.parse.urlparse(self.url)
        if parsed.scheme not in ("wss", "ws"):
            raise ValueError(f"Unsupported WebSocket scheme: {parsed.scheme}")
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        raw = socket.create_connection((host, port), timeout=self.timeout)
        if parsed.scheme == "wss":
            ctx = ssl.create_default_context()
            self.sock = ctx.wrap_socket(raw, server_hostname=host)
        else:
            self.sock = raw
        self.sock.settimeout(self.timeout)

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"User-Agent: {DISCORD_USER_AGENT}\r\n\r\n"
        ).encode("ascii")
        self.sock.sendall(req)

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("EOF during WebSocket handshake")
            buf += chunk
            if len(buf) > 32768:
                raise ConnectionError("Oversized handshake response")

        header_raw, extra = buf.split(b"\r\n\r\n", 1)
        self._extra = bytearray(extra)
        lines = header_raw.decode("iso-8859-1").split("\r\n")
        if not lines or "101" not in lines[0]:
            raise ConnectionError(f"WebSocket handshake rejected: {lines[0] if lines else 'empty'}")

        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        hdrs = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        if hdrs.get("sec-websocket-accept") != expected_accept:
            raise ConnectionError("Invalid Sec-WebSocket-Accept header")

    def _recv_exact(self, n):
        out = bytearray()
        if self._extra:
            take = min(n, len(self._extra))
            out.extend(self._extra[:take])
            del self._extra[:take]
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise ConnectionError("WebSocket closed unexpectedly")
            out.extend(chunk)
        return bytes(out)

    def send_frame(self, opcode, payload=b""):
        if self.closed or not self.sock:
            return
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_json(self, obj):
        self.send_frame(self.OP_TEXT, json.dumps(obj, separators=(",", ":")))

    def has_data(self, wait_sec=0.25):
        if self._extra:
            return True
        if not self.sock or self.closed:
            return False
        if hasattr(self.sock, "pending") and self.sock.pending() > 0:
            return True
        r, _, _ = select.select([self.sock], [], [], wait_sec)
        return bool(r)

    def recv_message(self):
        """Read one complete WebSocket text message (handles fragmentation, PING/PONG, CLOSE)."""
        fragments = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else None
            payload = self._recv_exact(length) if length else b""
            if mask_key:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == self.OP_PING:
                self.send_frame(self.OP_PONG, payload)
                continue
            if opcode == self.OP_PONG:
                continue
            if opcode == self.OP_CLOSE:
                self.closed = True
                if len(payload) >= 2:
                    self.close_code = struct.unpack("!H", payload[:2])[0]
                try:
                    self.send_frame(self.OP_CLOSE, payload[:2])
                except Exception:
                    pass
                return None

            fragments.append(payload)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self):
        self.closed = True
        if self.sock:
            try:
                self.send_frame(self.OP_CLOSE, struct.pack("!H", 1000))
            except Exception:
                pass
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None


# -----------------------------------------------------------------------------
# CLI Commands
# -----------------------------------------------------------------------------
def cmd_send(args, cfg):
    files = []
    use_stdin = False
    pos = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--file" and i + 1 < len(args):
            files.append(os.path.abspath(os.path.expanduser(args[i + 1])))
            i += 2
        elif tok.startswith("--file="):
            files.append(os.path.abspath(os.path.expanduser(tok.split("=", 1)[1])))
            i += 1
        elif tok == "--stdin":
            use_stdin = True
            i += 1
        elif tok.startswith("-"):
            print(f"Error: unknown option '{tok}'", file=sys.stderr)
            return 1
        else:
            pos.append(tok)
            i += 1

    text = sys.stdin.read() if use_stdin else " ".join(pos)
    text = text.strip()

    for fp in files:
        if not os.path.isfile(fp):
            print(f"Error: file not found: {fp}", file=sys.stderr)
            return 1
        if os.path.getsize(fp) > MAX_ATTACHMENT_BYTES:
            print(f"Error: file exceeds 20MB limit: {fp}", file=sys.stderr)
            return 1

    if not text and not files:
        print("Error: provide text, --stdin, or --file PATH", file=sys.stderr)
        return 1

    use_bot = bool(cfg["token"] and cfg["channel_id"])
    if use_bot:
        url = f"{DISCORD_API}/channels/{cfg['channel_id']}/messages"
        token = cfg["token"]
    elif cfg["webhook_url"]:
        sep = "&" if "?" in cfg["webhook_url"] else "?"
        url = f"{cfg['webhook_url']}{sep}wait=true"
        token = None
    else:
        print("Error: neither DISCORD_BOT_TOKEN+DISCORD_CHANNEL_ID nor webhook is configured", file=sys.stderr)
        return 1

    chunks = split_message_chunks(text, MAX_CHUNK_CHARS) if text else [""]
    ensure_data_dirs(cfg)
    sent_records = []
    for idx, chunk in enumerate(chunks):
        chunk_files = files if idx == len(chunks) - 1 else []
        _, resp = discord_send_request(url, token, chunk, file_paths=chunk_files)
        if isinstance(resp, dict) and resp.get("id"):
            rec, _ = normalize_discord_message(resp, cfg["media_dir"], source="send", download_media=False)
            if chunk_files:
                rec["images"] = list(chunk_files)
        else:
            rec = {
                "id": f"local_{time.time_ns()}",
                "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                "author": "Chief",
                "author_id": "",
                "is_bot": True,
                "is_webhook": not use_bot,
                "channel_id": cfg["channel_id"],
                "content": chunk,
                "images": list(chunk_files),
                "source": "send",
            }
        sent_records.append(rec)

    merge_history_records(sent_records, cfg["history_file"])
    _island_toast("out", text, len(files))
    print(json.dumps({
        "ok": True,
        "via": "bot" if use_bot else "webhook",
        "chunks": len(sent_records),
        "message_ids": [r["id"] for r in sent_records],
    }, ensure_ascii=False))
    return 0


def cmd_history(args, cfg):
    limit = 20
    as_json = False
    for tok in args:
        if tok == "--json":
            as_json = True
        elif tok.isdigit():
            limit = max(1, min(int(tok), 500))

    records = read_history(cfg["history_file"])
    tail = records[-limit:]
    if as_json:
        print(json.dumps(tail, ensure_ascii=False, indent=2))
        return 0
    if not tail:
        print("(no #chief Discord history recorded yet)")
        return 0

    for r in tail:
        ts = str(r.get("ts") or "")[:19].replace("T", " ")
        role = "webhook" if r.get("is_webhook") else ("bot" if r.get("is_bot") else "human")
        author = r.get("author") or "unknown"
        content = (r.get("content") or "").strip()
        imgs = r.get("images") or []
        line = f"[{ts}] ({role}) {author}: {content}" if content else f"[{ts}] ({role}) {author}:"
        print(line)
        for p in imgs:
            print(f"    [image: {p}]")
    return 0


def cmd_sync(args, cfg):
    limit = 30
    for tok in args:
        if tok.isdigit():
            limit = max(1, min(int(tok), 100))

    if not cfg["token"]:
        print("Error: DISCORD_BOT_TOKEN not configured (run install-token --stdin first)", file=sys.stderr)
        return 1
    if not cfg["channel_id"]:
        print("Error: DISCORD_CHANNEL_ID not configured", file=sys.stderr)
        return 1

    ensure_data_dirs(cfg)
    url = f"{DISCORD_API}/channels/{cfg['channel_id']}/messages?limit={limit}"
    _, msgs = discord_json_request("GET", url, token=cfg["token"], timeout=20)
    if not isinstance(msgs, list):
        print("Error: unexpected Discord API response", file=sys.stderr)
        return 1

    # Discord returns newest-first; normalize oldest-first
    records = []
    downloaded = 0
    rejected = 0
    for msg in reversed(msgs):
        rec, rej = normalize_discord_message(msg, cfg["media_dir"], source="sync", download_media=True)
        records.append(rec)
        downloaded += len(rec["images"])
        rejected += len(rej)

    total = merge_history_records(records, cfg["history_file"])
    print(json.dumps({
        "ok": True,
        "fetched": len(records),
        "images": downloaded,
        "rejected_attachments": rejected,
        "history_total": total,
    }, ensure_ascii=False))
    return 0


def cmd_install_token(args, cfg):
    if "--stdin" not in args:
        print("Error: pass --stdin and pipe token via stdin (never pass tokens on CLI args)", file=sys.stderr)
        return 1

    token = sys.stdin.read().strip()
    if not token or len(token) < 20 or any(c.isspace() for c in token):
        print("Error: invalid bot token format (empty, too short, or contains whitespace)", file=sys.stderr)
        return 1
    register_secret(token)

    if not cfg["channel_id"]:
        print("Error: DISCORD_CHANNEL_ID missing in chief-discord.meta", file=sys.stderr)
        return 1

    try:
        _, me = discord_json_request("GET", f"{DISCORD_API}/users/@me", token=token, timeout=15)
    except Exception as exc:
        print(f"Error: bot token rejected by Discord /users/@me ({redact_secrets(exc)})", file=sys.stderr)
        return 1

    try:
        _, ch = discord_json_request("GET", f"{DISCORD_API}/channels/{cfg['channel_id']}", token=token, timeout=15)
    except Exception as exc:
        print(
            f"Error: bot cannot access #chief channel {cfg['channel_id']} "
            f"(invite bot to server/channel with View Channel + Read Message History + Send Messages; {redact_secrets(exc)})",
            file=sys.stderr,
        )
        return 1

    existing_env = parse_kv_file(cfg["env_file"])
    lines = [
        f"DISCORD_BOT_TOKEN={token}",
        f"DISCORD_CHANNEL_ID={cfg['channel_id']}",
    ]
    if cfg.get("guild_id"):
        lines.append(f"DISCORD_GUILD_ID={cfg['guild_id']}")
    if existing_env.get("DISCORD_ALLOWED_USER_IDS"):
        lines.append(f"DISCORD_ALLOWED_USER_IDS={existing_env['DISCORD_ALLOWED_USER_IDS']}")
    atomic_write_private(cfg["env_file"], ("\n".join(lines) + "\n").encode("utf-8"), mode=0o600)

    cfg["token"] = token
    sync_rc = cmd_sync(["30"], cfg)

    r1 = subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, text=True)
    r2 = subprocess.run(["systemctl", "--user", "enable", "--now", DEFAULT_SERVICE_NAME], capture_output=True, text=True)
    if r1.returncode != 0 or r2.returncode != 0:
        print(f"Error: failed to enable/start {DEFAULT_SERVICE_NAME}: {r1.stderr} {r2.stderr}", file=sys.stderr)
        return 1

    print(json.dumps({
        "ok": True,
        "bot_username": me.get("username"),
        "bot_id": me.get("id"),
        "channel_id": cfg["channel_id"],
        "channel_name": ch.get("name"),
        "env_file": cfg["env_file"],
        "sync_rc": sync_rc,
        "service": "enabled+active",
    }, ensure_ascii=False))
    return 0


def cmd_daemon(cfg):
    if not cfg["token"]:
        log_info("FATAL: DISCORD_BOT_TOKEN not configured")
        return 1
    if not cfg["channel_id"]:
        log_info("FATAL: DISCORD_CHANNEL_ID not configured")
        return 1

    ensure_data_dirs(cfg)
    stop_flag = {"stop": False}

    def _on_signal(signum, _frame):
        log_info(f"received signal {signum}, shutting down cleanly")
        stop_flag["stop"] = True

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    session_id = None
    resume_url = None
    last_seq = None
    backoff = 2.0

    while not stop_flag["stop"]:
        ws = None
        try:
            if resume_url and session_id and last_seq is not None:
                gw_url = resume_url
                if "v=" not in gw_url:
                    gw_url = gw_url.rstrip("/") + "/?v=10&encoding=json"
            else:
                try:
                    _, gw_info = discord_json_request("GET", f"{DISCORD_API}/gateway/bot", token=cfg["token"], timeout=15)
                    base_gw = str(gw_info.get("url") or "wss://gateway.discord.gg").rstrip("/")
                except Exception:
                    base_gw = "wss://gateway.discord.gg"
                gw_url = f"{base_gw}/?v=10&encoding=json"

            log_info(f"connecting gateway ({'resume' if session_id else 'identify'}) for channel {cfg['channel_id']}")
            ws = SimpleTLSWebSocket(gw_url, timeout=20)
            ws.connect()

            hb_interval = None
            next_hb = None
            awaiting_ack = False

            while not stop_flag["stop"] and not ws.closed:
                now = time.monotonic()
                if next_hb is not None and now >= next_hb:
                    if awaiting_ack:
                        raise ConnectionError("heartbeat ACK timeout (zombie connection)")
                    ws.send_json({"op": 1, "d": last_seq})
                    awaiting_ack = True
                    next_hb = now + hb_interval

                wait_s = 0.5
                if next_hb is not None:
                    wait_s = max(0.05, min(0.5, next_hb - time.monotonic()))

                if not ws.has_data(wait_s):
                    continue

                raw = ws.recv_message()
                if raw is None:
                    log_info(f"gateway closed (code={ws.close_code})")
                    if ws.close_code in (4004, 4010, 4011, 4012, 4013, 4014):
                        log_info(f"FATAL non-resumable gateway close code {ws.close_code}")
                        return 1
                    break

                pkt = json.loads(raw)
                op = pkt.get("op")
                seq = pkt.get("s")
                if seq is not None:
                    last_seq = seq
                ev = pkt.get("t")
                d = pkt.get("d")

                if op == 10:  # HELLO
                    hb_interval = max(5.0, float((d or {}).get("heartbeat_interval", 41250)) / 1000.0)
                    next_hb = time.monotonic() + hb_interval * random.uniform(0.1, 0.5)
                    if session_id and last_seq is not None:
                        ws.send_json({
                            "op": 6,
                            "d": {"token": cfg["token"], "session_id": session_id, "seq": last_seq},
                        })
                    else:
                        ws.send_json({
                            "op": 2,
                            "d": {
                                "token": cfg["token"],
                                "intents": GATEWAY_INTENTS,
                                "properties": {"os": "linux", "browser": "chief-discord", "device": "chief-discord"},
                            },
                        })
                elif op == 1:  # Immediate heartbeat requested
                    ws.send_json({"op": 1, "d": last_seq})
                elif op == 11:  # HEARTBEAT_ACK
                    awaiting_ack = False
                elif op == 7:  # RECONNECT
                    log_info("gateway requested RECONNECT")
                    break
                elif op == 9:  # INVALID_SESSION
                    resumable = bool(d)
                    log_info(f"gateway INVALID_SESSION resumable={resumable}")
                    if not resumable:
                        session_id = None
                        resume_url = None
                        last_seq = None
                    time.sleep(random.uniform(1.0, 5.0))
                    break
                elif op == 0:  # DISPATCH
                    if ev == "READY":
                        session_id = (d or {}).get("session_id")
                        resume_url = (d or {}).get("resume_gateway_url")
                        backoff = 2.0
                        bot_u = ((d or {}).get("user") or {}).get("username", "bot")
                        log_info(f"READY as {bot_u} (intents={GATEWAY_INTENTS})")
                    elif ev == "RESUMED":
                        backoff = 2.0
                        log_info("RESUMED gateway session")
                    elif ev == "MESSAGE_CREATE" and isinstance(d, dict):
                        res = process_gateway_message(d, cfg)
                        act = res.get("action")
                        if act != "ignored_channel":
                            log_info(f"MESSAGE_CREATE id={d.get('id')} action={act}")

        except Exception as exc:
            log_info(f"gateway error: {redact_secrets(exc)}")
        finally:
            if ws:
                ws.close()

        if not stop_flag["stop"]:
            sleep_s = min(60.0, backoff)
            log_info(f"reconnecting in {sleep_s:.1f}s")
            end_t = time.monotonic() + sleep_s
            while not stop_flag["stop"] and time.monotonic() < end_t:
                time.sleep(0.25)
            backoff = min(60.0, backoff * 2.0)

    return 0


# -----------------------------------------------------------------------------
# Offline Positive + Negative Self-Test Suite (--selftest)
# -----------------------------------------------------------------------------
def cmd_selftest():
    with tempfile.TemporaryDirectory(prefix="chief-discord-test-") as td:
        cfg = {
            "token": "",
            "channel_id": "1582256135694585956",
            "guild_id": "1580604425234550869",
            "allowed_user_ids": set(),
            "webhook_url": "",
            "webhook_file": os.path.join(td, "webhook"),
            "meta_file": os.path.join(td, "meta"),
            "env_file": os.path.join(td, "env"),
            "data_dir": td,
            "media_dir": os.path.join(td, "media"),
            "history_file": os.path.join(td, "history.jsonl"),
            "target": "assistant:1.1",
        }
        ensure_data_dirs(cfg)

        # 1. Chunking >1900 chars
        long_text = ("line of message content\n" * 120).strip()
        assert len(long_text) > 2500
        chunks = split_message_chunks(long_text, MAX_CHUNK_CHARS)
        assert len(chunks) >= 2 and all(len(c) <= MAX_CHUNK_CHARS for c in chunks), chunks
        assert "\n".join(chunks).replace("\n", "") == long_text.replace("\n", "")

        # 2. Attachment safety (positive + negative: path traversal, >20MB cap, non-image)
        ok_img, p_img = validate_and_build_media_path(
            {"filename": "Screen Shot (1).PNG", "content_type": "image/png", "size": 1024},
            "1001", 0, cfg["media_dir"],
        )
        assert ok_img and p_img.startswith(os.path.realpath(cfg["media_dir"]) + os.sep) and p_img.endswith(".png")

        ok_trav, r_trav = validate_and_build_media_path(
            {"filename": "../../etc/passwd", "content_type": "image/png", "size": 100},
            "1002", 0, cfg["media_dir"],
        )
        assert not ok_trav and "unsafe" in r_trav

        ok_trav2, _ = validate_and_build_media_path(
            {"filename": "..\\..\\windows\\win.ini.png", "content_type": "image/png", "size": 100},
            "1003", 0, cfg["media_dir"],
        )
        assert not ok_trav2

        ok_big, r_big = validate_and_build_media_path(
            {"filename": "huge.png", "content_type": "image/png", "size": MAX_ATTACHMENT_BYTES + 1},
            "1004", 0, cfg["media_dir"],
        )
        assert not ok_big and "20MB" in r_big

        ok_exe, _ = validate_and_build_media_path(
            {"filename": "payload.exe", "content_type": "application/octet-stream", "size": 512},
            "1005", 0, cfg["media_dir"],
        )
        assert not ok_exe

        # 3. Mock Gateway MESSAGE_CREATE: wrong channel rejected
        forwarded = []
        def mock_fwd(target, text):
            forwarded.append((target, text))
            return True, "ok"

        res_wrong = process_gateway_message({
            "id": "2000",
            "channel_id": "999999999999999999",
            "author": {"id": "111", "username": "syuan", "bot": False},
            "content": "wrong channel",
        }, cfg, forward_fn=mock_fwd, download_media=False)
        assert res_wrong["action"] == "ignored_channel" and len(forwarded) == 0

        # 4. Anti-loop guard: bot & webhook messages recorded to history, NOT forwarded
        res_bot = process_gateway_message({
            "id": "2001",
            "channel_id": cfg["channel_id"],
            "author": {"id": "222", "username": "ChiefBot", "bot": True},
            "content": "Chief reply from bot",
            "timestamp": "2026-12-15T12:40:00+08:00",
        }, cfg, forward_fn=mock_fwd, download_media=False)
        assert res_bot["action"] == "recorded_only_bot" and len(forwarded) == 0

        res_wh = process_gateway_message({
            "id": "2002",
            "channel_id": cfg["channel_id"],
            "webhook_id": "88888",
            "author": {"id": "88888", "username": "ChiefWebhook", "bot": True},
            "content": "Chief reply from webhook",
            "timestamp": "2026-12-15T12:41:00+08:00",
        }, cfg, forward_fn=mock_fwd, download_media=False)
        assert res_wh["action"] == "recorded_only_bot" and len(forwarded) == 0

        # 5. Human message with valid image + traversal attachment -> forwarded with clean image only
        res_human = process_gateway_message({
            "id": "2003",
            "channel_id": cfg["channel_id"],
            "author": {"id": "333", "global_name": "syuan", "username": "syuan", "bot": False},
            "content": "check this screenshot",
            "timestamp": "2026-12-15T12:42:00+08:00",
            "attachments": [
                {"filename": "shot.png", "content_type": "image/png", "size": 2048},
                {"filename": "../../etc/passwd", "content_type": "image/png", "size": 64},
            ],
        }, cfg, forward_fn=mock_fwd, download_media=False)
        assert res_human["action"] == "forwarded" and len(forwarded) == 1
        tgt, fwd_txt = forwarded[0]
        assert tgt == "assistant:1.1"
        assert "\n" not in fwd_txt, f"Single-line user msg should stay single-line: {fwd_txt!r}"
        assert "[Discord #chief | syuan] check this screenshot" in fwd_txt
        assert "[Attached image: " in fwd_txt and "2003_0_shot.png]" in fwd_txt
        assert "passwd" not in fwd_txt
        assert "(reply in #chief via ~/.config/debian/chief-discord.py send)" in fwd_txt

        # 5b. Multiline user message keeps clean multiline format
        res_ml = process_gateway_message({
            "id": "2004",
            "channel_id": cfg["channel_id"],
            "author": {"id": "333", "global_name": "syuan", "username": "syuan", "bot": False},
            "content": "line one\nline two",
            "timestamp": "2026-12-15T12:43:00+08:00",
        }, cfg, forward_fn=mock_fwd, download_media=False)
        assert res_ml["action"] == "forwarded" and len(forwarded) == 2
        assert "\nline two\n" in forwarded[1][1]

        # 6. History merge/dedup of BOTH human and bot/webhook messages
        dup_count = merge_history_records([res_human["record"], res_bot["record"]], cfg["history_file"])
        assert dup_count == 4, f"Expected 4 deduplicated records, got {dup_count}"
        hist = read_history(cfg["history_file"])
        assert [h["id"] for h in hist] == ["2001", "2002", "2003", "2004"]
        assert hist[0]["is_bot"] is True and hist[1]["is_webhook"] is True and hist[2]["is_bot"] is False

        # 7. Secret redaction check
        register_secret("FAKE_SUPER_SECRET_TOKEN_1234567890")
        red = redact_secrets("failed https://discord.com/api/webhooks/123/abc and Bot FAKE_SUPER_SECRET_TOKEN_1234567890")
        assert "webhooks/123" not in red and "FAKE_SUPER_SECRET_TOKEN" not in red

        # 8. Dynamic Island chat preview sanitization (CJK, style injection, newlines, truncation, images)
        p_cjk = format_island_preview("in", "幫我看一下\n\t直播狀況", 0)
        assert p_cjk == "Discord <- 幫我看一下 直播狀況", p_cjk
        p_out = format_island_preview("out", "搞定了 剛推上線", 0)
        assert p_out == "Discord -> 搞定了 剛推上線", p_out
        p_inj = format_island_preview("in", "#[fg=red]evil #[bg=yellow]alert #{session_name}", 0)
        assert "#[fg=red]" not in p_inj and re.search(r"(?<!#)#\{", p_inj) is None and "##{" in p_inj and "evil alert" in p_inj, p_inj
        p_long = format_island_preview("in", "a" * 60, 0)
        assert p_long.startswith("Discord <- ") and p_long.endswith("…") and len(p_long) <= len("Discord <- ") + 36, p_long
        assert format_island_preview("in", "", 1) == "Discord <- [img]"
        assert format_island_preview("out", "", 3) == "Discord -> [img x3]"
        p_txt_img = format_island_preview("in", "看截圖", 1)
        assert p_txt_img == "Discord <- 看截圖 +img", p_txt_img
        toasts_seen = []
        process_gateway_message({
            "id": "2005",
            "channel_id": cfg["channel_id"],
            "author": {"id": "333", "global_name": "syuan", "username": "syuan", "bot": False},
            "content": "測試靈動島",
            "timestamp": "2026-12-15T12:44:00+08:00",
        }, cfg, forward_fn=mock_fwd, download_media=False, notify_fn=lambda d, t, n: toasts_seen.append((d, t, n)))
        assert toasts_seen == [("in", "測試靈動島", 0)], toasts_seen

    print(json.dumps({
        "ok": True,
        "selftest": "PASS",
        "checks": [
            "chunking_1900",
            "attachment_sanitization_and_20mb_cap",
            "wrong_channel_rejected",
            "anti_loop_bot_and_webhook_recorded_not_forwarded",
            "human_dispatch_and_image_format",
            "history_merge_dedup_both_sides",
            "secret_redaction",
            "island_preview_sanitization_cjk_and_images",
        ],
    }, ensure_ascii=False))
    return 0


def main():
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help", "help"):
        print(
            "Usage: chief-discord.py <send [--file PATH ...] [--stdin | TEXT] | "
            "history [N] [--json] | sync [N] | install-token --stdin | daemon | --selftest>",
            file=sys.stderr,
        )
        return 1

    sub = args[0]
    if sub == "--selftest":
        return cmd_selftest()

    cfg = load_config()
    if sub == "send":
        return cmd_send(args[1:], cfg)
    if sub == "history":
        return cmd_history(args[1:], cfg)
    if sub == "sync":
        return cmd_sync(args[1:], cfg)
    if sub == "install-token":
        return cmd_install_token(args[1:], cfg)
    if sub == "daemon":
        return cmd_daemon(cfg)

    print(f"Error: unknown subcommand '{sub}'", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
