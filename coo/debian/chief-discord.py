#!/usr/bin/env python3
"""Suckless, zero-dependency two-way Discord bridge for #chief <-> Chief inbox.

Pure Python stdlib (RFC 6455 TLS WebSocket + Discord REST API v10).
Writes incoming human #chief messages silently to ~/.local/share/chief-discord/inbox.jsonl
(consumed by tmux-ai-engine.py wait-event) without ever touching syuan's tmux input box.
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
import shutil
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
DEFAULT_GEMINI_ENV_FILE = os.path.join(HOME, ".config", "hermes", "gemini-tts.env")
DEFAULT_DATA_DIR = os.path.join(HOME, ".local", "share", "chief-discord")
DEFAULT_TTS_BIN = os.path.join(DEFAULT_DATA_DIR, "tts-venv", "bin", "edge-tts")
DEFAULT_TTS_VOICE = "zh-TW-HsiaoYuNeural"
DEFAULT_TTS_RATE = "-3%"
DEFAULT_TTS_PITCH = "-16Hz"
GEMINI_TTS_MODEL = "gemini-2.5-flash-preview-tts"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GEMINI_VOICE = "Kore"
DEFAULT_GEMINI_STYLE = (
    "用成熟幹練、略帶不耐煩又自然口語的台灣女主管語氣唸出以下內容，"
    "不要像機器人播報，帶真實呼吸與語氣起伏：\n"
)
DISCORD_FLAG_VOICE_MESSAGE = 1 << 13  # 8192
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
ALLOWED_AUDIO_EXTS = {
    ".ogg", ".opus", ".mp3", ".m4a", ".wav", ".webm", ".aac", ".flac",
}
AUDIO_CONTENT_TYPE_EXT = {
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/m4a": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/webm": ".webm",
    "audio/aac": ".aac",
    "audio/flac": ".flac",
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
    out = re.sub(r"AIza[0-9A-Za-z_-]{20,}", "[REDACTED_GEMINI_KEY]", out)
    out = re.sub(r"([?&]key=)[^&\s]+", r"\1[REDACTED]", out)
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


def load_config(data_dir=None, meta_file=None, env_file=None, webhook_file=None, gemini_env_file=None):
    m_path = meta_file or os.environ.get("CHIEF_DISCORD_META", DEFAULT_META_FILE)
    e_path = env_file or os.environ.get("CHIEF_DISCORD_ENV", DEFAULT_ENV_FILE)
    g_path = gemini_env_file or os.environ.get("CHIEF_DISCORD_GEMINI_ENV", DEFAULT_GEMINI_ENV_FILE)
    w_path = webhook_file or os.environ.get("CHIEF_DISCORD_WEBHOOK_FILE", DEFAULT_WEBHOOK_FILE)
    d_dir = data_dir or os.environ.get("CHIEF_DISCORD_DATA_DIR", DEFAULT_DATA_DIR)

    merged = {}
    merged.update(parse_kv_file(m_path))
    merged.update(parse_kv_file(e_path))
    merged.update(parse_kv_file(g_path))
    for k in (
        "DISCORD_BOT_TOKEN",
        "DISCORD_CHANNEL_ID",
        "DISCORD_GUILD_ID",
        "DISCORD_ALLOWED_USER_IDS",
        "CHIEF_DISCORD_TARGET",
        "GEMINI_API_KEY",
        "GEMINI_TTS_VOICE",
        "GEMINI_TTS_STYLE",
    ):
        if os.environ.get(k):
            merged[k] = os.environ[k].strip()

    token = merged.get("DISCORD_BOT_TOKEN", "").strip()
    if token:
        register_secret(token)

    gemini_key = merged.get("GEMINI_API_KEY", "").strip()
    if gemini_key:
        register_secret(gemini_key)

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

    inbox_file = os.environ.get("CHIEF_DISCORD_INBOX", os.path.join(d_dir, "inbox.jsonl")).strip() or os.path.join(d_dir, "inbox.jsonl")
    return {
        "token": token,
        "gemini_api_key": gemini_key,
        "gemini_voice": merged.get("GEMINI_TTS_VOICE", DEFAULT_GEMINI_VOICE).strip() or DEFAULT_GEMINI_VOICE,
        "gemini_style": merged.get("GEMINI_TTS_STYLE", DEFAULT_GEMINI_STYLE) or DEFAULT_GEMINI_STYLE,
        "gemini_env_file": g_path,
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
        "inbox_file": inbox_file,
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
    """Validate an image or audio attachment dict strictly.

    Returns (ok: bool, dest_path_or_reason: str, media_kind: 'image'|'audio'|None).
    Rejects path traversal, unsupported types, and oversized (>20MB) attachments.
    """
    if not isinstance(att, dict):
        return False, "invalid attachment object", None

    raw_name = str(att.get("filename") or "")
    if not raw_name:
        return False, "empty filename", None
    if "\x00" in raw_name or "/" in raw_name or "\\" in raw_name or ".." in raw_name:
        return False, f"unsafe filename rejected: {raw_name!r}", None

    size = att.get("size")
    if size is not None:
        try:
            size_i = int(size)
        except (TypeError, ValueError):
            return False, "invalid size", None
        if size_i < 0 or size_i > MAX_ATTACHMENT_BYTES:
            return False, f"attachment exceeds 20MB cap ({size_i} bytes)", None

    ctype = str(att.get("content_type") or "").split(";", 1)[0].strip().lower()
    stem, ext = os.path.splitext(raw_name)
    ext_l = ext.lower()
    is_img = ctype.startswith("image/") or ext_l in ALLOWED_IMG_EXTS
    is_audio = (not is_img) and (
        ctype.startswith("audio/")
        or (ext_l in ALLOWED_AUDIO_EXTS and (not ctype or ctype.startswith("audio/") or ctype == "application/ogg"))
    )
    if not is_img and not is_audio:
        return False, f"unsupported attachment ignored ({ctype or ext_l or 'unknown'})", None

    if is_img:
        media_kind = "image"
        if ext_l not in ALLOWED_IMG_EXTS:
            ext_l = CONTENT_TYPE_EXT.get(ctype, ".png")
        default_stem = "image"
    else:
        media_kind = "audio"
        if ext_l not in ALLOWED_AUDIO_EXTS:
            ext_l = AUDIO_CONTENT_TYPE_EXT.get(ctype, ".ogg")
        default_stem = "voice"

    safe_msg = re.sub(r"[^0-9A-Za-z_-]", "", str(msg_id or "msg"))[:32] or "msg"
    safe_stem = re.sub(r"[^0-9A-Za-z._-]", "_", stem).strip("._-")[:48] or default_stem
    fname = f"{safe_msg}_{int(idx)}_{safe_stem}{ext_l}"

    media_real = os.path.realpath(media_dir)
    dest = os.path.realpath(os.path.join(media_real, fname))
    if not dest.startswith(media_real + os.sep):
        return False, "destination escaped media_dir", None
    return True, dest, media_kind


def download_media_attachment(att, msg_id, idx, media_dir, timeout=20):
    ok, dest_or_reason, media_kind = validate_and_build_media_path(att, msg_id, idx, media_dir)
    if not ok:
        return None, dest_or_reason, None

    dest = dest_or_reason
    if os.path.isfile(dest) and os.path.getsize(dest) > 0:
        return dest, "cached", media_kind

    url = str(att.get("url") or att.get("proxy_url") or "").strip()
    if not url or not url.startswith(("https://", "http://")):
        return None, "missing attachment URL", None

    os.makedirs(media_dir, mode=0o700, exist_ok=True)
    tmp = f"{dest}.{os.getpid()}.part"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": DISCORD_USER_AGENT})
        total = 0
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit() and int(cl) > MAX_ATTACHMENT_BYTES:
                return None, f"Content-Length exceeds 20MB cap ({cl})", None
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
            return None, "empty download", None
        os.replace(tmp, dest)
        return dest, "downloaded", media_kind
    except Exception as exc:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        return None, f"download failed: {redact_secrets(exc)}", None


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
            auds = []
            for p in list(prev.get("audio") or []) + list(rec.get("audio") or []):
                if p and p not in auds:
                    auds.append(p)
            merged["audio"] = auds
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
    audio = []
    rejected = []
    for idx, att in enumerate(msg.get("attachments") or []):
        if download_media:
            path, info, media_kind = download_media_attachment(att, mid, idx, media_dir)
            if path:
                if media_kind == "audio":
                    audio.append(path)
                else:
                    images.append(path)
            else:
                rejected.append(info)
        else:
            ok, dest_or_reason, media_kind = validate_and_build_media_path(att, mid, idx, media_dir)
            if ok:
                if media_kind == "audio":
                    audio.append(dest_or_reason)
                else:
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
        "audio": audio,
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


def build_multipart_body(payload_dict, file_specs):
    """Build multipart/form-data body.

    file_specs items can be either a file path str or (file_path, override_filename, override_ctype).
    """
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

    for idx, spec in enumerate(file_specs):
        if isinstance(spec, tuple):
            fpath, fname, ctype = spec
        else:
            fpath = spec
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


def discord_send_request(url, token, content, file_paths=None, timeout=30, extra_payload=None):
    headers = {"User-Agent": DISCORD_USER_AGENT}
    if token:
        headers["Authorization"] = f"Bot {token}"

    payload = dict(extra_payload) if isinstance(extra_payload, dict) else {}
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
# Native Discord Voice Message Synthesis & Waveform (edge-tts + ffmpeg opus)
# -----------------------------------------------------------------------------
def compute_pcm_waveform_and_duration(pcm_s16le, sample_rate=8000, max_bins=256):
    """Compute real duration_secs and Discord 256-byte peak-amplitude base64 waveform from s16le mono PCM."""
    n_samples = len(pcm_s16le) // 2
    if n_samples <= 0 or sample_rate <= 0:
        return 0.0, base64.b64encode(bytes([0])).decode("ascii")

    duration_secs = round(n_samples / float(sample_rate), 2)
    samples = struct.unpack(f"<{n_samples}h", pcm_s16le[: n_samples * 2])
    bins = min(max_bins, max(1, n_samples))
    peaks = []
    for i in range(bins):
        lo = (i * n_samples) // bins
        hi = ((i + 1) * n_samples) // bins
        if hi <= lo:
            hi = lo + 1
        peak = max(abs(s) for s in samples[lo:hi])
        peaks.append(peak)

    max_peak = max(peaks) if peaks else 0
    scale = max(max_peak, 1)
    # Slight perceptual boost (sqrt curve) so normal speech renders rich visible bars
    wave = bytearray()
    for p in peaks:
        norm = (p / float(scale)) ** 0.7 if max_peak > 0 else 0.0
        wave.append(max(0, min(255, int(round(norm * 255.0)))))
    return duration_secs, base64.b64encode(bytes(wave)).decode("ascii")


def build_voice_message_payload(duration_secs, waveform_b64, filename="voice-message.ogg"):
    """Build Discord native IS_VOICE_MESSAGE (flags=8192) payload_json (content MUST be omitted/empty)."""
    return {
        "flags": DISCORD_FLAG_VOICE_MESSAGE,
        "attachments": [
            {
                "id": 0,
                "filename": filename,
                "duration_secs": round(max(0.01, float(duration_secs)), 2),
                "waveform": str(waveform_b64),
            }
        ],
    }


def build_gemini_tts_request_body(text, voice=DEFAULT_GEMINI_VOICE, style=DEFAULT_GEMINI_STYLE):
    prompt = f"{style}{text}" if style else text
    return {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {
                        "voiceName": voice or DEFAULT_GEMINI_VOICE,
                    }
                }
            },
        },
    }


def parse_gemini_tts_response(resp_obj):
    """Extract (pcm_bytes, sample_rate, mime_type) from a Gemini generateContent AUDIO response."""
    if not isinstance(resp_obj, dict):
        raise RuntimeError("invalid Gemini response JSON")
    cands = resp_obj.get("candidates") or []
    for cand in cands:
        parts = ((cand or {}).get("content") or {}).get("parts") or []
        for part in parts:
            inline = (part or {}).get("inlineData") or (part or {}).get("inline_data")
            if not isinstance(inline, dict):
                continue
            b64_data = inline.get("data")
            if not b64_data:
                continue
            mime = str(inline.get("mimeType") or inline.get("mime_type") or "audio/L16;codec=pcm;rate=24000")
            m_rate = re.search(r"rate=(\d+)", mime, re.IGNORECASE)
            sample_rate = int(m_rate.group(1)) if m_rate else 24000
            pcm_bytes = base64.b64decode(b64_data)
            if not pcm_bytes:
                raise RuntimeError("empty audio payload in Gemini response")
            return pcm_bytes, sample_rate, mime
    raise RuntimeError("no inlineData audio part returned by Gemini")


def encode_pcm_to_discord_ogg(pcm_bytes, sample_rate, ogg_path):
    """Encode raw s16le mono PCM to 48kHz mono Opus OGG and compute (duration_secs, waveform_b64)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH")
    r_enc = subprocess.run(
        [
            ffmpeg, "-y", "-loglevel", "error",
            "-f", "s16le", "-ar", str(int(sample_rate)), "-ac", "1", "-i", "pipe:0",
            "-c:a", "libopus", "-b:a", "32k", "-ar", "48000", "-ac", "1", "-vbr", "on",
            ogg_path,
        ],
        input=pcm_bytes,
        capture_output=True,
        timeout=30,
    )
    if r_enc.returncode != 0 or not os.path.isfile(ogg_path) or os.path.getsize(ogg_path) == 0:
        err_s = (r_enc.stderr or b"").decode("utf-8", errors="replace").strip()[:200]
        raise RuntimeError(f"ffmpeg PCM->Opus encode failed: {err_s}")
    return compute_pcm_waveform_and_duration(pcm_bytes, sample_rate=int(sample_rate), max_bins=256)


