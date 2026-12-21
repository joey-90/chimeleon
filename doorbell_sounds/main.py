"""Chimeleon: web UI and background checker for custom UniFi G4 Doorbell Pro sounds."""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import (Flask, Response, abort, flash, jsonify, redirect, render_template_string,
                   request, send_from_directory, session)
from werkzeug.security import check_password_hash, generate_password_hash

import audio
import engine
import images
from audio import AudioError
from images import ImageError
from doorbell import TESTED_FIRMWARE, Doorbell, DoorbellError
from mqtt_bridge import Bridge

APP_NAME = "Chimeleon"
VERSION = "2.3.0-test"

DATA = Path(os.environ.get("DATA_DIR", "/data"))
SOUNDS, ORIG, WAVES, BACKUPS = (DATA / n for n in ("sounds", "originals", "waves", "backups"))
IMAGES, IORIG = DATA / "images", DATA / "image_originals"
for _d in (SOUNDS, ORIG, WAVES, BACKUPS, IMAGES, IORIG):
    _d.mkdir(parents=True, exist_ok=True)
CFG_FILE = DATA / "config.json"

DATE_RE = re.compile(r"^(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
BACKUP_RE = re.compile(r"^[a-z0-9._-]+\.conf$")

DEFAULTS = {
    # connection
    "host": os.environ.get("DOORBELL_HOST", ""),
    "port": 22,
    "user": os.environ.get("DOORBELL_USER", "ubnt"),
    "password": os.environ.get("DOORBELL_PASSWORD", ""),
    "key": "",
    "method": "config",
    "slot": "sounds_ring_button",
    "gui_id": "WELCOME",           # which doorbell screen the image goes on (the idle screen)
    # behaviour
    "volume": "",
    "interval": 10,
    "max_seconds": 10,
    "normalize": True,
    "timezone": os.environ.get("TZ", "UTC"),
    "active": "",
    "active_image": "",
    "device_image": "",            # file name we created on the doorbell, so only ours is ever removed
    # presets and schedules
    "automation": False,
    "presets": {},
    "schedules": [],
    "default_preset": "",
    "quiet_enabled": False,
    "quiet_start": "22:00",
    "quiet_end": "07:00",
    "quiet_volume": 30,
    # security
    "ui_password_hash": "",
    "api_token_hash": "",
    # notifications
    "webhook_url": "",
    "notify_reapply": False,
    # Home Assistant / MQTT
    "mqtt_host": "",
    "mqtt_port": 1883,
    "mqtt_user": "",
    "mqtt_pass": "",
    "mqtt_prefix": "homeassistant",
}

app = Flask(__name__)
app.config.update(MAX_CONTENT_LENGTH=25 * 1024 * 1024, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_HTTPONLY=True)

cfg_lock = threading.Lock()
op_lock = threading.Lock()
state = {"last_check": None, "last_result": "Not checked yet.", "log": deque(maxlen=20),
         "failing": False, "firmware": None, "diag": ""}


# ---------------------------------------------------------------- config
def _secret_key():
    f = DATA / "secret.key"
    if not f.exists():
        f.write_text(secrets.token_hex(32))
        os.chmod(f, 0o600)
    return f.read_text().strip()


app.secret_key = _secret_key()


def load_cfg():
    cfg = json.loads(json.dumps(DEFAULTS))
    if CFG_FILE.exists():
        try:
            saved = json.loads(CFG_FILE.read_text())
            if isinstance(saved, dict):
                cfg.update(saved)
        except ValueError:
            pass
    if not isinstance(cfg["presets"], dict):
        cfg["presets"] = {}
    if not isinstance(cfg["schedules"], list):
        cfg["schedules"] = []
    return cfg


def _write_cfg(cfg):
    tmp = CFG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    os.chmod(tmp, 0o600)  # holds the SSH password / key
    tmp.replace(CFG_FILE)


def save_cfg(cfg):
    with cfg_lock:
        _write_cfg(cfg)


def update_cfg(**changes):
    """Re-read, change and save under a lock, so the background checker and the page never clobber each other."""
    with cfg_lock:
        cfg = load_cfg()
        cfg.update(changes)
        _write_cfg(cfg)
        return cfg


def now_local(cfg=None):
    tz = (cfg or load_cfg()).get("timezone") or "UTC"
    try:
        return datetime.now(ZoneInfo(tz))
    except Exception:
        return datetime.now()


def check_timezone(tz):
    if tz == "UTC":
        return tz
    try:
        ZoneInfo(tz)
    except Exception:
        raise DoorbellError(f"Unknown timezone '{tz}'. Use a name such as Europe/London or America/New_York.")
    return tz


def log(msg):
    state["log"].appendleft(f"{now_local().strftime('%d %b %H:%M')}  {msg}")


def slugify(name):
    return re.sub(r"[^a-z0-9_-]+", "_", str(name).lower()).strip("_")[:40] or "sound"


def _capfirst(text):
    text = text.replace("_", " ").strip()
    return text[:1].upper() + text[1:]


def pretty(sid):
    """Display name for a sound: the name as typed when known, otherwise a tidied-up id."""
    return load_meta(sid).get("name") or _capfirst(sid)


def ipretty(iid):
    return load_imeta(iid).get("name") or _capfirst(iid)


def preset_name(cfg, key):
    return (cfg["presets"].get(key) or {}).get("name") or _capfirst(key)


def clean_name(text, fallback):
    return re.sub(r"\s+", " ", str(text or "").strip())[:60] or _capfirst(fallback)


# ---------------------------------------------------------------- security
def ui_password_set(cfg):
    return bool(os.environ.get("UI_PASSWORD") or cfg.get("ui_password_hash"))


def check_ui_password(cfg, pw):
    env = os.environ.get("UI_PASSWORD")
    if env:
        return hmac.compare_digest(env.encode(), pw.encode())
    h = cfg.get("ui_password_hash")
    return bool(h) and check_password_hash(h, pw)


def api_token_set(cfg):
    return bool(os.environ.get("API_TOKEN") or cfg.get("api_token_hash"))


def request_token():
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("X-Token", "").strip()


def token_ok(cfg, tok):
    if not tok:
        return False
    env = os.environ.get("API_TOKEN")
    if env and hmac.compare_digest(env.encode(), tok.encode()):
        return True
    h = cfg.get("api_token_hash")
    return bool(h) and hmac.compare_digest(h, hashlib.sha256(tok.encode()).hexdigest())


@app.before_request
def guard():
    cfg = load_cfg()
    p = request.path
    if p.startswith("/api/"):
        if api_token_set(cfg):
            if not token_ok(cfg, request_token()):
                return jsonify(ok=False, error="Invalid or missing API token."), 401
        elif ui_password_set(cfg):
            return jsonify(ok=False, error="Create an API token in Settings to use the API."), 401
        return None
    if p in ("/login", "/logo.svg", "/favicon.png", "/favicon.ico", "/apple-touch-icon.png"):
        return None
    if ui_password_set(cfg) and not session.get("ok"):
        return redirect("../" * (p.count("/") - 1) + "login")
    return None


# ---------------------------------------------------------------- sound library
def meta_file(sid):
    return SOUNDS / f"{sid}.json"


def load_meta(sid):
    try:
        return json.loads(meta_file(sid).read_text())
    except (OSError, ValueError):
        return {}


def save_meta(sid, meta):
    meta_file(sid).write_text(json.dumps(meta))


def sound_path(sid):
    if slugify(sid) != sid:
        abort(404)
    p = SOUNDS / f"{sid}.wav"
    if not p.exists():
        abort(404)
    return p


def original_path(sid):
    name = load_meta(sid).get("src")
    p = ORIG / name if name else None
    return p if p and p.exists() else None


def library(active=""):
    items = []
    for p in sorted(SOUNDS.glob("*.wav")):
        sid, meta = p.stem, load_meta(p.stem)
        items.append({
            "id": sid, "name": meta.get("name") or _capfirst(sid), "kb": max(1, p.stat().st_size // 1024),
            "seconds": round(p.stat().st_size / 88200, 1), "active": sid == active,
            "editable": bool(meta.get("total") and original_path(sid)),
            "total": meta.get("total", 0), "start": meta.get("start", 0),
            "length": meta.get("length", 0), "fade": meta.get("fade", 0), "gain": meta.get("gain", 0),
            "v": int(p.stat().st_mtime)})
    return items


def render_sound(sid, meta, cfg):
    cap = max(1, min(int(cfg["max_seconds"]), 11))  # keeps the file under the doorbell's 1 MB limit
    tmp = SOUNDS / f".{sid}.tmp"
    try:
        used = audio.convert(ORIG / meta["src"], tmp, meta["start"], meta["length"], meta["fade"],
                             meta["gain"], cfg["normalize"], cap)
        os.replace(tmp, SOUNDS / f"{sid}.wav")
    finally:
        tmp.unlink(missing_ok=True)
    meta["length"] = used


def add_sound(upload, name, cfg):
    sid = slugify(name or Path(upload.filename).stem)
    ext = Path(upload.filename).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext):
        ext = ".bin"
    for old in ORIG.glob(f"{sid}.*"):
        old.unlink()
    dest = ORIG / f"{sid}{ext}"
    upload.save(dest)
    try:
        total = audio.duration(dest)
        meta = {"src": dest.name, "total": total, "start": 0.0,
                "length": min(total, max(1, min(int(cfg["max_seconds"]), 11))), "fade": 0.0, "gain": 0.0}
        render_sound(sid, meta, cfg)
    except AudioError:
        dest.unlink(missing_ok=True)
        raise
    meta["name"] = clean_name(name or Path(upload.filename).stem, sid)
    save_meta(sid, meta)
    (WAVES / f"{sid}.png").unlink(missing_ok=True)
    return sid


def delete_sound(sid):
    sound_path(sid).unlink()
    for old in ORIG.glob(f"{sid}.*"):
        old.unlink()
    meta_file(sid).unlink(missing_ok=True)
    (WAVES / f"{sid}.png").unlink(missing_ok=True)


# ---------------------------------------------------------------- doorbell actions
def make_doorbell(cfg):
    return Doorbell(cfg["host"], cfg["user"], cfg["password"], cfg["port"], cfg["method"], cfg["slot"],
                    key_text=cfg["key"])


def ensure_backup(db):
    """Keep the doorbell's settings exactly as first seen, before this tool changes anything."""
    f = BACKUPS / "first-seen.conf"
    if f.exists():
        return
    try:
        f.write_text(db.read_conf_text())
        log("Saved a backup of the doorbell's sound settings (first-seen).")
    except DoorbellError as e:
        log(f"Could not back up the doorbell settings first: {e}")


def apply_sound(sid, cfg, volume=None):
    data = sound_path(sid).read_bytes()
    vol = volume if volume is not None else engine.volume_value(cfg.get("volume"))
    with op_lock:
        db = make_doorbell(cfg)
        ensure_backup(db)
        db.apply(data, vol)
    update_cfg(active=sid)
    log(f"Applied '{sid}' to {cfg['host']}")


def notify(event, message):
    cfg = load_cfg()
    url = cfg.get("webhook_url")
    if not url:
        return
    body = json.dumps({"event": event, "message": message, "doorbell": cfg.get("host"),
                       "time": now_local(cfg).isoformat(timespec="seconds"), "app": APP_NAME}).encode()

    def send():
        try:
            req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5).close()
        except Exception as e:
            log(f"Notification could not be sent: {e}")
    threading.Thread(target=send, daemon=True).start()


def _ok(message, event=None):
    state["last_result"] = f"{now_local().strftime('%H:%M')}: {message}"
    if state["failing"]:
        state["failing"] = False
        notify("recovered", message)
    if event:
        log(state["last_result"])
        if event == "switched" or load_cfg().get("notify_reapply"):
            notify(event, message)