def gemini_api_request(method, path, api_key, payload=None, timeout=45):
    register_secret(api_key)
    url = f"{GEMINI_API_BASE}/{path.lstrip('/')}"
    headers = {
        "x-goog-api-key": api_key,
        "User-Agent": DISCORD_USER_AGENT,
    }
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
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        raise RuntimeError(f"Gemini HTTP {e.code}: {redact_secrets(err_body[:240])}") from None
    except Exception as e:
        raise RuntimeError(f"Gemini request failed: {redact_secrets(e)}") from None


def synthesize_gemini_voice_ogg(text, ogg_path, api_key, voice=DEFAULT_GEMINI_VOICE, style=DEFAULT_GEMINI_STYLE, request_fn=None):
    """Synthesize expressive emotional speech via gemini-2.5-flash-preview-tts -> Opus OGG."""
    body = build_gemini_tts_request_body(text, voice=voice, style=style)
    fn = request_fn or gemini_api_request
    _, resp_obj = fn("POST", f"models/{GEMINI_TTS_MODEL}:generateContent", api_key, payload=body, timeout=45)
    pcm_bytes, sample_rate, _ = parse_gemini_tts_response(resp_obj)
    return encode_pcm_to_discord_ogg(pcm_bytes, sample_rate, ogg_path)


def synthesize_voice_with_fallback(
    text,
    ogg_path,
    cfg,
    engine="auto",
    edge_voice=DEFAULT_TTS_VOICE,
    edge_rate=DEFAULT_TTS_RATE,
    edge_pitch=DEFAULT_TTS_PITCH,
    gemini_voice=None,
    gemini_style=None,
    gemini_synth_fn=None,
    edge_synth_fn=None,
):
    """Select Gemini Emotional TTS when configured (auto/gemini) and seamlessly fall back to edge-tts on error."""
    eng = (engine or "auto").strip().lower()
    if eng not in ("auto", "gemini", "edge"):
        raise ValueError(f"invalid engine '{engine}' (allowed: auto, gemini, edge)")

    g_key = (cfg.get("gemini_api_key") or "").strip()
    g_voice = (gemini_voice or cfg.get("gemini_voice") or DEFAULT_GEMINI_VOICE).strip()
    g_style = cfg.get("gemini_style", DEFAULT_GEMINI_STYLE) if gemini_style is None else gemini_style

    g_fn = gemini_synth_fn or synthesize_gemini_voice_ogg
    e_fn = edge_synth_fn or synthesize_discord_voice_ogg

    if eng == "gemini" and not g_key:
        raise RuntimeError("GEMINI_API_KEY not configured (run install-gemini-key --stdin)")

    if eng in ("auto", "gemini") and g_key:
        try:
            dur_s, wave_b64 = g_fn(text, ogg_path, g_key, voice=g_voice, style=g_style)
            return {
                "provider": "gemini",
                "voice": g_voice,
                "duration_secs": dur_s,
                "waveform_b64": wave_b64,
                "fallback_used": False,
                "fallback_reason": "",
            }
        except Exception as exc:
            reason = redact_secrets(exc)
            if eng == "gemini":
                raise RuntimeError(reason) from None
            log_info(f"Gemini TTS failed ({reason}); falling back to edge-tts")
            dur_s, wave_b64 = e_fn(text, ogg_path, voice=edge_voice, rate=edge_rate, pitch=edge_pitch)
            return {
                "provider": "edge",
                "voice": edge_voice,
                "duration_secs": dur_s,
                "waveform_b64": wave_b64,
                "fallback_used": True,
                "fallback_reason": reason,
            }

    dur_s, wave_b64 = e_fn(text, ogg_path, voice=edge_voice, rate=edge_rate, pitch=edge_pitch)
    return {
        "provider": "edge",
        "voice": edge_voice,
        "duration_secs": dur_s,
        "waveform_b64": wave_b64,
        "fallback_used": False,
        "fallback_reason": "",
    }


def build_tts_command(exe, text, mp3_path, voice=DEFAULT_TTS_VOICE, rate=DEFAULT_TTS_RATE, pitch=DEFAULT_TTS_PITCH):
    cmd = [exe, "--voice", voice, f"--rate={rate}"]
    if pitch:
        cmd.append(f"--pitch={pitch}")
    cmd.extend(["--text", text, "--write-media", mp3_path])
    return cmd


def synthesize_discord_voice_ogg(text, ogg_path, voice=DEFAULT_TTS_VOICE, rate=DEFAULT_TTS_RATE, pitch=DEFAULT_TTS_PITCH, tts_bin=None):
    """Synthesize text via edge-tts, transcode to 48kHz mono Opus OGG, and return (duration_secs, waveform_b64)."""
    exe = tts_bin or (DEFAULT_TTS_BIN if os.path.isfile(DEFAULT_TTS_BIN) else shutil.which("edge-tts"))
    if not exe or not os.path.isfile(exe):
        raise RuntimeError(f"edge-tts binary not found (expected {DEFAULT_TTS_BIN})")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH")

    mp3_path = ogg_path + ".src.mp3"
    try:
        r_tts = subprocess.run(
            build_tts_command(exe, text, mp3_path, voice=voice, rate=rate, pitch=pitch),
            capture_output=True, text=True, timeout=45,
        )
        if r_tts.returncode != 0 or not os.path.isfile(mp3_path) or os.path.getsize(mp3_path) == 0:
            raise RuntimeError(f"edge-tts failed (rc={r_tts.returncode}): {(r_tts.stderr or r_tts.stdout).strip()[:200]}")

        r_enc = subprocess.run(
            [
                ffmpeg, "-y", "-loglevel", "error", "-i", mp3_path,
                "-c:a", "libopus", "-b:a", "32k", "-ar", "48000", "-ac", "1", "-vbr", "on",
                ogg_path,
            ],
            capture_output=True, text=True, timeout=30,
        )
        if r_enc.returncode != 0 or not os.path.isfile(ogg_path) or os.path.getsize(ogg_path) == 0:
            raise RuntimeError(f"ffmpeg opus encode failed: {r_enc.stderr.strip()[:200]}")

        r_pcm = subprocess.run(
            [
                ffmpeg, "-loglevel", "error", "-i", ogg_path,
                "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", "8000", "pipe:1",
            ],
            capture_output=True, timeout=20,
        )
        if r_pcm.returncode != 0 or not r_pcm.stdout:
            raise RuntimeError("ffmpeg PCM decode failed for waveform calculation")

        dur_s, wave_b64 = compute_pcm_waveform_and_duration(r_pcm.stdout, sample_rate=8000, max_bins=256)
        return dur_s, wave_b64
    finally:
        try:
            if os.path.exists(mp3_path):
                os.unlink(mp3_path)
        except OSError:
            pass