def _fail(message):
    state["last_result"] = f"{now_local().strftime('%H:%M')}: {message}"
    log(f"Check failed: {message}")
    if not state["failing"]:
        state["failing"] = True
        notify("failed", message)


def _check_sound(cfg, want):
    sid = (want or {}).get("sound") or cfg["active"]
    if not sid:
        return None
    vol = want["volume"] if want else engine.volume_value(cfg.get("volume"))
    if not (SOUNDS / f"{sid}.wav").exists():
        raise DoorbellError(f"The sound '{pretty(sid)}' no longer exists. Choose another or fix the preset.")
    data = (SOUNDS / f"{sid}.wav").read_bytes()
    with op_lock:
        db = make_doorbell(cfg)
        if db.matches(data, vol):
            return f"The doorbell has '{pretty(sid)}'.", None
        ensure_backup(db)
        db.apply(data, vol)
    if sid != cfg["active"]:
        update_cfg(active=sid)
        why = f" ({want['reason']})" if want else ""
        return f"Switched the sound to '{pretty(sid)}'{why}.", "switched"
    return f"The sound had reverted, re-applied '{pretty(sid)}'.", "reapplied"


def _check_image(cfg, want):
    iid = (want or {}).get("image") or cfg["active_image"]
    if not iid:
        return None
    p = IMAGES / f"{iid}.png"
    if not p.exists():
        raise DoorbellError(f"The image '{ipretty(iid)}' no longer exists. Choose another or fix the preset.")
    meta, strip = load_imeta(iid), p.read_bytes()
    with op_lock:
        db = make_doorbell(cfg)
        if db.matches_image(strip, meta["frames"], meta["duration_ms"], cfg["gui_id"]):
            return f"The screen shows '{ipretty(iid)}'.", None
        ensure_display_backup(db)
        name = db.apply_image(strip, meta["frames"], meta["duration_ms"], cfg["gui_id"], cfg.get("device_image") or None)
    update_cfg(device_image=name)
    if iid != cfg["active_image"]:
        update_cfg(active_image=iid)
        why = f" ({want['reason']})" if want else ""
        return f"Switched the screen to '{ipretty(iid)}'{why}.", "switched"
    return f"The screen had reverted, re-applied '{ipretty(iid)}'.", "reapplied"


def check_once():
    """One pass: work out the wanted sound, image and volume, and send whatever differs."""
    cfg = load_cfg()
    if not cfg["host"]:
        return
    want = engine.desired(cfg, now_local(cfg))
    if not ((want or {}).get("sound") or cfg["active"] or (want or {}).get("image") or cfg["active_image"]):
        state["last_result"] = "No sound or image has been chosen yet."
        return
    state["last_check"] = time.time()
    messages, events = [], []
    try:
        for part in (_check_sound, _check_image):
            r = part(cfg, want)
            if r:
                messages.append(r[0])
                if r[1]:
                    events.append(r[1])
    except DoorbellError as e:
        _fail(str(e))
        return
    event = "switched" if "switched" in events else ("reapplied" if events else None)
    _ok(" ".join(messages), event)


def checker_loop():
    while True:
        time.sleep(30)
        try:
            minutes = int(load_cfg()["interval"])
            if minutes > 0 and (state["last_check"] is None or time.time() - state["last_check"] >= minutes * 60):
                check_once()
            bridge.publish_state()
        except Exception as e:  # never let the thread die
            log(f"Checker error: {e}")


def status_dict():
    cfg = load_cfg()
    return {"active": cfg["active"], "active_image": cfg["active_image"], "automation": bool(cfg["automation"]),
            "last_result": state["last_result"]}


bridge = Bridge(get_cfg=load_cfg, get_sounds=lambda: [s["id"] for s in library()], get_status=status_dict,
                on_sound=lambda sid: apply_sound(sid, load_cfg()),
                on_automation=lambda on: update_cfg(automation=bool(on)),
                on_check=check_once, log=log, get_images=lambda: [i["id"] for i in image_library()],
                on_image=lambda iid: apply_image(iid, load_cfg()))


# ---------------------------------------------------------------- image library
def imeta_file(iid):
    return IMAGES / f"{iid}.json"


def load_imeta(iid):
    try:
        return json.loads(imeta_file(iid).read_text())
    except (OSError, ValueError):
        return {}


def save_imeta(iid, meta):
    imeta_file(iid).write_text(json.dumps(meta))


def image_path(iid):
    if slugify(iid) != iid:
        abort(404)
    p = IMAGES / f"{iid}.png"
    if not p.exists():
        abort(404)
    return p


def image_original(iid):
    name = load_imeta(iid).get("src")
    p = IORIG / name if name else None
    return p if p and p.exists() else None


def image_library(active=""):
    items = []
    for p in sorted(IMAGES.glob("*.png")):
        iid, m = p.stem, load_imeta(p.stem)
        if not m.get("frames"):
            continue
        items.append({
            "id": iid, "name": m.get("name") or _capfirst(iid), "frames": m["frames"], "still": bool(m.get("still")),
            "seconds": round(m["duration_ms"] / 1000, 1), "kb": max(1, p.stat().st_size // 1024),
            "duration_ms": m["duration_ms"], "active": iid == active,
            "editable": bool(m.get("src") and image_original(iid)), "total": m.get("total", 0),
            "start": m.get("start", 0), "length": m.get("length", 0), "fps": m.get("fps", 12),
            "fit": m.get("fit", "cover"), "v": int(p.stat().st_mtime)})
    return items


def render_image(iid, meta):
    tmp = IMAGES / f".{iid}.tmp"
    try:
        r = images.convert(IORIG / meta["src"], tmp, meta["start"], meta["length"], meta["fps"], meta["fit"])
        os.replace(tmp, IMAGES / f"{iid}.png")
    finally:
        tmp.unlink(missing_ok=True)
    meta.update(frames=r["frames"], duration_ms=r["duration_ms"], bytes=r["bytes"], still=r["still"])


def add_image(upload, name):
    iid = slugify(name or Path(upload.filename).stem)
    ext = Path(upload.filename).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext):
        ext = ".bin"
    for old in IORIG.glob(f"{iid}.*"):
        old.unlink()
    dest = IORIG / f"{iid}{ext}"
    upload.save(dest)
    try:
        total = images.probe(dest)["duration"]
        meta = {"src": dest.name, "total": total, "start": 0.0, "length": min(total, 5.0) if total else 0.0,
                "fps": 12.0, "fit": "cover"}
        render_image(iid, meta)
    except ImageError:
        dest.unlink(missing_ok=True)
        raise
    meta["name"] = clean_name(name or Path(upload.filename).stem, iid)
    save_imeta(iid, meta)
    return iid


def delete_image(iid):
    image_path(iid).unlink()
    for old in IORIG.glob(f"{iid}.*"):
        old.unlink()
    imeta_file(iid).unlink(missing_ok=True)


def ensure_display_backup(db):
    f = BACKUPS / "first-seen-display.conf"
    if f.exists():
        return
    try:
        f.write_text(db.read_lcm_text())
        log("Saved a backup of the doorbell's display settings (first-seen-display).")
    except DoorbellError as e:
        log(f"Could not back up the display settings first: {e}")


def apply_image(iid, cfg):
    strip, meta = image_path(iid).read_bytes(), load_imeta(iid)
    with op_lock:
        db = make_doorbell(cfg)
        ensure_display_backup(db)
        name = db.apply_image(strip, meta["frames"], meta["duration_ms"], cfg["gui_id"], cfg.get("device_image") or None)
    update_cfg(active_image=iid, device_image=name)
    log(f"Applied image '{iid}' to the {cfg['gui_id']} screen on {cfg['host']}")


def apply_preset(preset, cfg):
    """Apply a preset's sound and/or image right now."""
    did = False
    if preset.get("sound") and (SOUNDS / f"{preset['sound']}.wav").exists():
        apply_sound(preset["sound"], cfg, engine.volume_value(preset.get("volume")))
        did = True
    if preset.get("image") and (IMAGES / f"{preset['image']}.png").exists():
        apply_image(preset["image"], cfg)
        did = True
    if not did:
        raise DoorbellError("That preset has no sound or image that still exists. Save it again.")