# -----------------------------------------------------------------------------
# Dynamic Island #chief Chat Preview Toast
# -----------------------------------------------------------------------------
def format_island_preview(direction, text, image_count=0, audio_count=0, max_chars=36):
    """Format a safe, compact Dynamic Island chat preview (supports CJK, strips tmux style tags)."""
    prefix = "Discord <- " if direction == "in" else "Discord -> "
    s = re.sub(r"\s+", " ", (text or "").replace("\r", " ").replace("\n", " ")).strip()
    # Strip tmux style blocks (#[...]) and neutralize any unclosed #[ or #{
    s = re.sub(r"#\[[^\]]*\]", "", s)
    s = s.replace("#[", "##[").replace("#{", "##{")
    s = re.sub(r"\s+", " ", s).strip()

    img_n = max(0, int(image_count or 0))
    aud_n = max(0, int(audio_count or 0))
    if not s:
        tags = []
        if aud_n == 1:
            tags.append("voice")
        elif aud_n > 1:
            tags.append(f"voice x{aud_n}")
        if img_n == 1:
            tags.append("img")
        elif img_n > 1:
            tags.append(f"img x{img_n}")
        if not tags:
            return ""
        return f"{prefix}[{' +'.join(tags)}]"

    suffix_parts = []
    if img_n == 1:
        suffix_parts.append("+img")
    elif img_n > 1:
        suffix_parts.append(f"+img x{img_n}")
    if aud_n == 1:
        suffix_parts.append("+voice")
    elif aud_n > 1:
        suffix_parts.append(f"+voice x{aud_n}")
    suffix = (" " + " ".join(suffix_parts)) if suffix_parts else ""

    budget = max(8, int(max_chars) - len(suffix))
    if len(s) > budget:
        s = s[: max(1, budget - 1)].rstrip() + "…"
    return f"{prefix}{s}{suffix}"


def _island_toast(direction, text, image_count=0, audio_count=0, engine_path=DEFAULT_TMUX_ENGINE):
    """Best-effort non-blocking Dynamic Island preview toast (never breaks messaging)."""
    preview = format_island_preview(direction, text, image_count=image_count, audio_count=audio_count)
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
# Silent Inbox Writer & Anti-Loop Guard (ZERO tmux send-keys into assistant:1.1)
# -----------------------------------------------------------------------------
def append_inbox_message(record, inbox_file):
    """Atomically append + fsync a single-line JSON record to ~/.local/share/chief-discord/inbox.jsonl."""
    parent = os.path.dirname(os.path.abspath(inbox_file))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    compact = {
        "id": str(record.get("id") or ""),
        "ts": str(record.get("ts") or ""),
        "author": str(record.get("author") or "syuan"),
        "content": str(record.get("content") or ""),
        "images": list(record.get("images") or []),
        "audio": list(record.get("audio") or []),
    }
    line = (json.dumps(compact, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(inbox_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)
    return compact


def process_gateway_message(msg, cfg, download_media=True, notify_fn=None):
    """Process a Discord MESSAGE_CREATE payload with strict channel filter + anti-loop guard.

    Records ALL #chief messages (human + bot + webhook) to history.jsonl.
    For human messages only: flashes Dynamic Island preview and enqueues silently into inbox.jsonl
    (never injects tmux send-keys into assistant:1.1).
    """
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

    # Anti-loop guard: record bot/webhook messages to history, NEVER enqueue to inbox.jsonl
    if record["is_bot"] or record["is_webhook"]:
        return {"action": "recorded_only_bot", "record": record, "rejected_attachments": rejected}

    allowed = cfg.get("allowed_user_ids") or set()
    if allowed and record["author_id"] not in allowed:
        return {"action": "recorded_only_unallowed_user", "record": record, "rejected_attachments": rejected}

    if not record["content"].strip() and not record["images"] and not record["audio"]:
        return {"action": "recorded_only_empty", "record": record, "rejected_attachments": rejected}

    if notify_fn is not None:
        notify_fn("in", record["content"], len(record["images"]), len(record["audio"]))
    else:
        _island_toast("in", record["content"], len(record["images"]), len(record["audio"]))

    inbox_rec = append_inbox_message(record, cfg["inbox_file"])
    return {
        "action": "enqueued_inbox",
        "ok": True,
        "inbox_record": inbox_rec,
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
    sent_img_files = [fp for fp in files if os.path.splitext(fp)[1].lower() not in ALLOWED_AUDIO_EXTS]
    sent_aud_files = [fp for fp in files if os.path.splitext(fp)[1].lower() in ALLOWED_AUDIO_EXTS]
    sent_records = []
    for idx, chunk in enumerate(chunks):
        chunk_files = files if idx == len(chunks) - 1 else []
        _, resp = discord_send_request(url, token, chunk, file_paths=chunk_files)
        if isinstance(resp, dict) and resp.get("id"):
            rec, _ = normalize_discord_message(resp, cfg["media_dir"], source="send", download_media=False)
            if chunk_files:
                rec["images"] = list(sent_img_files)
                rec["audio"] = list(sent_aud_files)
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
                "images": list(sent_img_files) if chunk_files else [],
                "audio": list(sent_aud_files) if chunk_files else [],
                "source": "send",
            }
        sent_records.append(rec)

    merge_history_records(sent_records, cfg["history_file"])
    _island_toast("out", text, len(sent_img_files), len(sent_aud_files))
    print(json.dumps({
        "ok": True,
        "via": "bot" if use_bot else "webhook",
        "chunks": len(sent_records),
        "message_ids": [r["id"] for r in sent_records],
    }, ensure_ascii=False))
    return 0


def _parse_speak_args(args):
    voice = DEFAULT_TTS_VOICE
    rate = DEFAULT_TTS_RATE
    pitch = DEFAULT_TTS_PITCH
    engine = "auto"
    gemini_voice = None
    style = None
    also_text = False
    use_stdin = False
    pos = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--voice" and i + 1 < len(args):
            voice = args[i + 1].strip()
            i += 2
        elif tok.startswith("--voice="):
            voice = tok.split("=", 1)[1].strip()
            i += 1
        elif tok == "--rate" and i + 1 < len(args):
            rate = args[i + 1].strip()
            i += 2
        elif tok.startswith("--rate="):
            rate = tok.split("=", 1)[1].strip()
            i += 1
        elif tok == "--pitch" and i + 1 < len(args):
            pitch = args[i + 1].strip()
            i += 2
        elif tok.startswith("--pitch="):
            pitch = tok.split("=", 1)[1].strip()
            i += 1
        elif tok == "--engine" and i + 1 < len(args):
            engine = args[i + 1].strip().lower()
            i += 2
        elif tok.startswith("--engine="):
            engine = tok.split("=", 1)[1].strip().lower()
            i += 1
        elif tok == "--gemini-voice" and i + 1 < len(args):
            gemini_voice = args[i + 1].strip()
            i += 2
        elif tok.startswith("--gemini-voice="):
            gemini_voice = tok.split("=", 1)[1].strip()
            i += 1
        elif tok == "--style" and i + 1 < len(args):
            style = args[i + 1]
            i += 2
        elif tok.startswith("--style="):
            style = tok.split("=", 1)[1]
            i += 1
        elif tok == "--also-text":
            also_text = True
            i += 1
        elif tok == "--stdin":
            use_stdin = True
            i += 1
        elif tok.startswith("-"):
            raise ValueError(f"unknown option '{tok}'")
        else:
            pos.append(tok)
            i += 1
    if engine not in ("auto", "gemini", "edge"):
        raise ValueError(f"invalid --engine '{engine}' (allowed: auto, gemini, edge)")
    return {
        "voice": voice,
        "rate": rate,
        "pitch": pitch,
        "engine": engine,
        "gemini_voice": gemini_voice,
        "style": style,
        "also_text": also_text,
        "use_stdin": use_stdin,
        "pos": pos,
    }


def cmd_speak(args, cfg):
    """Synthesize speech (Gemini Emotional TTS with seamless edge-tts fallback) and post native Discord voice."""
    try:
        opts = _parse_speak_args(args)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    text = sys.stdin.read() if opts["use_stdin"] else " ".join(opts["pos"])
    text = re.sub(r"\s+", " ", (text or "").strip())
    if not text:
        print("Error: spoken text required (pass TEXT or --stdin)", file=sys.stderr)
        return 1

    use_bot = bool(cfg["token"] and cfg["channel_id"])
    if not use_bot and not cfg["webhook_url"]:
        print("Error: neither DISCORD_BOT_TOKEN+DISCORD_CHANNEL_ID nor webhook is configured", file=sys.stderr)
        return 1

    ensure_data_dirs(cfg)
    with tempfile.TemporaryDirectory(prefix="chief-tts-") as td:
        ogg_path = os.path.join(td, "voice-message.ogg")
        try:
            synth = synthesize_voice_with_fallback(
                text,
                ogg_path,
                cfg,
                engine=opts["engine"],
                edge_voice=opts["voice"],
                edge_rate=opts["rate"],
                edge_pitch=opts["pitch"],
                gemini_voice=opts["gemini_voice"],
                gemini_style=opts["style"],
            )
        except Exception as exc:
            print(f"Error: TTS synthesis failed: {redact_secrets(exc)}", file=sys.stderr)
            return 1

        duration_secs = synth["duration_secs"]
        waveform_b64 = synth["waveform_b64"]
        native_voice = False
        via = "bot" if use_bot else "webhook"
        resp = {}

        if use_bot:
            bot_url = f"{DISCORD_API}/channels/{cfg['channel_id']}/messages"
            voice_payload = build_voice_message_payload(duration_secs, waveform_b64, filename="voice-message.ogg")
            try:
                _, resp = discord_send_request(
                    bot_url,
                    cfg["token"],
                    content="",
                    file_paths=[(ogg_path, "voice-message.ogg", "audio/ogg")],
                    extra_payload=voice_payload,
                )
                native_voice = True
            except Exception as exc:
                log_info(f"native voice message rejected ({redact_secrets(exc)}); falling back to audio attachment")
                _, resp = discord_send_request(
                    bot_url,
                    cfg["token"],
                    content="",
                    file_paths=[(ogg_path, "voice-message.ogg", "audio/ogg")],
                )
        else:
            sep = "&" if "?" in cfg["webhook_url"] else "?"
            wh_url = f"{cfg['webhook_url']}{sep}wait=true"
            _, resp = discord_send_request(
                wh_url,
                None,
                content="",
                file_paths=[(ogg_path, "voice-message.ogg", "audio/ogg")],
            )

        mid = str((resp or {}).get("id") or f"local_{time.time_ns()}")
        rec = {
            "id": mid,
            "ts": str((resp or {}).get("timestamp") or datetime.now().astimezone().isoformat(timespec="seconds")),
            "author": "Chief",
            "author_id": str(((resp or {}).get("author") or {}).get("id") or ""),
            "is_bot": True,
            "is_webhook": not use_bot,
            "channel_id": cfg["channel_id"],
            "content": f"[voice] {text}",
            "images": [],
            "audio": [],
            "source": "speak",
        }
        merge_history_records([rec], cfg["history_file"])
        _island_toast("out", f"[voice] {text}", 0, 0)

    if opts["also_text"]:
        cmd_send([text], cfg)

    out_info = {
        "ok": True,
        "via": via,
        "provider": synth["provider"],
        "fallback_used": synth["fallback_used"],
        "native_voice": native_voice,
        "voice": synth["voice"],
        "duration_secs": duration_secs,
        "message_id": mid,
    }
    if synth["provider"] == "edge":
        out_info["rate"] = opts["rate"]
        out_info["pitch"] = opts["pitch"]
    print(json.dumps(out_info, ensure_ascii=False))
    return 0


def cmd_install_gemini_key(args, cfg):
    """Read GEMINI_API_KEY from stdin, validate live against gemini-2.5-flash-preview-tts, save chmod 600."""
    if "--stdin" not in args:
        print("Error: pass --stdin and pipe API key via stdin (never pass keys on CLI args)", file=sys.stderr)
        return 1

    voice_override = None
    i = 0
    while i < len(args):
        if args[i] == "--voice" and i + 1 < len(args):
            voice_override = args[i + 1].strip()
            i += 2
        elif args[i].startswith("--voice="):
            voice_override = args[i].split("=", 1)[1].strip()
            i += 1
        else:
            i += 1

    api_key = sys.stdin.read().strip()
    if not api_key or len(api_key) < 20 or any(c.isspace() for c in api_key):
        print("Error: invalid Gemini API key format (empty, too short, or contains whitespace)", file=sys.stderr)
        return 1
    register_secret(api_key)

    try:
        _, model_info = gemini_api_request("GET", f"models/{GEMINI_TTS_MODEL}", api_key, timeout=15)
    except Exception as exc:
        print(f"Error: Gemini API key rejected ({redact_secrets(exc)})", file=sys.stderr)
        return 1

    existing = parse_kv_file(cfg["gemini_env_file"])
    voice = voice_override or existing.get("GEMINI_TTS_VOICE") or DEFAULT_GEMINI_VOICE
    lines = [
        f"GEMINI_API_KEY={api_key}",
        f"GEMINI_TTS_VOICE={voice}",
    ]
    if existing.get("GEMINI_TTS_STYLE"):
        lines.append(f"GEMINI_TTS_STYLE={existing['GEMINI_TTS_STYLE']}")
    atomic_write_private(cfg["gemini_env_file"], ("\n".join(lines) + "\n").encode("utf-8"), mode=0o600)

    print(json.dumps({
        "ok": True,
        "provider": "gemini",
        "model": model_info.get("name") or f"models/{GEMINI_TTS_MODEL}",
        "voice": voice,
        "env_file": cfg["gemini_env_file"],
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
        auds = r.get("audio") or []
        line = f"[{ts}] ({role}) {author}: {content}" if content else f"[{ts}] ({role}) {author}:"
        print(line)
        for p in imgs:
            print(f"    [image: {p}]")
        for p in auds:
            print(f"    [audio: {p}]")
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
    downloaded_img = 0
    downloaded_aud = 0
    rejected = 0
    for msg in reversed(msgs):
        rec, rej = normalize_discord_message(msg, cfg["media_dir"], source="sync", download_media=True)
        records.append(rec)
        downloaded_img += len(rec["images"])
        downloaded_aud += len(rec["audio"])
        rejected += len(rej)

    total = merge_history_records(records, cfg["history_file"])
    print(json.dumps({
        "ok": True,
        "fetched": len(records),
        "images": downloaded_img,
        "audio": downloaded_aud,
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
            "inbox_file": os.path.join(td, "inbox.jsonl"),
            "target": "assistant:1.1",
        }
        ensure_data_dirs(cfg)

        # 1. Chunking >1900 chars
        long_text = ("line of message content\n" * 120).strip()
        assert len(long_text) > 2500
        chunks = split_message_chunks(long_text, MAX_CHUNK_CHARS)
        assert len(chunks) >= 2 and all(len(c) <= MAX_CHUNK_CHARS for c in chunks), chunks
        assert "\n".join(chunks).replace("\n", "") == long_text.replace("\n", "")

        # 2. Attachment safety (positive + negative: images, audio/voice, path traversal, >20MB cap, bad ext)
        ok_img, p_img, k_img = validate_and_build_media_path(
            {"filename": "Screen Shot (1).PNG", "content_type": "image/png", "size": 1024},
            "1001", 0, cfg["media_dir"],
        )
        assert ok_img and k_img == "image" and p_img.startswith(os.path.realpath(cfg["media_dir"]) + os.sep) and p_img.endswith(".png")

        ok_voice, p_voice, k_voice = validate_and_build_media_path(
            {"filename": "voice-message.ogg", "content_type": "audio/ogg", "size": 24576},
            "1001v", 0, cfg["media_dir"],
        )
        assert ok_voice and k_voice == "audio" and p_voice.endswith("1001v_0_voice-message.ogg")

        ok_m4a, p_m4a, k_m4a = validate_and_build_media_path(
            {"filename": "memo.m4a", "content_type": "audio/mp4", "size": 8192},
            "1001m", 0, cfg["media_dir"],
        )
        assert ok_m4a and k_m4a == "audio" and p_m4a.endswith(".m4a")

        ok_trav, r_trav, _ = validate_and_build_media_path(
            {"filename": "../../etc/passwd", "content_type": "image/png", "size": 100},
            "1002", 0, cfg["media_dir"],
        )
        assert not ok_trav and "unsafe" in r_trav

        ok_trav_aud, _, _ = validate_and_build_media_path(
            {"filename": "../../evil.ogg", "content_type": "audio/ogg", "size": 100},
            "1002a", 0, cfg["media_dir"],
        )
        assert not ok_trav_aud

        ok_trav2, _, _ = validate_and_build_media_path(
            {"filename": "..\\..\\windows\\win.ini.png", "content_type": "image/png", "size": 100},
            "1003", 0, cfg["media_dir"],
        )
        assert not ok_trav2

        ok_big, r_big, _ = validate_and_build_media_path(
            {"filename": "huge.png", "content_type": "image/png", "size": MAX_ATTACHMENT_BYTES + 1},
            "1004", 0, cfg["media_dir"],
        )
        assert not ok_big and "20MB" in r_big

        ok_big_aud, r_big_aud, _ = validate_and_build_media_path(
            {"filename": "huge-voice.ogg", "content_type": "audio/ogg", "size": MAX_ATTACHMENT_BYTES + 1},
            "1004a", 0, cfg["media_dir"],
        )
        assert not ok_big_aud and "20MB" in r_big_aud

        ok_exe, _, _ = validate_and_build_media_path(
            {"filename": "payload.exe", "content_type": "application/octet-stream", "size": 512},
            "1005", 0, cfg["media_dir"],
        )
        assert not ok_exe

        ok_vid, _, _ = validate_and_build_media_path(
            {"filename": "clip.webm", "content_type": "video/webm", "size": 512},
            "1006", 0, cfg["media_dir"],
        )
        assert not ok_vid

        # 3. Mock Gateway MESSAGE_CREATE: wrong channel rejected
        toasts_seen = []
        mock_notify = lambda d, t, n, a=0: toasts_seen.append((d, t, n, a))

        res_wrong = process_gateway_message({
            "id": "2000",
            "channel_id": "999999999999999999",
            "author": {"id": "111", "username": "syuan", "bot": False},
            "content": "wrong channel",
        }, cfg, download_media=False, notify_fn=mock_notify)
        assert res_wrong["action"] == "ignored_channel" and not os.path.exists(cfg["inbox_file"])

        # 4. Anti-loop guard: bot & webhook messages recorded to history, NEVER written to inbox.jsonl
        res_bot = process_gateway_message({
            "id": "2001",
            "channel_id": cfg["channel_id"],
            "author": {"id": "222", "username": "ChiefBot", "bot": True},
            "content": "Chief reply from bot",
            "timestamp": "2026-12-15T12:40:00+08:00",
        }, cfg, download_media=False, notify_fn=mock_notify)
        assert res_bot["action"] == "recorded_only_bot" and not os.path.exists(cfg["inbox_file"])

        res_wh = process_gateway_message({
            "id": "2002",
            "channel_id": cfg["channel_id"],
            "webhook_id": "88888",
            "author": {"id": "88888", "username": "ChiefWebhook", "bot": True},
            "content": "Chief reply from webhook",
            "timestamp": "2026-12-15T12:41:00+08:00",
        }, cfg, download_media=False, notify_fn=mock_notify)
        assert res_wh["action"] == "recorded_only_bot" and not os.path.exists(cfg["inbox_file"])

        # 5. Human message with valid image + traversal attachment -> enqueued silently to inbox.jsonl (zero tmux send-keys)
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
        }, cfg, download_media=False, notify_fn=mock_notify)
        assert res_human["action"] == "enqueued_inbox"
        assert toasts_seen[-1] == ("in", "check this screenshot", 1, 0)

        # 5b. Multiline human message enqueued cleanly to inbox.jsonl
        res_ml = process_gateway_message({
            "id": "2004",
            "channel_id": cfg["channel_id"],
            "author": {"id": "333", "global_name": "syuan", "username": "syuan", "bot": False},
            "content": "line one\nline two",
            "timestamp": "2026-12-15T12:43:00+08:00",
        }, cfg, download_media=False, notify_fn=mock_notify)
        assert res_ml["action"] == "enqueued_inbox"

        # 5c. Discord mobile voice-only message (IS_VOICE_MESSAGE flags=8192, empty content, voice-message.ogg)
        res_voice = process_gateway_message({
            "id": "2005",
            "flags": 8192,
            "channel_id": cfg["channel_id"],
            "author": {"id": "333", "global_name": "syuan", "username": "syuan", "bot": False},
            "content": "",
            "timestamp": "2026-12-15T12:44:00+08:00",
            "attachments": [
                {"filename": "voice-message.ogg", "content_type": "audio/ogg", "size": 19456},
                {"filename": "bad.exe", "content_type": "application/octet-stream", "size": 128},
            ],
        }, cfg, download_media=False, notify_fn=mock_notify)
        assert res_voice["action"] == "enqueued_inbox"
        assert toasts_seen[-1] == ("in", "", 0, 1)

        inbox_lines = [json.loads(ln) for ln in open(cfg["inbox_file"], encoding="utf-8") if ln.strip()]
        assert len(inbox_lines) == 3, inbox_lines
        assert [x["id"] for x in inbox_lines] == ["2003", "2004", "2005"]
        assert inbox_lines[0]["author"] == "syuan" and inbox_lines[0]["content"] == "check this screenshot"
        assert len(inbox_lines[0]["images"]) == 1 and inbox_lines[0]["images"][0].endswith("2003_0_shot.png")
        assert inbox_lines[0]["audio"] == []
        assert "passwd" not in json.dumps(inbox_lines[0])
        assert inbox_lines[1]["content"] == "line one\nline two"
        assert inbox_lines[2]["content"] == "" and inbox_lines[2]["images"] == []
        assert len(inbox_lines[2]["audio"]) == 1 and inbox_lines[2]["audio"][0].endswith("2005_0_voice-message.ogg")

        # Verify zero tmux input-injection calls remain anywhere in chief-discord.py executable code
        code_lines = [
            ln for ln in open(os.path.abspath(__file__), encoding="utf-8").read().splitlines()
            if not ln.lstrip().startswith("#")
        ]
        code_body = "\n".join(code_lines)
        assert ("paste-" + "buffer") not in code_body and ("send_to_" + "tmux_pane") not in code_body
        assert ('"' + "send-" + "keys" + '"') not in code_body and ("'" + "send-" + "keys" + "'") not in code_body

        # 6. History merge/dedup of BOTH human (including voice) and bot/webhook messages
        dup_count = merge_history_records([res_human["record"], res_bot["record"], res_voice["record"]], cfg["history_file"])
        assert dup_count == 5, f"Expected 5 deduplicated records, got {dup_count}"
        hist = read_history(cfg["history_file"])
        assert [h["id"] for h in hist] == ["2001", "2002", "2003", "2004", "2005"]
        assert hist[0]["is_bot"] is True and hist[1]["is_webhook"] is True and hist[2]["is_bot"] is False
        assert len(hist[4]["audio"]) == 1 and hist[4]["audio"][0].endswith("2005_0_voice-message.ogg")

        # 7. Secret redaction check
        register_secret("FAKE_SUPER_SECRET_TOKEN_1234567890")
        red = redact_secrets("failed https://discord.com/api/webhooks/123/abc and Bot FAKE_SUPER_SECRET_TOKEN_1234567890")
        assert "webhooks/123" not in red and "FAKE_SUPER_SECRET_TOKEN" not in red

        # 8. Dynamic Island chat preview sanitization (CJK, style injection, newlines, truncation, images & voice)
        p_cjk = format_island_preview("in", "幫我看一下\n\t直播狀況", 0, 0)
        assert p_cjk == "Discord <- 幫我看一下 直播狀況", p_cjk
        p_out = format_island_preview("out", "搞定了 剛推上線", 0, 0)
        assert p_out == "Discord -> 搞定了 剛推上線", p_out
        p_inj = format_island_preview("in", "#[fg=red]evil #[bg=yellow]alert #{session_name}", 0, 0)
        assert "#[fg=red]" not in p_inj and re.search(r"(?<!#)#\{", p_inj) is None and "##{" in p_inj and "evil alert" in p_inj, p_inj
        p_long = format_island_preview("in", "a" * 60, 0, 0)
        assert p_long.startswith("Discord <- ") and p_long.endswith("…") and len(p_long) <= len("Discord <- ") + 36, p_long
        assert format_island_preview("in", "", 1, 0) == "Discord <- [img]"
        assert format_island_preview("out", "", 3, 0) == "Discord -> [img x3]"
        assert format_island_preview("in", "", 0, 1) == "Discord <- [voice]"
        assert format_island_preview("in", "", 0, 2) == "Discord <- [voice x2]"
        assert format_island_preview("in", "聽一下", 0, 1) == "Discord <- 聽一下 +voice"
        p_txt_img = format_island_preview("in", "看截圖", 1, 0)
        assert p_txt_img == "Discord <- 看截圖 +img", p_txt_img

        # 9. Native Discord voice message waveform + payload + empty-text rejection
        import math
        pcm_samples = [int(20000 * math.sin(2.0 * math.pi * 440.0 * i / 8000.0)) for i in range(8000)]
        pcm_bytes = struct.pack(f"<{len(pcm_samples)}h", *pcm_samples)
        dur_s, wave_b64 = compute_pcm_waveform_and_duration(pcm_bytes, sample_rate=8000, max_bins=256)
        wave_raw = base64.b64decode(wave_b64)
        assert abs(dur_s - 1.0) < 0.02 and len(wave_raw) == 256 and max(wave_raw) >= 200, (dur_s, len(wave_raw), max(wave_raw))

        # Negative: empty PCM buffer never crashes
        dur_z, wave_z = compute_pcm_waveform_and_duration(b"", sample_rate=8000)
        assert dur_z == 0.0 and len(base64.b64decode(wave_z)) == 1

        vp = build_voice_message_payload(dur_s, wave_b64)
        assert vp["flags"] == 8192 and "content" not in vp
        assert vp["attachments"][0]["id"] == 0 and vp["attachments"][0]["filename"] == "voice-message.ogg"
        assert vp["attachments"][0]["waveform"] == wave_b64 and vp["attachments"][0]["duration_secs"] == dur_s

        # Negative: speak rejects empty text cleanly (rc=1)
        assert cmd_speak([], cfg) == 1

        # 10. Default Voice #7 (zh-TW-HsiaoYuNeural, -3%, -16Hz) + --pitch pass-through
        assert DEFAULT_TTS_VOICE == "zh-TW-HsiaoYuNeural"
        assert DEFAULT_TTS_RATE == "-3%"
        assert DEFAULT_TTS_PITCH == "-16Hz"
        cmd_def = build_tts_command("edge-tts", "hi", "/tmp/x.mp3")
        assert "--voice" in cmd_def and "zh-TW-HsiaoYuNeural" in cmd_def
        assert "--rate=-3%" in cmd_def and "--pitch=-16Hz" in cmd_def, cmd_def
        opts_p = _parse_speak_args(["--pitch", "-10Hz", "--rate=-5%", "--engine", "gemini", "--gemini-voice=Sulafat", "hello"])
        assert opts_p["voice"] == "zh-TW-HsiaoYuNeural" and opts_p["rate"] == "-5%" and opts_p["pitch"] == "-10Hz"
        assert opts_p["engine"] == "gemini" and opts_p["gemini_voice"] == "Sulafat" and opts_p["pos"] == ["hello"]
        cmd_custom = build_tts_command("edge-tts", "hi", "/tmp/x.mp3", voice=opts_p["voice"], rate=opts_p["rate"], pitch=opts_p["pitch"])
        assert "--pitch=-10Hz" in cmd_custom and "--rate=-5%" in cmd_custom, cmd_custom

        # 11. Gemini Emotional TTS inlineData PCM -> Opus OGG + HTTP 429 auto-fallback + key redaction
        pcm24 = struct.pack("<24000h", *[int(18000 * math.sin(2.0 * math.pi * 330.0 * i / 24000.0)) for i in range(24000)])
        mock_gem_resp = {
            "candidates": [{
                "content": {
                    "parts": [{
                        "inlineData": {
                            "mimeType": "audio/L16;codec=pcm;rate=24000",
                            "data": base64.b64encode(pcm24).decode("ascii"),
                        }
                    }]
                }
            }]
        }
        g_ogg = os.path.join(td, "gemini-test.ogg")
        g_dur, g_wave = synthesize_gemini_voice_ogg(
            "開車專心",
            g_ogg,
            "AIzaSyFAKE_KEY_FOR_SELFTEST_1234567890",
            voice="Kore",
            request_fn=lambda m, p, k, payload=None, timeout=45: (200, mock_gem_resp),
        )
        assert abs(g_dur - 1.0) < 0.02 and os.path.getsize(g_ogg) > 500 and len(base64.b64decode(g_wave)) == 256

        # Auto-fallback to edge-tts when Gemini throws HTTP 429 quota error
        cfg_gem = dict(cfg, gemini_api_key="AIzaSyFAKE_KEY_FOR_SELFTEST_1234567890", gemini_voice="Kore", gemini_style=DEFAULT_GEMINI_STYLE)
        def fail_429(*_a, **_kw):
            raise RuntimeError("Gemini HTTP 429: RESOURCE_EXHAUSTED")
        fb_res = synthesize_voice_with_fallback(
            "fallback test",
            os.path.join(td, "fb.ogg"),
            cfg_gem,
            engine="auto",
            gemini_synth_fn=fail_429,
            edge_synth_fn=lambda t, p, voice=None, rate=None, pitch=None: (1.23, wave_b64),
        )
        assert fb_res["provider"] == "edge" and fb_res["fallback_used"] is True and "429" in fb_res["fallback_reason"], fb_res

        # Negative: GEMINI_API_KEY redacted everywhere & install-gemini-key rejects missing --stdin
        fake_gkey = "AIzaSyFAKE_SECRET_GEMINI_KEY_99999999999"
        register_secret(fake_gkey)
        red_g = redact_secrets(f"err key={fake_gkey} token {fake_gkey}")
        assert fake_gkey not in red_g and "AIzaSy" not in red_g, red_g
        assert cmd_install_gemini_key([], cfg) == 1

    print(json.dumps({
        "ok": True,
        "selftest": "PASS",
        "checks": [
            "chunking_1900",
            "attachment_sanitization_images_audio_and_20mb_cap",
            "wrong_channel_rejected",
            "anti_loop_bot_and_webhook_excluded_from_inbox",
            "silent_inbox_jsonl_enqueue_including_voice_zero_tmux_send_keys",
            "history_merge_dedup_both_sides_and_audio",
            "secret_redaction",
            "island_preview_sanitization_cjk_images_and_voice",
            "voice_waveform_payload_and_empty_text_guard",
            "gemini_tts_pcm_to_opus_and_429_edge_fallback",
        ],
    }, ensure_ascii=False))
    return 0


def main():
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help", "help"):
        print(
            "Usage: chief-discord.py <send [--file PATH ...] [--stdin | TEXT] | "
            "speak [--engine auto|gemini|edge] [--gemini-voice V] [--style S] [--voice V] [--rate R] [--pitch P] [--also-text] [--stdin | TEXT] | "
            "history [N] [--json] | sync [N] | install-token --stdin | install-gemini-key --stdin [--voice V] | daemon | --selftest>",
            file=sys.stderr,
        )
        return 1

    sub = args[0]
    if sub == "--selftest":
        return cmd_selftest()

    cfg = load_config()
    if sub == "send":
        return cmd_send(args[1:], cfg)
    if sub == "speak":
        return cmd_speak(args[1:], cfg)
    if sub == "history":
        return cmd_history(args[1:], cfg)
    if sub == "sync":
        return cmd_sync(args[1:], cfg)
    if sub == "install-token":
        return cmd_install_token(args[1:], cfg)
    if sub == "install-gemini-key":
        return cmd_install_gemini_key(args[1:], cfg)
    if sub == "daemon":
        return cmd_daemon(cfg)

    print(f"Error: unknown subcommand '{sub}'", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