# ---------------------------------------------------------------- backups
def list_backups():
    out = []
    for p in sorted(BACKUPS.glob("*.conf"), key=lambda p: p.stat().st_mtime, reverse=True):
        out.append({"name": p.name, "kind": "display" if p.name.startswith(("first-seen-display", "display-")) else "sound",
                    "kb": max(1, p.stat().st_size // 1024),
                    "when": datetime.fromtimestamp(p.stat().st_mtime).strftime("%d %b %Y %H:%M")})
    return out


def backup_file(name):
    if not BACKUP_RE.match(name or ""):
        abort(404)
    p = BACKUPS / name
    if not p.exists():
        abort(404)
    return p


# ---------------------------------------------------------------- web
FAVICON_32 = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAAET0lEQVR4AcRWXWyTVRh+zun/z/pLx7qxMRhjMRg1dk3BnxgTIqIkxotpBgbQoVCsCd54oQkREr3TKxZrgvHGKxNCkASV+HMH/k0IUwFho8ucsv6srZOt3U8/z3u6fWnFln4rg+57z3l33vd9nue8Pd9JOUo/Bw647OFXD9n3R74U83jD/ohyO4ywFjAPQXCUUqoCrOHIVvvM3K+MsYMMeELMjaWJ9fiEtYB5kDiIaxFPCrDti2zRMZwSSc2LgeWaiYO4FkVwhMNuxvDxchFWwuUMR9H3uofbwHcJAf5KidXW3922GWTVcirFqBM248xOIYRtrJRUbf3BVX7sCj0gjfxquZViDGwjZ0zRLMCk10F0Dd/HxqQRgVGvp0mTEbc4hGx1rVVWowHviLZfeus1fPbKDoTaW6Sd3LsDF9+M4O2tj8Oo1yKErRYCUNPHYtDj+J5e7BZtN+pvJjGL+MsPBfDpiz3Q8ZphUZbpdDgqinlj86O413/rqyHY1oLww90VcZwNDWUxVcCGrvXo6+3FCo+nLIH+cZhM2Bm8n9yabK8QIA7XTbkrvF70bd+Oe9Z1qrGiAHGiNnUHkfk7i2Q6jVZzXk0g57HOdlCLya/FPDYrAq3ldxphpgR2dnISoUAA8hQDxa+geeVKOOx2nP1xAM/4UjjVfblMRJvHKVK1PaVf1xpzTmJu8ybx3cBP8Lic8Pt8ElB2wN/YCEVRcGnoKva0JpCe1WEsZ5AJNJj+59DRejVz2yxqeCRnREZg9q1K4PLQsFxvEpsmRwpoEgImMhmY2RzaLXl8kXChUGwO5dRthHU65USHLQ+jkkc6m0VTY0kHOONg9MeKXAqUorMMo2i07LaO6yQ6pzGVScPldGCqoEds2oQnfVmx/wKFpHmtVjlrGUpruOjnFm8GQzdMyMMAt9MpDzvhSQHDIyPgnGP9mrU4OuqDxzCPFvMsxdHp8+KF4H3S1zJQDdVSTZtlBk5DAR/94UPX2g4wxjAUu0YhsVExXY/HMZ5I4pFQECcSHjx/bh1GcyZ5ox3peRp6LnWKzNofqqFaHeeITZsl5smkF5uCAYz9dR2JZEqCqcgDFy7A5XDC6/bgtxvFltMuSl8nWaFhoFrCoBLC9Hk9kuPnXwZpSZoq4OLVK/jk2DGkJiZkgIbf4ym89+2ZuowwCIuMdk0cV4aLryKtqQLoBYgnk7Sm2tlro3j/mzN1GWGogML5L4cqQMTuyrMkAV36OHrMg2VGa0vZwZIE2DGD5yyDZeZm00vhBxd33rjWynNzzfgq34FUwSLta+H/MNuqFYbu23EuxvNaKwvi+vhwKoR92WelRYVPa1pxiFt0QNEsQDNRhQIFynk+r8xHRTwj7E4/GeLmuWg0hoLy0p1mB1N2E7d8Cyaj/cfnFTylAH8utxDiIK7J/v4TxCUFkDP1wZHP/zHqN4hfRodF0mkxx2m9XqN6wlrAPEwcxEXrZP8CAAD//4oCKJoAAAAGSURBVAMAfiS9nkQaPEsAAAAASUVORK5CYII=")
FAVICON_180 = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAALQAAAC0CAYAAAA9zQYyAAAQAElEQVR4AexdCZwUxdV/NTN7zbH3wi57A4uAyCmooKKGQ1BRPyDxvgHZBTUmJjHJZzCXudRPOdaYxGjMp1FMfmo0iRhRAyox3oCwwHIv7C6wsOx9zHTem2WW2d3uqu6emZ2ZnZrf1HR11XuvXv3rP93V1dXVFgjjx1FaOt5ZWrrAuXTZcsfSsp+6Sst+j/F/OJeWfe4sXVbrKl2myBB5GFDbUBthe/3dtXTZUxj/CbbjMuedy+ZTm4aRUtC/hF64MN5x57LZCMhqBGG/BSyfMrCsZQwetzB2PwC7BeOzGWNjGUAWyE9EIkBtQ20EwC4FBrdi/LsMLCuZBV6iNsWD0j5s31WOJWUzYfHiOOjHT+gJvXRpGh59b0YS/9mVNeiYxQL/QEBKEYT8fqynLKofEWAMChhjZRYrW+eyxh1Bcj+PR+5rAbkQajdCRmjX4sWZztKyx5xgrcaj79NI4v8BYE6Qn9hCgLEUJPc1eOR+jriAB7b/cy5fHrKzb/AJXVrqxH/kg2CL28OA3cUYxMdWC8raaiFAXGAAd7NOTyVy5AG47TaXlqzZdItZxT561D9eWnaPEyy7GWMPAMijMUTUJ4KcYcyFHHnQmWhHYi9bDsidYHkXOKFXrLBQHxn7xzuwa/Eo/gNDdjoJVqWlnchAgLjCGDzuyhxU4Vi67AZALgXqWWCExlOGs+boG0jkpwFYIciPRMAMAowVWRg8i1z6GyxfngwBfEwTOrGsrBBPGR/iP2xGAOVLVYlANwLIpdnOTuWDxGXLirsTDUZMERqHYMbHKfAxnjJGGixPiksEuAggqUfb3MqH9rKyiVxBjUzDhMY7Q/OYwt4DYBkgPxKBECDAGMu0eGCD686yq42aN0Ro19Ky+xVQXsYC7UYLimR56VvkIUAcUxj8GQcc7jPinW5CYzdjlsLYj7Eg7GkYKULKSgTMIUBcw/Az5N6lei3oInTCkrtK8E7PWmSyLnm9hUs5iYAIAeKcRWF/SigrGyGSpXwhQekWdrzV/RoKBzScgvryKxEwhwBjKfEeeFXPkB6f0CtW2MAa/zIA0/XvAPmRCIQKAcbOcHUqf8KbLzZeEVxCO2uPrAIG03gGZJ5EoN8QYDDHy0lOgZqEpo44A7aEoyuzJAL9jgADtoS4qVWwOqHxnjpTLA9rKcl0iUA4EUBu/lKrfFVCO2prb2IMRmspyXSJQDgRQG6Ocd5Zdo2aD30JvXBhvAXYCjVhmSYRiBQEkNQP4ahHQm9/LL0TXFmD7wU5cw7kJ8IRYKzI5Va+3tvLHoSmMWcUuB+D/MYaAtFZ3/t7P87Vg9CKLe7HWC95AwVBkN+oQCAZ3J4f+XvaTWhnaekoUOAO/0wZDwyBCXk5UHrBFFjz1cu9geKUFphVqd0DAeQszc33pXUTGhTLdMaY1Zcht+YRSElMgIevmg2vLbkevjfrQrjyrJHeQHFK++WVs8CREGe+AKnZjQBx1uZhc3wJpwnNFN0zmnzKctsXgfOK82H98lvhmkln9c08lXLd2WNhXenNcP7QglMpchMQAn7c7SL04sVxDNjFARmVyl4Ebpw8DrKTxcuPFKWnwvzxcqjfC1qAP0yBi3wrNHkJ7bDZvgIA8mIQQVD56k7KTUmGeWPO0C2/YPyZkJ8qYdcNmJYgYymnOAxeQuPR+SotWZmuH4FpQ/OBMaZbwYKy1EXRrSAFNRFgwLwc9hIaFDZPU1Jm6EbADDnN6Oh2KKYE2RVUXUvS0uXn4oEih3ZkCAyBBBt3qq6qcTM6qoZiPJEBDCEuW6ygjI9xLIJW/a3VtYZtmdExXEiMKBCXLcAgO0bqG/JqfnnYOKHN6IS8IlFaAPY0Ui0AinlCR2nFQ+X2hsr9sGnvAd3mP9x3EEhHt4IU5CKgAGRb8IIwlSslM3Uj0OnxwOI//RUOnjgp1KmqPwm3P/8qkI5QWAroQ0AhQiOr9UlLKT0INLW3Q+mLr8H6nXs0xd/ZuRfueP4VaGpr05SRGaYQSLUw2eUwhRwpDctM997tWzHnYnj5jmvh028thcoH7oFXF18Hl5Rorzd4UUkR/P3OG2H3D77u1fnL7dfAA5deBFePGwXFGWlkWgZzCGRbFMZkl8MAeEMz07wTjj66bwn86+7b4PH5c2HR1EkwuTAXBrkcBix1iZLOOUV5sGTa2bBqwWWw8Z7bYdM3FsF9X5kGBWkpXULyVx8COMCBF4WQCvIjRIDmXby+5AbYcPft3imhOckuoY5ZgfzUFLjnovPgg3sXAR35544uMWsqaHpRYoi6HJAQJc6Gxc3rzx7rPWLSkXh8Xv8PCNGR/zfXXgn/uutWoLkfYQEhSgplAAl0hI4Sd/vXzZkjh3mPxr+4chbQEbN/S+9b2rCsDHhs/hxYv+wWOLtgSF8BmeJFQBLaC8Ppn2yXE/5403x4+vqrYSj2l0/nREbsjMGZ8Mqi6+DxBXMhzZ4UGU5FkBeS0H6NMWdUCbyDp/aLOSMUfuJhjc4fNxreXn4LTC3OD6sfkVa4JPSpFqHHon573ZXgSoyeS4ospwPW3vY1+NaM80/VQm5intCuhHh4CUlBj0WZo0P4te6efi48dd1VEG+1ht+ZMHsQ04QejP3l1xbfAANhTvLsUcPhxVu/Cs74+DBTKrzFxyyhk+Js8MKtC2H4oPTwtkAQS6chvqeuvwosDAewgmg3mkzFJKGpvekUXYJDYdHUWHp8nTa0AH4+b6Ye0QEpE5OE/v7s6XDh8KIB2aBUKboeoKfPKR5rIeYIPQtvmNw5bfKAb+cfzr0ERmfH3mvXQ0roSGNNXmoyrFxwWaS5FRJ/4m1W78iHIz62VmiKKULTbDYnDtOFhEERaDQ/LQVoamsEuhYyl2KG0DSxh0YBQoZkhBqm/nQsdT2CSuiM9HRIjMA7bXTa/cGl0yOUcqF36+fzZoW+EBMlEFeIMyZUNVWCQuipkyfDouuvh5sXLoTSm2+B+ZdfBsmuyFniipaxTXfYNUEY6BkT83Ng3piREVPNFJcLFlx+uZcrxBnizrmTJgXFv4AJffG0aXDuxIngcjq7HSrMzYOFSOrExMTutHBFEm02uOO84IAVrjoEo9zl088JhhktG7rTk5KSYMEVV0BBbm63DnFn6tlnw/SpU7vTzEYCIvSQwdkwYcwYUPukJCdr5qnJhyrtxinjIJYuBLVwpH70+XjTRSu/v9InnnUW0BFarbxJmJebE9hDFAEResaFF6j51Z12xtBh3fFwRehZvXCVHWnlLpp6dthdKikeyvXhkvMDmzlomtAT8N+UiReBPO8UReFlhzzvwmGFEMpn/0JegSAXcHFJEWQ4wv1QgIdbq6z0DBh/5plcGV6mKUInJiYB9Xl4himvqqaaNmELNFQXtsIjsGCrxQJXjx0VVs8O1dQIy6dBBhoBEQqqCJgi9AVTJkOCjmmKn27ZolJk/yQlxtlg7pkj+qewKCrlqjAT+pPNYk4kJiTAtMlTTKFqmNDUzRgzUjwEtHn7djhWV2fKqWAoTc7PBZoiGgxbAdmIMGV6C1c4L5KPHjsGW7ZtF6IydtQoSE8zvuiOYULPnD4dGOPPt21rb4cN//630OlQCkwuOj0sFMpyotH2lMLwYvOvDz8E4ggPO8YYzLjA+AWiIUIX5uVBzqBBPD+8eR989BG0trZ64+H6mVIQ3kYLV731lDs5zNi0trbApo8/FrqalzME8oYMEcr5Cxgi9NhRo/11VeN1x0/AJ2HsO/ucmphnDAifXixsJ+TlhL2an2zeDMfr64V+jBst5py/Ed2EttuTYHhxkb+uanzdu+8CcIbrchPb4e7Cw/DXSRWwfvJW+GHJAShIDO7RnIbq5IstVZvHmzgsK/iPnVEb/qRkv7dNX520He4qOAxDErRXV6Uh3bc2bvD6w/sZXlQEiYn67zjrJvTYkaOEfeeq6sNwiDNUV5jYBs+N2wl35B+BoqQ2yEpww9WDj8MzY3dDTkI7r16G8ooyUg3Jx5pwjssJVgv/OsgIJnlI3D+MrYR5g09427Q4qR0WFRyBZ8dVAuVp2dp/sAr5UqOV7U23Wq1wlo5BCK8w/ugjNHbQx+kY7OYN01nAA4+O2gvpcW4s1vvt/smM74T7hx7q3g80UpQuCc3DkDEGwVy297vDDkFGfN92HYTt+tjofUBtr+XPZ1vFw3hjsduh9xadLkIPKygEh50/W62puQV27tmr5TdcP+QYlDi0T0EXpddDkqUvKJoGORnU5eBkyyxEIDclOLMhHVY3XJDegBbVvyMcrXBtzjH1TEytqNwNLa3avEAR79yP4nx9K0TpIvRZo0eRXW74HP9pikf9tmZGfAfcVcS/a8gYg3iLwi1Db6ZccEWMVLojOLfA9bTZssJqPIJ3qDpFnCHuqGb6Jeq9OLT46ahG4/COm+jf4UEif75tm6o+JX5vaBUkCsha12GFhk6hO2ROGGzW4NgRFhTFAmlJwSF0I7bZCWw7HhROmwLfLtLuUn66dSuOI/APZsUFBUD9aV45lCdseZoiyhj/AqKishJaWlrIXp8w2tEMMzPFL9F57lAm9rKF7vSxr5YQJwmtBkuPtDS7/pGDHoq9djoUCzx/OKNXat/dOYPqYYRdnSPEnR27d/dV8kuxWCyQM3iwX4p6VMig3BzxmGXF7kp165h6U+5R/OV/q9vi4OmqLL6QzA0qAq6EhKDZ+93BQXC03cax15V1Y+6RrojKr4jQpJKng4tCQusxcqCqisrrE9JtHTA7Szx4vmJnHrR5hK70sS8TzCMgOOkaMkxt9+PKXKHO5XiUzohT70sfOKTOIX+juTom/3NZxPAwP0RwmK89egw6Ojr9y+2O34RHZxvj943WH3PBeydc3ToyEp0IvHUsBTbU8duRuHBtjvoZuxVHOo7VHedWPndwNhAneUJcQucMGgzUd+EZOHBYu7N/dbZ4tt1je8VdGl75Mi9yEHh4b7bQmSsGndCU4XGJlGw2G2RnZlJUM3AJnalj+t7BQ+qELra3gtpNFH9PPq23w+6WRP8kGY9iBCqbk+Dzk/z7FUMSOzSnOhzQ4JI/JBkCTnIJbbeLh3aqDh/2L687Pi21sTuuFXmxWnx1rKUr0yMTgRcOpwsdOy9NnRt6+tF2wQ0+LqEdAmW6O9iq8Xrf89K07x5RjT3YtV53VL5YkrAYSOHtuhSgtuXVaWqqOjeoHy26a2gXjJ9zCW1P5B+hWzlznkc61MccfRX9sjEJ2nEM07cvtwMDgUa3FSqa+Lw5A2+Ha9W2hcMp0hEdZPmEFqw21NKmNe1TgSyN4RlyisKu5uCNg5I9GSIHAVHbDopXH7qjGrRqcopyAexJ/D46l9COJP4FWysOtXQV0/M3M65TONW0Bm+m9NSSewMFgVpB28Yh61JtnarVbdHglE/YYedzEk37RPtuXY7Ty3v1zQXQOkJnJWj/A312atpj++U2PhwG4ramPU5Yrax4dUKH9Agtmgyi9aBjnOBmCtW2nAi5eQAADnVJREFUU+HPDyEZGaITAT1ta7Ooz8xs0xhk8CGRKLhlzz1Cu938+ckJ8er94PoO8X19l1X9H+pzHEDGohUBl5XPG6pXvcYMvXjBei/tHfyzP5fQNCxHhWsFu8azXvWd4hdAumzq/1CtsmR69CDgsokJ3aDBEdGwHM3M4yHBJXRzazNPF5I0Ouh6CF1k5z+lwC1YZkY0AsVJ/LalB2Qb3OpncbtgqLi5RWtkrQsSLqFbBGOCdo0jtAJMOFn/3BT1u0VdbsnfaEZgUkoT1/36TnUyk5LoCN0s4CSX0KJ/QxLn37SriT+8khrnhqIk/r+NKihDdCFQYm8Falue1zs53HDY+TdlmjUeJPGVZ/FF1LYtgsN7AnbgHQ6HmipsOJGsmu6fOCuz3n9XxgcAArMz+VNAqYobe08XpkQMya5k4WNWtOoSimp+uYSuOyF2Lj9niKrxjcf5Y9ikdG3OMbDqGOIjWRkiHwFqy6/liKcMb6hTP9jl6ZjAf+w4n5NcQmvNpPOHVuspgm2NdqAHX/1le8dpPY6ZGcE/Stss4lGW3r7E2n4oMLo08wSIuhu17TbY2azeHc3LFs+NP3iYv3qAhdeQtPaY6MIwj/Oc1ys1aTzz3rzSghqwQfCG8LJdTlg43th6aF5HYuyHMCKsglVtasOyAj7ZqKxXOZzIHcIndFNzM5xs4D9wzSU0OSCao0oTrhM13k34/4eyQHTXqNjeBvSoFpUVjPDY/DngiKG3xZrFjDAirMzq99a7Nf8o5Cfxb3oQF56tyuyt6t2325MgLSXFG9f62X9I/NyhkNAHD4n/dXka/Wi6p7/uqHp/yd/pO/EonR3f7p9kKv61CWPg/GGFpnRjUYmwIswCrTu13ZL8GqGZ14+kQl2n+jyPvGz1azF/o1U6uCgmdLX6Eyn+BY0Yqv1mo6cOipcnSLIqQF0Pf5tG4/QynBVzLzaqFunyIfePMCPsAimorLAaEgQLCZH93+3X5sKIYdocIl0KB3VwUUjoo3V1wtXWidB0yqBCe4eKJjv87Qj/VEI6lw06DvHMfF/6kavnQHKi+twSsi+DOgKEGWGnnitOTbK4gffgq8/CyzWpsKdV/WKQXsZZUlzsE1XdtrS2QZ1ghIMUhYQGRYEdu/eQrGagJ8PPGqm9/t1DlUNAtFxUPHqSZDVH6AXjz4QZZ4j/4ZoViPEMwo4wNAODHdvMyviax9qt8Ivd2l0Keo0bY3wjOzmLGfmXjjTy31WPb/7yS/UMv1RyCjScOoH9JtFCJI2dDJo6dbnjVyoAnS5/dNklPdLkjnEECEPC0qhmQ6cVmtz8dntwVx5ozd2gdTb0vBlC71sh+J6cql31kVqgrsepXdWNw24HWm1dNRMT3ziaCm9xLhBfrU2DTtDlDlo7/aXTJZ02T6fImBkECEPC0qguPRf6eq32etx/x+4mPTirZXcEdjUcOMKhlU/ph2prdHU3SFY3g/T8Q7xHabKqEb6zIx82NyT1yaW0h/don5L6KJxKoJdI0uny1K7cBIgAYUmYGjXzyz05qu1Ka3R8H9ucZ2/8GPFbY/X0EHxl6Cb09h07oUMwuZresM97a1Grxwo3fjEclmwthpeq070Xi9/fkQc3fzHM8BPgGY4koNOkryJyGxwECFOjXQ9qV2pDass38Ij84uF0WLS5GG76Yii3XYkruYK7g/RU1LZd2ouB9q61bkJ3ujthS0VFb/0++7OmX4hdae0Ovlth8P5xF1C/6tsVhfBKbTrQkqx9DAkS6PSYJjhVCUzIbBUECFPCViWLm0RtSG35TWzTH1XmwaZ6F97/1aaXxWqFWRdN59qkzC3bt4NH8OQUyfmCdok+Cb/tp1s2++2pR1OTU+CcCRPUM4OUesWYM+SoRpCwVDNDXQ/CWC0vWGnnIkdSXclCc59t3SqU8RcwROgT9Sdhh47hkykTJ3rfi+FfULDiqUmJ8NAVM4JlTtrRQIAwJqw1sgNKpmmiU5DQIiPbdu2E+pP8uRu9bRgiNCmvf+996BScAmx4OqFXKJN8sMND82YAnRaDbVfa64kAYUxY90wNzt7s6dOFq9rS9dq7H2wyXKBhQjc3N8OmTz4RFkQXiMNxSEYoaEDgKyOKYd6YkQY0pGggCBDWhHkgNnrrlgwdCvm54hGtDz7+GIhrpG8kGCY0Gf8QCX1CMI2P5ETDeCSjN9Dpz8zFil77Uk4dAcKcsFfPNZ46Qccw3XHs2n70+efGjaOGKUKjHryDXQ/a8oLLyV/RnafbO++BORdBppO/rllvHbkfOAKEOWEfuKUuC8lO8YXg+o0bu4RN/Jom9O59+2DPgf3cIkXLOnGVe2WOyR7UK0Xu9hcCwcS+pY2/Ku2uvXtg38EDpqtmmtBU4tvvvQe81ZW2bhePW5MdGWIHAR4naLBh/cb3AgIjIELTMN66d95VdWDvgQOwuWK7ap5MjF0Evti2DYgbvRFQFAXeeOcdaGzir+nRW6/3fkCEJmM0VvjSa6/B1h07gOasHqk7Bhv/8x94Zd06oNfekowMoUIg+ux6PB4vN95HjhxFrhBniDsvvfY6VOzaFXCFAiY0ebC/qgreePttKH/maXh27UtAoyDuTrkYI2EjQ18EiBs09PsH5ApxhrhzQMfzgn0t9U0JCqH7mg1+yn2vrIMFT70gQxgwIOyD36KhsRg1hP68qho+2HNAhjBgQNiHhn7Btxo1hA5+1aXFgYiAJPRAbNUYrtOAJXQMt2lMV10SOqabf+BVXhJ64LVpTNdIEjqmm3/gVV4SeuC1aUzXSBI6ppt/QFS+RyUkoXvAIXeiHQFJ6GhvQel/DwQkoXvAIXeiHQFJ6GhvQel/DwQkoXvAIXeiHQFJ6GhvQZ7/MZgnCR2DjT6QqywJbaB1rYobVjj/2a+ByjTgYsyLSkIboICbWaHIWgdnxtX2S6CyqEwDLsa8qCS0QQqcUPou2G7QhG7x/ixLt1MRLigJbbCB9rrFb8c1aFJTvD/L0nQiyjJildCmm+mzjhzTukYVP2zPM6oS8/KS0AYp8AUSmhZFMahmWJzK+KxDvEqnYcMDXEES2mAD1yl2eL+j0KCWcfF32odCM8QbV4xxDUloEwT4Y/MEaPbYTGjqUyHbz7aE9rUe+jyJPilJaBNtdlRxwG+ap5jQ1Kfy6+ZzoEFRf42wPguxK2UBRamP3eqbr/nGjiJ4uUX7ddBmLZPN/ujSmPUvovWQy3SEru7hpNzRjcBzrePhy84s3fIiwU/ac4BsiuRkvjoCCrC9FvyRhAZzH8QOftAwE55smgxuxZwN0upQGJQ3TYGHmi4GBRglyWAOgWoLA2WvOV2p5UPgzfYSuOfk5fBBez724BRfsnBLQ3ObUOfek5fB+vbhQnkpwEcAuVxt8QDIIzQfJ1251Z5keKTpAvhmw2WwtmUMVHamqZKbSLwb815qOdMr+zDqkK6uQqQQFwHisuxDcyEynrnfnQovto6F7zTMgWuPXwNLT1wJ3zk5yxsoTmnfxrwXWscByRovQWpwEMAuhyKP0ByAAspyMyvQEF+lOxMoUJzSAjIaROWBZoohly3Mwz4baBWT9YlNBIjLloYnV23Hzl5FbEIgaz1gEFCUCuIy9aFBYewfA6ZisiIxiQBeEL5MFe8iNHgkoQkNGaIWAaZ0HZS9hG46cmQ9djvkLfCobc4YdxxveTd62t8jFLyEhrVr2xXoYjglyiARiCYEvNx98skO8rmL0BhTmOx2IAzyG40IKIq3/0yudxPa4/G8iXexFEqUQSIQLQgQZxvjLH/z+dtN6JYnnqgCBk/6MuRWIhAVCBBnV6486fO1m9DeBI/7AWR8qzcufyQCEY6Al6tWy//6u9mD0I1PPFGLfY7H/AVkXCIQqQgQVxtXrjzi718PQlNGk83yU94QHsnIIBGIAARONrW1/KS3H30IDdQfYexnvQXlvkQgwhB4CJ56qqG3T30JjRINVvYoHs5rMCq/EoHIQ0BR9hJH1RxTJTQepdtAgRUgPxKBCETAw5QHvRxV8U2d0CjYWL7q1woob2JUfiUCEYMAcbJpzZpntBzSJDQqKI2tLfNxaOQLjMtv7CEQcTUmLhIn0THsEeOvypdHaKBOt1txz0VDR1V0ZZJEoN8QQAYfJC4SJ3mF8gmNmnQH0Q2WK9BgC+7Kr0Sg3xEg7ikWmEtcFBUuJDQZaClfuQmA3YCGPSA/EoF+RKCLc+yGplWrNuspVhehyVDjmpV/YQDfo7gMEoH+QoA4R9zTW55uQpPBhjWrfobDeVdivHsyCMblVyIQCgROuhV2uZdzBqwbIjTZbShf9Soo7il4ezx2V1wiIGQIIQLKvnamTG4uX/m60UIME5oKaCgvr2hoj5+kKPBP2pdBIhAsBJBT6xva4ie2rV69w4xNU4T2FvS7R+saB2fORgee8O7LH4lAgAjg8PBvkVMzAbll1pR5QlOJK1Z4GstXLcVbkTOQ2FsoSQaJgFEEiDvEocby1YsAOWVU318+MEKfstS0evVb+M8a51HgNvyXVZ1KlhuJgAiBPR7wXEfcIQ6JhPXkB4XQ3oLwn9VUvur3jYnxJR5F+QZeNB73pssfiUBvBBTlOBL5mw1HakY2rVnzfKBHZX/zwSN0l1WARx9taSpf/UgDeIYhqR/B00m7L0tuYxuBU1x4lLiBRH6Yls8INiLBJ7TPw/Ly4w3lq7/RCO5sD7CbFUX5M4DS6MuW21hBQGlUAP6CZ+1biAs4rnwvIDdCVfvQEdrnMTrftGblH7DDv6DhSG2Gx63MQnKvxn/rfp+I3A4sBLB9DyCJ13g8cCm1eeOaVfPxrP1MKInsQzD0hPaVRNu1a9ubfr36TST3ssbyVYUNbXEZ2JeaAEy5Cgl+F96F/JUCyou43YSAHMLgITUZIgcBahMMh7rayNtWv/K2Hbah28MmYltmNpavLkASlzU9seqNUHQreGj8FwAA//9K5nrwAAAABklEQVQDACZljs6k+8g1AAAAAElFTkSuQmCC")
LOGO = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><title>Chimeleon</title>
<rect width="64" height="64" rx="14" fill="#0d6a6c"/>
<path d="M32 13c-7.5 0-13 5.5-13 13v7l-4 6v2h34v-2l-4-6v-7c0-7.5-5.5-13-13-13z" fill="#f2ede0"/>
<path d="M27 47a5 5 0 0 0 10 0z" fill="#b87b12"/>
<circle cx="32" cy="11" r="2.4" fill="#f2ede0"/>
<g fill="none" stroke-linecap="round" stroke-width="3">
<path d="M11 25q-3.5 5 0 10" stroke="#e0a63e"/><path d="M7 21q-6 9 0 18" stroke="#7fd1d3"/>
<path d="M53 25q3.5 5 0 10" stroke="#e0a63e"/><path d="M57 21q6 9 0 18" stroke="#7fd1d3"/></g></svg>"""

STYLE = """
:root{--bg:#eef1f3;--panel:#fff;--ink:#1c2730;--mute:#62727e;--line:#d3dbe0;--accent:#0d6a6c;--brass:#a56a0c;--bad:#a3322a;--warn:#8a5a00;--wavebg:#0f1a1c;color-scheme:light dark}
@media (prefers-color-scheme:dark){:root{--bg:#14191d;--panel:#1c2329;--ink:#e6ebee;--mute:#93a3ae;--line:#2d3841;--accent:#4fb8ba;--brass:#e0a63e;--bad:#ee7b72;--warn:#e0a63e}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:780px;margin:0 auto;padding:20px 16px 64px}
.top{display:flex;gap:14px;align-items:center;margin-bottom:6px}
.top img{border-radius:14px;flex:none}
.top .grow{flex:1}
h1{font:600 1.7rem/1.15 Georgia,"Times New Roman",serif;margin:0}
h2{font-size:1.1rem;margin:0 0 12px}
h3{font-size:.95rem;margin:18px 0 8px}
.ver{font-size:.55em;font-weight:500;color:var(--mute);vertical-align:middle;margin-left:4px}
.inline-rename{display:inline-block;margin-left:6px}.inline-rename summary{cursor:pointer;color:var(--mute);font-size:.9rem}
.inline-rename input[type=text]{width:12em}.screen-pick{align-items:flex-end}.volwarn{color:#b45309;display:block}
.sub{color:var(--mute);margin:2px 0 0;font-size:.92rem}
nav{display:flex;gap:16px;flex-wrap:wrap;margin:14px 0 18px;padding-bottom:10px;border-bottom:1px solid var(--line)}
nav a,.link{color:var(--accent);text-decoration:none;font-weight:600}
nav a:hover,.link:hover{text-decoration:underline}
section{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:18px;margin-bottom:16px}
.msg{padding:10px 14px;border-radius:6px;margin-bottom:10px;border:1px solid var(--line);background:var(--panel);word-break:break-word}
.msg.error{border-color:var(--bad);color:var(--bad)}
.msg.warn{border-color:var(--warn);color:var(--warn)}
.sound{padding:12px 0;border-top:1px solid var(--line)}
.sound:first-of-type{border-top:0}
.sound.on{box-shadow:inset 4px 0 0 var(--brass);padding-left:12px}
.head{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;margin-bottom:6px}
.name{font-weight:600}.tag{color:var(--brass);font-size:.85rem}
audio{width:100%;height:34px;margin-top:8px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
button{font:inherit;padding:7px 14px;border-radius:6px;border:1px solid var(--accent);background:var(--accent);color:#fff;cursor:pointer}
@media (prefers-color-scheme:dark){button{color:#10181c}}
button.quiet{background:transparent;color:var(--ink);border-color:var(--line)}
button.danger{background:transparent;color:var(--bad);border-color:var(--bad)}
button:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible,summary:focus-visible,a:focus-visible{outline:3px solid var(--brass);outline-offset:2px}
label{display:block;font-size:.9rem;color:var(--mute);margin-bottom:12px}
input[type=text],input[type=password],input[type=number],input[type=file],input[type=time],select,textarea{display:block;width:100%;margin-top:4px;padding:7px 9px;font:inherit;color:var(--ink);background:var(--bg);border:1px solid var(--line);border-radius:6px}
textarea{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:.82rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:0 16px}
.check{display:flex;gap:8px;align-items:center;color:var(--ink)}
.check input{width:auto;margin:0}
.status{color:var(--mute);font-size:.9rem}
pre{margin:8px 0 0;font-size:.8rem;white-space:pre-wrap;word-break:break-word;color:var(--mute)}
details>summary{cursor:pointer;font-weight:600}
details.edit{margin-top:10px}
fieldset{border:1px solid var(--line);border-radius:6px;margin:0 0 16px;padding:12px 14px 2px}
legend{font-weight:600;padding:0 6px}
.wave{position:relative;background:var(--wavebg);border-radius:6px;overflow:hidden;margin:10px 0;cursor:crosshair}
.wave img{display:block;width:100%;height:96px;object-fit:fill}
.wave .hl{position:absolute;top:0;bottom:0;background:rgba(224,166,62,.28);border-left:2px solid #e0a63e;border-right:2px solid #e0a63e;pointer-events:none}
table{width:100%;border-collapse:collapse;font-size:.92rem}
td,th{padding:6px 4px;border-top:1px solid var(--line);text-align:left;vertical-align:middle}
th{border-top:0;color:var(--mute);font-weight:600}
.inline{display:inline}
.anim{width:240px;height:240px;max-width:100%;background:#000 no-repeat;background-size:auto 100%;border-radius:8px;
  animation-name:sprite;animation-iteration-count:infinite;animation-timing-function:steps(1,end)}
.anim.still{animation:none}
@keyframes sprite{to{background-position-x:calc(var(--n) * -240px)}}
@media (prefers-reduced-motion:reduce){.anim{animation:none}}
"""

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ name }}</title>
<link rel="icon" href="logo.svg" type="image/svg+xml">
<link rel="icon" href="favicon.png" type="image/png" sizes="32x32">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<style>{{ style|safe }}</style></head><body><main>
<header class="top">
  <img src="logo.svg" alt="" width="56" height="56">
  <div class="grow"><h1>{{ name }} <span class="ver">v{{ version }}</span></h1>
    <p class="sub">{{ cfg.host or "No doorbell set yet" }}{% if cfg.host %} &middot; {{ "symlink" if cfg.method == "symlink" else "config" }} method{% endif %}</p></div>
  {% if locked %}<a class="link" href="logout">Sign out</a>{% endif %}
</header>
<nav aria-label="Sections"><a href="#sounds">Sounds</a><a href="#images">Images</a><a href="#presets">Presets and schedule</a><a href="#status">Doorbell</a><a href="#settings">Settings</a></nav>

{% for cat, m in get_flashed_messages(with_categories=true) %}<div class="msg {{cat}}" role="status">{{ m }}</div>{% endfor %}
{% if untested_fw %}<div class="msg warn">Your doorbell reports firmware {{ state.firmware }}, which this tool has not been tested on (tested: {{ tested|join(", ") }}). A backup of your settings is kept, and "Restore original sound" undoes the change.</div>{% endif %}

<section id="sounds">
  <h2>Sounds</h2>
  {% for s in sounds %}
  <div class="sound {{ 'on' if s.active }}">
    <div class="head"><span class="name">{{ s.name }}</span>{% if s.active %}<span class="tag">on the doorbell</span>{% endif %}<span class="status">{{ s.seconds }} s</span></div>
    <form method="post" action="" class="row">
      <input type="hidden" name="id" value="{{ s.id }}">
      <button name="action" value="apply">{{ "Send again" if s.active else "Use this sound" }}</button>
      <details class="edit inline-rename"><summary>Rename</summary>
        <input type="hidden" name="kind" value="sound"><input type="text" name="name" value="{{ s.name }}" maxlength="60" aria-label="New name">
        <button name="action" value="rename">Save name</button></details>
      <button name="action" value="delete" class="danger" onclick="return confirm('Delete {{ s.name }}?')">Delete</button>
    </form>
    <audio controls preload="none" src="sound/{{ s.id }}.wav?v={{ s.v }}"></audio>
    {% if s.editable %}
    <details class="edit"><summary>Trim and tune</summary>
      <form method="post" action="" class="editor" data-total="{{ s.total }}">
        <input type="hidden" name="id" value="{{ s.id }}">
        <div class="wave" title="Click to set the start point"><img src="wave/{{ s.id }}.png" alt="Waveform of the original file, {{ s.total }} seconds long"><div class="hl"></div></div>
        <div class="grid">
          <label>Start (seconds)<input type="number" name="start" min="0" max="{{ s.total }}" step="0.1" value="{{ s.start }}"></label>
          <label>Length (seconds, up to 11)<input type="number" name="length" min="0.3" max="11" step="0.1" value="{{ s.length }}"></label>
          <label>Fade out (seconds)<input type="number" name="fade" min="0" max="5" step="0.1" value="{{ s.fade }}"></label>
          <label>Boost or cut (dB)<input type="number" name="gain" min="-20" max="20" step="1" value="{{ s.gain }}"></label>
        </div>
        <button name="action" value="edit">Save changes</button>
        <p class="status">The original {{ s.total }} second file is kept, so you can change this again later.</p>
      </form>
    </details>
    {% endif %}
  </div>
  {% else %}<p class="status">No sounds yet. Add one below.</p>{% endfor %}

  <h3>Add a sound</h3>
  <form method="post" action="" enctype="multipart/form-data">
    <label>Audio file (MP3, WAV, M4A, OGG)<input type="file" name="file" accept="audio/*" required></label>
    <label>Name<input type="text" name="name" placeholder="Leave blank to use the file name"></label>
    <button name="action" value="upload">Add to library</button>
    <p class="status">Converted to mono 44.1 kHz WAV, up to {{ cfg.max_seconds }} seconds. You can trim it afterwards.</p>
  </form>
</section>

<section id="images">
  <h2>Screen images</h2>
  <p class="status">Pictures, GIFs and short videos are converted to the 240 by 240 animation the doorbell uses. Press <b>Use this image</b> on any picture below to put it on the screen. To change pictures on certain dates, put the image in a preset under <a class="link" href="#presets">Presets and schedule</a>.</p>
  <form method="post" action="" class="row screen-pick">
    <label>Screen the image is shown on
      <input type="text" name="gui_id" value="{{ cfg.gui_id }}" list="screens" pattern="[A-Z][A-Z0-9_]+" required></label>
    <datalist id="screens">
      <option value="WELCOME">Idle screen (tested)</option>
      <option value="NFC_ACCESS_GRANTED"></option><option value="NFC_ACCESS_REJECTED"></option><option value="NFC_PLACE_CARD"></option>
      <option value="FINGERPRINT_RECOGNIZED"></option><option value="FINGERPRINT_ERROR_BIG"></option>
      <option value="DOOR_UNLOCKED"></option><option value="DOOR_LOCKED"></option>
    </datalist>
    <button name="action" value="screen_set">Save screen</button>
  </form>
  <p class="status">{{ cfg.gui_id }}{% if cfg.gui_id == "WELCOME" %} is the idle screen, shown when nobody is at the door.{% else %} is an experimental screen. Only WELCOME is confirmed to work, so check it on the doorbell.{% endif %}</p>
  {% for i in images %}
  <div class="sound {{ 'on' if i.active }}">
    <div class="head"><span class="name">{{ i.name }}</span>{% if i.active %}<span class="tag">on the doorbell</span>{% endif %}
      <span class="status">{{ i.frames }} frame{{ "" if i.frames == 1 else "s" }}{% if not i.still %}, {{ i.seconds }} s{% endif %}, {{ i.kb }} KB</span></div>
    <div class="anim{{ ' still' if i.still or i.frames == 1 }}" role="img" aria-label="Preview of {{ i.name }}"
         style="--n:{{ i.frames }};background-image:url(image/{{ i.id }}.png?v={{ i.v }});animation-duration:{{ i.duration_ms }}ms;animation-timing-function:steps({{ i.frames }},end)"></div>
    <form method="post" action="" class="row" style="margin-top:8px">
      <input type="hidden" name="id" value="{{ i.id }}">
      <button name="action" value="image_apply">{{ "Send again" if i.active else "Use this image" }}</button>
      <details class="edit inline-rename"><summary>Rename</summary>
        <input type="hidden" name="kind" value="image"><input type="text" name="name" value="{{ i.name }}" maxlength="60" aria-label="New name">
        <button name="action" value="rename">Save name</button></details>
      <button name="action" value="image_delete" class="danger" onclick="return confirm('Delete {{ i.name }}?')">Delete</button>
    </form>
    {% if i.editable %}
    <details class="edit"><summary>Adjust</summary>
      <form method="post" action="" style="margin-top:10px">
        <input type="hidden" name="id" value="{{ i.id }}">
        <div class="grid">
          {% if not i.still %}
          <label>Start (seconds)<input type="number" name="start" min="0" max="{{ i.total }}" step="0.1" value="{{ i.start }}"></label>
          <label>Length (seconds)<input type="number" name="length" min="0.3" max="{{ i.total }}" step="0.1" value="{{ i.length }}"></label>
          <label>Frames per second<input type="number" name="fps" min="1" max="20" step="1" value="{{ i.fps }}"></label>
          {% endif %}
          <label>Fit<select name="fit"><option value="cover" {{ "selected" if i.fit != "contain" }}>Crop to fill the screen</option>
            <option value="contain" {{ "selected" if i.fit == "contain" }}>Show the whole picture</option></select></label>
        </div>
        <button name="action" value="image_edit">Save changes</button>
        <p class="status">The original file is kept, so you can change this again later. The doorbell allows up to 60 frames and 1 MB.</p>
      </form>
    </details>
    {% endif %}
  </div>
  {% else %}<p class="status">No images yet. Add one below.</p>{% endfor %}

  <h3>Add an image</h3>
  <form method="post" action="" enctype="multipart/form-data">
    <label>GIF, picture or short video<input type="file" name="file" accept="image/*,video/*" required></label>
    <label>Name<input type="text" name="name" placeholder="Leave blank to use the file name"></label>
    <button name="action" value="image_upload">Add to library</button>
    <p class="status">It is cropped to a square and trimmed to fit. You can adjust it afterwards.</p>
  </form>
</section>

<section id="presets">
  <h2>Presets and schedule</h2>
  <form method="post" action="">
    <label class="check"><input type="checkbox" name="automation" {{ "checked" if cfg.automation }}> Change the doorbell automatically using the presets below</label>
    <div class="grid">
      <label>Preset to use when no schedule applies
        <select name="default_preset"><option value="">None, keep the current sound</option>
          {% for p in presets %}<option value="{{ p.key }}" {{ "selected" if p.key == cfg.default_preset }}>{{ p.name }}</option>{% endfor %}</select></label>
      <label>Timezone<input type="text" name="timezone" value="{{ cfg.timezone }}" placeholder="Europe/London"></label>
    </div>
    <label class="check"><input type="checkbox" name="quiet_enabled" {{ "checked" if cfg.quiet_enabled }}> Quieter at night</label>
    <div class="grid">
      <label>Quiet from<input type="time" name="quiet_start" value="{{ cfg.quiet_start }}"></label>
      <label>Until<input type="time" name="quiet_end" value="{{ cfg.quiet_end }}"></label>
      <label>Volume at night (0 to 100)<input type="number" name="quiet_volume" min="0" max="100" value="{{ cfg.quiet_volume }}" data-vol><span class="status volwarn" hidden>Below 50 is quite quiet on the doorbell.</span></label>
    </div>
    <button name="action" value="automation_save">Save</button>
    {% if tz_hint %}<p class="status">The timezone is still UTC. Set yours (for example Europe/London) so dates and quiet hours line up. Changes are applied at the next check, every {{ cfg.interval }} minutes.</p>
    {% else %}<p class="status">Changes are applied at the next check, every {{ cfg.interval }} minutes.</p>{% endif %}
  </form>

  <h3>Presets</h3>
  {% if presets %}<table><tr><th>Name</th><th>Sound</th><th>Image</th><th>Volume</th><th></th></tr>
  {% for p in presets %}<tr><td>{{ p.name }}</td><td>{{ p.sound_name or "unchanged" }}{% if p.missing %} <span class="status">(missing)</span>{% endif %}</td><td>{{ p.image_name or "unchanged" }}{% if p.image_missing %} <span class="status">(missing)</span>{% endif %}</td><td>{{ p.volume if p.volume != "" else "as is" }}</td>
    <td><form method="post" action="" class="row"><input type="hidden" name="key" value="{{ p.key }}">
      <button name="action" value="apply_preset" class="quiet">Use now</button>
      <button name="action" value="preset_delete" class="danger" onclick="return confirm('Delete this preset and its schedules?')">Delete</button></form></td></tr>{% endfor %}</table>
  {% else %}<p class="status">A preset is a sound, an idle screen image and a volume, any of which can be left unchanged. For example "Halloween" or "Christmas".</p>{% endif %}
  {% if sounds or images %}
  <form method="post" action="" style="margin-top:12px"><div class="grid">
    <label>Preset name<input type="text" name="name" placeholder="Halloween" required></label>
    <label>Sound<select name="sound"><option value="">Leave the sound unchanged</option>{% for s in sounds %}<option value="{{ s.id }}">{{ s.name }}</option>{% endfor %}</select></label>
    <label>Idle image<select name="image"><option value="">Leave the image unchanged</option>{% for i in images %}<option value="{{ i.id }}">{{ i.name }}</option>{% endfor %}</select></label>
    <label>Volume (optional)<input type="number" name="volume" min="0" max="100" placeholder="leave as is" data-vol><span class="status volwarn" hidden>Below 50 is quite quiet on the doorbell.</span></label></div>
    <button name="action" value="preset_save">Save preset</button></form>
  {% endif %}

  <h3>Schedule</h3>
  {% if schedules %}<table><tr><th>Preset</th><th>From</th><th>To</th><th></th></tr>
  {% for r in schedules %}<tr><td>{{ r.name }}</td><td>{{ r.start_text }}</td><td>{{ r.end_text }}</td>
    <td><form method="post" action=""><input type="hidden" name="index" value="{{ loop.index0 }}"><button name="action" value="schedule_delete" class="danger">Remove</button></form></td></tr>{% endfor %}</table>
  {% else %}<p class="status">No dates yet. Add one to switch preset automatically, for example 1 December to 2 January.</p>{% endif %}
  {% if presets %}
  <form method="post" action="" style="margin-top:12px"><div class="grid">
    <label>Preset<select name="preset">{% for p in presets %}<option value="{{ p.key }}">{{ p.name }}</option>{% endfor %}</select></label>
    <label>From (month-day)<input type="text" name="start" placeholder="12-01" pattern="\\d\\d-\\d\\d" required></label>
    <label>To (month-day)<input type="text" name="end" placeholder="01-02" pattern="\\d\\d-\\d\\d" required></label></div>
    <button name="action" value="schedule_add">Add dates</button>
    <p class="status">Ranges can cross New Year. The first matching row wins.</p></form>
  {% endif %}
</section>

<section id="status">
  <h2>Doorbell</h2>
  <p class="status">{{ state.last_result }}</p>
  <form method="post" action="" class="row">
    <button name="action" value="test" class="quiet">Test connection</button>
    <button name="action" value="check" class="quiet">Check now</button>
    <button name="action" value="diagnostics" class="quiet">Collect diagnostics</button>
    <button name="action" value="reset" class="danger" onclick="return confirm('Put the original doorbell sound back?')">Restore original sound</button>
    <button name="action" value="reset_display" class="danger" onclick="return confirm('Put the original screen image back?')">Restore original image</button>
  </form>
  {% if state.diag %}<details open style="margin-top:12px"><summary>Diagnostics (copy into a bug report)</summary><pre>{{ state.diag }}</pre></details>{% endif %}
  {% if state.log %}<h3>Activity</h3><pre>{% for l in state.log %}{{ l }}
{% endfor %}</pre>{% endif %}

  <h3>Settings backups</h3>
  <p class="status">The doorbell's sound settings are saved before this tool first changes them. Restoring puts the file back exactly as saved.</p>
  {% if backups %}<table>{% for b in backups %}<tr><td>{{ b.name }} <span class="status">{{ "(screen)" if b.kind == "display" else "(sound)" }}</span></td><td class="status">{{ b.when }}</td>
    <td><form method="post" action="" class="row"><input type="hidden" name="name" value="{{ b.name }}">
      <a class="link" href="backup/{{ b.name }}" download>Download</a>
      <button name="action" value="restore" class="quiet" onclick="return confirm('Replace the doorbell settings with this backup?')">Restore</button></form></td></tr>{% endfor %}</table>{% endif %}
  <form method="post" action="" style="margin-top:10px"><button name="action" value="backup_now" class="quiet">Back up now</button></form>
</section>

<section id="settings">
  <details {{ "open" if not cfg.host }}>
    <summary>Settings</summary>
    <form method="post" action="" style="margin-top:14px">
      <fieldset><legend>Doorbell connection</legend>
        <div class="grid">
          <label>Doorbell IP address<input type="text" name="host" value="{{ cfg.host }}" placeholder="192.168.1.50" required></label>
          <label>SSH port<input type="number" name="port" value="{{ cfg.port }}"></label>
          <label>SSH username<input type="text" name="user" value="{{ cfg.user }}"></label>
          <label>SSH password<input type="password" name="password" placeholder="{{ 'saved, leave blank to keep' if cfg.password else '' }}" autocomplete="off"></label>
        </div>
        <label>SSH private key (optional, instead of a password)
          <textarea name="key" rows="3" placeholder="{{ 'saved, leave blank to keep' if cfg.key else 'Paste an unencrypted OpenSSH key' }}" autocomplete="off" spellcheck="false"></textarea></label>
        {% if cfg.key %}<label class="check"><input type="checkbox" name="clear_key"> Remove the saved key</label>{% endif %}
        <div class="grid">
          <label>Method
            <select name="method">
              <option value="config" {{ "selected" if cfg.method=="config" }}>Edit sound config (recommended)</option>
              <option value="symlink" {{ "selected" if cfg.method=="symlink" }}>Replace chime.wav with a link</option>
            </select></label>
          <label>Sound slot (older firmware only)<input type="text" name="slot" value="{{ cfg.slot }}"></label>
        </div>
      </fieldset>
      <fieldset><legend>Sound and images</legend>
        <div class="grid">
          <label>Speaker volume, 0 to 100<input type="number" name="volume" min="0" max="100" value="{{ cfg.volume }}" placeholder="leave as is" data-vol><span class="status volwarn" hidden>Below 50 is quite quiet on the doorbell.</span></label>
          <label>Re-check every (minutes, 0 = never)<input type="number" name="interval" min="0" value="{{ cfg.interval }}"></label>
          <label>Maximum length (seconds, up to 11)<input type="number" name="max_seconds" min="1" max="11" value="{{ cfg.max_seconds }}"></label>
        </div>
        <label class="check"><input type="checkbox" name="normalize" {{ "checked" if cfg.normalize }}> Even out loudness when adding sounds</label>
      </fieldset>
      <fieldset><legend>Security</legend>
        <label>{{ "New web page password" if ui_pw_set else "Web page password (optional)" }}<input type="password" name="new_ui_password" placeholder="{{ 'saved, leave blank to keep' if ui_pw_set }}" autocomplete="new-password"></label>
        {% if ui_pw_set and not env_pw %}<label class="check"><input type="checkbox" name="remove_ui_password"> Remove the password</label>{% endif %}
        <p class="status">API token: {{ "set" if token_set else "not set. The API is open to your network." }}</p>
        <button name="action" value="newtoken" class="quiet">{{ "Create a new token" if token_set else "Create a token" }}</button>
        <p class="status">The SSH password and key are stored in this app's data folder. Keep this page on your home network.</p>
      </fieldset>
      <fieldset><legend>Notifications</legend>
        <label>Webhook address (optional)<input type="text" name="webhook_url" value="{{ cfg.webhook_url }}" placeholder="http://homeassistant.local:8123/api/webhook/..."></label>
        <label class="check"><input type="checkbox" name="notify_reapply" {{ "checked" if cfg.notify_reapply }}> Also tell me when the sound had to be re-applied</label>
        <p class="status">Sends a JSON message when the doorbell cannot be reached, when it recovers, and when a schedule switches sound.</p>
      </fieldset>
      <fieldset><legend>Home Assistant (MQTT)</legend>
        <div class="grid">
          <label>Broker address<input type="text" name="mqtt_host" value="{{ cfg.mqtt_host }}" placeholder="192.168.1.10"></label>
          <label>Port<input type="number" name="mqtt_port" value="{{ cfg.mqtt_port }}"></label>
          <label>Username<input type="text" name="mqtt_user" value="{{ cfg.mqtt_user }}" autocomplete="off"></label>
          <label>Password<input type="password" name="mqtt_pass" placeholder="{{ 'saved, leave blank to keep' if cfg.mqtt_pass }}" autocomplete="off"></label>
          <label>Discovery prefix<input type="text" name="mqtt_prefix" value="{{ cfg.mqtt_prefix }}"></label>
        </div>
        <p class="status">Adds a sound picker, a scheduling switch, a status sensor and a Check now button to Home Assistant.</p>
      </fieldset>
      <button name="action" value="settings">Save settings</button>
    </form>
    <p class="status" style="margin-top:14px">{{ name }} {{ version }}. Unofficial, not affiliated with Ubiquiti.</p>
  </details>
</section>
<script>
document.querySelectorAll('.editor').forEach(function(ed){
  var total=parseFloat(ed.dataset.total)||1, hl=ed.querySelector('.hl'), wave=ed.querySelector('.wave');
  var s=ed.querySelector('[name=start]'), l=ed.querySelector('[name=length]');
  function upd(){var st=Math.min(parseFloat(s.value)||0,total),ln=Math.min(parseFloat(l.value)||0,total-st,11);
    hl.style.left=(st/total*100)+'%';hl.style.width=(Math.max(ln,0)/total*100)+'%';}
  s.addEventListener('input',upd);l.addEventListener('input',upd);
  wave.addEventListener('click',function(e){var r=wave.getBoundingClientRect();
    s.value=(Math.round((e.clientX-r.left)/r.width*total*10)/10).toFixed(1);upd();});
  ed.closest('details').addEventListener('toggle',upd);upd();
});
</script>
</main>
<script>
document.querySelectorAll("input[data-vol]").forEach(function(i){
  function chk(){var w=i.parentNode.querySelector(".volwarn");if(w){w.hidden=!(i.value!==""&&Number(i.value)<50);}}
  i.addEventListener("input",chk);chk();});
</script></body></html>"""

LOGIN = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ name }}</title><link rel="icon" href="favicon.png" type="image/png" sizes="32x32"><link rel="icon" href="logo.svg" type="image/svg+xml"><style>{{ style|safe }}</style></head>
<body><main style="max-width:380px;padding-top:12vh">
<div class="top"><img src="logo.svg" alt="" width="56" height="56"><div><h1>{{ name }}</h1><p class="sub">Enter the password to continue.</p></div></div>
<section style="margin-top:18px">
{% if error %}<div class="msg error" role="alert">{{ error }}</div>{% endif %}
<form method="post" action="login"><label>Password<input type="password" name="password" autofocus autocomplete="current-password" required></label>
<button>Sign in</button></form></section></main></body></html>"""


def build_view(cfg):
    sounds, imgs = library(cfg["active"]), image_library(cfg["active_image"])
    names, inames = {s["id"]: s["name"] for s in sounds}, {i["id"]: i["name"] for i in imgs}
    presets = [{"key": k, "name": v.get("name") or _capfirst(k), "sound": v.get("sound", ""),
                "sound_name": names.get(v.get("sound"), pretty(v.get("sound") or "")),
                "missing": bool(v.get("sound")) and v.get("sound") not in names,
                "image": v.get("image", ""), "image_name": inames.get(v.get("image"), ipretty(v.get("image") or "")),
                "image_missing": bool(v.get("image")) and v.get("image") not in inames,
                "volume": v.get("volume", "")}
               for k, v in sorted(cfg["presets"].items())]

    def md(text):
        m, d = text.split("-")
        return f"{int(d)} {datetime(2000, int(m), 1).strftime('%B')}"
    schedules = [{"name": preset_name(cfg, r["preset"]), "start_text": md(r["start"]), "end_text": md(r["end"])}
                 for r in cfg["schedules"]]
    fw = state["firmware"]
    return dict(cfg=cfg, sounds=sounds, images=imgs, presets=presets, schedules=schedules, backups=list_backups(),
                state=state, name=APP_NAME, version=VERSION, style=STYLE, tested=TESTED_FIRMWARE,
                untested_fw=bool(fw and fw not in TESTED_FIRMWARE), locked=ui_password_set(cfg),
                ui_pw_set=ui_password_set(cfg), env_pw=bool(os.environ.get("UI_PASSWORD")),
                token_set=api_token_set(cfg), tz_hint=cfg["timezone"] in ("", "UTC"))


@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "POST":
        handle_action(request.form.get("action", ""))
        return redirect("./")
    return render_template_string(PAGE, **build_view(load_cfg()))


@app.route("/login", methods=["GET", "POST"])
def login():
    cfg = load_cfg()
    if not ui_password_set(cfg):
        return redirect("./")
    error = ""
    if request.method == "POST":
        if check_ui_password(cfg, request.form.get("password", "")):
            session["ok"] = True
            return redirect("./")
        time.sleep(1)
        error = "Wrong password."
    return render_template_string(LOGIN, error=error, name=APP_NAME, style=STYLE)


@app.route("/logout")
def logout():
    session.clear()
    return redirect("login")


@app.route("/favicon.png")
@app.route("/favicon.ico")
def favicon():
    return Response(FAVICON_32, mimetype="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.route("/apple-touch-icon.png")
def touch_icon():
    return Response(FAVICON_180, mimetype="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.route("/logo.svg")
def logo():
    return Response(LOGO, mimetype="image/svg+xml")


@app.route("/sound/<sid>.wav")
def sound(sid):
    sound_path(sid)
    return send_from_directory(SOUNDS, f"{sid}.wav", mimetype="audio/wav")


@app.route("/image/<iid>.png")
def image(iid):
    image_path(iid)
    return send_from_directory(IMAGES, f"{iid}.png", mimetype="image/png")


@app.route("/wave/<sid>.png")
def wave(sid):
    sound_path(sid)
    png = WAVES / f"{sid}.png"
    if not png.exists():
        try:
            audio.waveform(original_path(sid) or SOUNDS / f"{sid}.wav", png)
        except AudioError:
            abort(404)
    return send_from_directory(WAVES, f"{sid}.png", mimetype="image/png")


@app.route("/backup/<name>")
def backup(name):
    backup_file(name)
    return send_from_directory(BACKUPS, name, as_attachment=True, mimetype="text/plain")


# ---------------------------------------------------------------- actions
def _num(form, key, default, lo, hi, cast=float):
    try:
        v = cast(form.get(key, default))
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def handle_action(action):
    cfg = load_cfg()
    f = request.form
    try:
        if action == "settings":
            tz = f.get("timezone", cfg["timezone"]).strip() or "UTC"
            gui = f.get("gui_id", cfg["gui_id"]).strip().upper() or "WELCOME"
            if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,30}", gui):
                raise DoorbellError("The screen ID should be capital letters, such as WELCOME.")
            url = f.get("webhook_url", "").strip()
            if url and not url.startswith(("http://", "https://")):
                raise DoorbellError("The webhook address must start with http:// or https://.")
            changes = dict(
                host=f.get("host", "").strip(), user=f.get("user", "ubnt").strip() or "ubnt",
                method=f.get("method", "config"), gui_id=gui, slot=f.get("slot", "").strip() or "sounds_ring_button",
                volume=f.get("volume", "").strip(), normalize="normalize" in f,
                port=_num(f, "port", 22, 1, 65535, int), interval=_num(f, "interval", 10, 0, 1440, int),
                max_seconds=_num(f, "max_seconds", 10, 1, 11, int), webhook_url=url,
                notify_reapply="notify_reapply" in f, mqtt_host=f.get("mqtt_host", "").strip(),
                mqtt_port=_num(f, "mqtt_port", 1883, 1, 65535, int), mqtt_user=f.get("mqtt_user", "").strip(),
                mqtt_prefix=f.get("mqtt_prefix", "").strip() or "homeassistant")
            if f.get("password"):
                changes["password"] = f["password"]
            if f.get("key", "").strip():
                changes["key"] = f["key"].strip()
                Doorbell._load_key(changes["key"])  # raises a clear error if it cannot be read
            elif "clear_key" in f:
                changes["key"] = ""
            if f.get("mqtt_pass"):
                changes["mqtt_pass"] = f["mqtt_pass"]
            if f.get("new_ui_password"):
                changes["ui_password_hash"] = generate_password_hash(f["new_ui_password"])
                session["ok"] = True  # keep the person who set it signed in
            elif "remove_ui_password" in f:
                changes["ui_password_hash"] = ""
            if tz != cfg["timezone"]:
                changes["timezone"] = check_timezone(tz)
            update_cfg(**changes)
            bridge.start()
            flash("Settings saved.")
        elif action == "upload":
            up = request.files.get("file")
            if not up or not up.filename:
                raise DoorbellError("Choose a file to upload.")
            sid = add_sound(up, request.form.get("name"), cfg)
            flash(f"Added '{pretty(sid)}'.")
        elif action == "edit":
            sid = f.get("id", "")
            sound_path(sid)
            meta = load_meta(sid)
            if not (meta.get("total") and original_path(sid)):
                raise DoorbellError("The original file for this sound is missing. Add the sound again to edit it.")
            meta.update(start=_num(f, "start", 0.0, 0, meta["total"]), length=_num(f, "length", 10.0, 0.3, 11),
                        fade=_num(f, "fade", 0.0, 0, 5), gain=_num(f, "gain", 0.0, -20, 20))
            render_sound(sid, meta, cfg)
            save_meta(sid, meta)
            flash(f"Saved '{pretty(sid)}'. If it is on the doorbell, the new version is sent at the next "
                  "check, or press Send again.")
        elif action == "apply":
            sid = f.get("id", "")
            apply_sound(sid, cfg)
            flash(f"'{pretty(sid)}' is now the doorbell sound.")
            bridge.publish_state()
        elif action == "delete":
            sid = f.get("id", "")
            delete_sound(sid)
            presets = {k: ({**v, "sound": ""} if v.get("sound") == sid else v) for k, v in cfg["presets"].items()}
            update_cfg(presets=presets, **({"active": ""} if cfg["active"] == sid else {}))
            flash("Deleted.")
        elif action == "image_upload":
            up = request.files.get("file")
            if not up or not up.filename:
                raise DoorbellError("Choose a file to upload.")
            iid = add_image(up, request.form.get("name"))
            flash(f"Added '{ipretty(iid)}'.")
        elif action == "image_edit":
            iid = f.get("id", "")
            image_path(iid)
            meta = load_imeta(iid)
            if not (meta.get("src") and image_original(iid)):
                raise DoorbellError("The original file for this image is missing. Add the image again to edit it.")
            total = float(meta.get("total") or 0)
            meta.update(start=_num(f, "start", 0.0, 0, total), length=_num(f, "length", meta.get("length", 3.0), 0.3, max(total, 0.3)),
                        fps=_num(f, "fps", 12.0, 1, 20), fit="contain" if f.get("fit") == "contain" else "cover")
            render_image(iid, meta)
            save_imeta(iid, meta)
            flash(f"Saved '{ipretty(iid)}'. If it is on the doorbell, the new version is sent at the next check, "
                  "or press Send again.")
        elif action == "image_apply":
            iid = f.get("id", "")
            image_path(iid)
            apply_image(iid, cfg)
            flash(f"'{ipretty(iid)}' is now on the doorbell's screen. It can take a few seconds to appear.")
            bridge.publish_state()
        elif action == "image_delete":
            iid = f.get("id", "")
            delete_image(iid)
            presets = {k: ({**v, "image": ""} if v.get("image") == iid else v) for k, v in cfg["presets"].items()}
            update_cfg(presets=presets, **({"active_image": ""} if cfg["active_image"] == iid else {}))
            flash("Deleted.")
        elif action == "rename":
            kind, rid = f.get("kind", ""), f.get("id", "")
            if kind == "sound":
                sound_path(rid)
                meta = load_meta(rid); meta["name"] = clean_name(f.get("name"), rid); save_meta(rid, meta)
            elif kind == "image":
                image_path(rid)
                meta = load_imeta(rid); meta["name"] = clean_name(f.get("name"), rid); save_imeta(rid, meta)
            else:
                raise DoorbellError("Unknown item.")
            flash("Renamed.")
        elif action == "screen_set":
            gui = f.get("gui_id", "").strip().upper()
            if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,30}", gui):
                raise DoorbellError("The screen name should be capital letters, such as WELCOME.")
            if gui != cfg["gui_id"]:
                if cfg.get("device_image"):  # put the old screen back first so it is not left showing our picture
                    with op_lock:
                        make_doorbell(cfg).reset_image(cfg["device_image"], cfg["gui_id"])
                update_cfg(gui_id=gui, device_image="")
                cfg = load_cfg()
            if cfg["active_image"]:
                apply_image(cfg["active_image"], cfg)
                flash(f"Screen set to {gui}. '{ipretty(cfg['active_image'])}' is now sent to it.")
            else:
                flash(f"Screen set to {gui}. Choose an image and press Use this image.")
        elif action == "reset_display":
            with op_lock:
                make_doorbell(cfg).reset_image(cfg.get("device_image") or None, cfg["gui_id"])
            update_cfg(active_image="", device_image="", automation=False)
            log("Restored the original display image and turned scheduling off")
            flash("Original screen image restored and scheduling turned off. It can take a few seconds to appear.")
        elif action == "test":
            msg, fw = make_doorbell(cfg).test()
            state["firmware"] = fw
            flash(msg + (f" Firmware {fw}." if fw else ""))
        elif action == "check":
            if not (cfg["active"] or cfg["automation"]):
                raise DoorbellError("Pick a sound first.")
            check_once()
            flash(state["last_result"])
        elif action == "reset":
            with op_lock:
                make_doorbell(cfg).reset()
            update_cfg(active="", automation=False)
            log("Restored original sound and turned scheduling off")
            flash("Original sound restored and scheduling turned off. If it still plays the old one, "
                  "reboot the doorbell from Protect.")
        elif action == "diagnostics":
            state["diag"] = make_doorbell(cfg).diagnostics()
            flash("Diagnostics collected below.")
        elif action == "backup_now":
            stamp, db = now_local(cfg).strftime("%Y%m%d-%H%M%S"), make_doorbell(cfg)
            (BACKUPS / f"{stamp}.conf").write_text(db.read_conf_text())
            try:
                (BACKUPS / f"display-{stamp}.conf").write_text(db.read_lcm_text())
            except DoorbellError:
                pass  # this firmware has no display settings file; the sound backup is enough
            flash("Backup saved.")
        elif action == "restore":
            name = f.get("name", "")
            text = backup_file(name).read_text()
            with op_lock:
                db = make_doorbell(cfg)
                if name.startswith(("first-seen-display", "display-")):
                    db.restore_lcm_text(text)
                else:
                    db.restore_conf_text(text)
            update_cfg(automation=False)
            flash("Settings restored and scheduling turned off. Press the doorbell twice to hear the result.")
        elif action == "newtoken":
            token = secrets.token_urlsafe(24)
            update_cfg(api_token_hash=hashlib.sha256(token.encode()).hexdigest())
            flash(f"New API token (shown once, copy it now): {token}")
        elif action == "automation_save":
            tz = check_timezone(f.get("timezone", cfg["timezone"]).strip() or "UTC")
            for k in ("quiet_start", "quiet_end"):
                if not engine.TIME_RE.match(f.get(k, "")):
                    raise DoorbellError("Quiet hours need a start and end time.")
            default = f.get("default_preset", "")
            update_cfg(automation="automation" in f, default_preset=default if default in cfg["presets"] else "",
                       quiet_enabled="quiet_enabled" in f, quiet_start=f["quiet_start"], quiet_end=f["quiet_end"],
                       quiet_volume=_num(f, "quiet_volume", 30, 0, 100, int), timezone=tz)
            flash("Saved. Changes are applied at the next check.")
        elif action == "preset_save":
            key, sid, iid = slugify(f.get("name", "")), f.get("sound", ""), f.get("image", "")
            if not (sid or iid):
                raise DoorbellError("Choose a sound, an image, or both for the preset.")
            if sid:
                sound_path(sid)
            if iid:
                image_path(iid)
            vol = engine.volume_value(f.get("volume"))
            presets = dict(cfg["presets"])
            presets[key] = {"name": clean_name(f.get("name"), key), "sound": sid, "image": iid,
                            "volume": "" if vol is None else vol}
            update_cfg(presets=presets)
            flash(f"Saved preset '{presets[key]['name']}'.")
        elif action == "preset_delete":
            key = f.get("key", "")
            presets = {k: v for k, v in cfg["presets"].items() if k != key}
            update_cfg(presets=presets, schedules=[r for r in cfg["schedules"] if r["preset"] != key],
                       default_preset="" if cfg["default_preset"] == key else cfg["default_preset"])
            flash("Preset deleted.")
        elif action == "apply_preset":
            p = cfg["presets"].get(f.get("key", ""))
            if not p:
                raise DoorbellError("That preset no longer exists.")
            apply_preset(p, cfg)
            flash(f"Applied preset '{preset_name(cfg, f['key'])}'. Scheduling may change it again if it is switched on.")
        elif action == "schedule_add":
            start, end, key = f.get("start", "").strip(), f.get("end", "").strip(), f.get("preset", "")
            if key not in cfg["presets"]:
                raise DoorbellError("Choose a preset.")
            if not (DATE_RE.match(start) and DATE_RE.match(end)):
                raise DoorbellError("Dates need the form month-day, for example 12-01.")
            update_cfg(schedules=cfg["schedules"] + [{"preset": key, "start": start, "end": end}])
            flash("Dates added.")
        elif action == "schedule_delete":
            i = int(f.get("index", -1))
            rows = list(cfg["schedules"])
            if 0 <= i < len(rows):
                rows.pop(i)
                update_cfg(schedules=rows)
            flash("Removed.")
    except (DoorbellError, AudioError, ImageError) as e:
        flash(str(e), "error")
    except Exception as e:  # show the problem on the page instead of a bare 500
        app.logger.exception("Action %s failed", action)
        log(f"Unexpected error during '{action}': {e}")
        flash(f"Something went wrong: {e}. The container log has the details.", "error")


# ---------------------------------------------------------------- API (Home Assistant, scripts)
@app.route("/api/status")
def api_status():
    cfg = load_cfg()
    return jsonify(active=cfg["active"], sounds=[s["id"] for s in library(cfg["active"])],
                   images=[i["id"] for i in image_library(cfg["active_image"])], active_image=cfg["active_image"],
                   presets=sorted(cfg["presets"]), automation=bool(cfg["automation"]),
                   last_result=state["last_result"], firmware=state["firmware"], version=VERSION)


@app.route("/api/sounds")
def api_sounds():
    cfg = load_cfg()
    return jsonify(active=cfg["active"], sounds=[s["id"] for s in library(cfg["active"])])


def _api_run(fn):
    try:
        fn()
        return jsonify(ok=True)
    except DoorbellError as e:
        return jsonify(ok=False, error=str(e)), 502


@app.route("/api/apply/<sid>", methods=["POST"])
def api_apply(sid):
    sound_path(sid)
    res = _api_run(lambda: apply_sound(sid, load_cfg()))
    bridge.publish_state()
    return res


@app.route("/api/preset/<key>", methods=["POST"])
def api_preset(key):
    cfg = load_cfg()
    p = cfg["presets"].get(key)
    if not p:
        return jsonify(ok=False, error="Unknown preset."), 404
    return _api_run(lambda: apply_preset(p, cfg))


@app.route("/api/image/<iid>", methods=["POST"])
def api_image(iid):
    image_path(iid)
    res = _api_run(lambda: apply_image(iid, load_cfg()))
    bridge.publish_state()
    return res


@app.route("/api/automation/<mode>", methods=["POST"])
def api_automation(mode):
    if mode not in ("on", "off"):
        abort(404)
    update_cfg(automation=(mode == "on"))
    bridge.publish_state()
    return jsonify(ok=True, automation=(mode == "on"))


@app.route("/api/check", methods=["POST"])
def api_check():
    check_once()
    return jsonify(ok=not state["failing"], result=state["last_result"])


def start_background():
    threading.Thread(target=checker_loop, daemon=True).start()
    bridge.start()


if __name__ == "__main__":
    start_background()
    port = int(os.environ.get("PORT", "8099"))
    try:
        from waitress import serve
    except ImportError:  # falls back to Flask's built-in server
        app.run(host="0.0.0.0", port=port, threaded=True)
    else:
        serve(app, host="0.0.0.0", port=port, threads=8, max_request_body_size=26 * 1024 * 1024)
