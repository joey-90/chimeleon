"""Pure scheduling logic: which sound and volume should the doorbell have right now?"""
import re

TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def volume_value(v):
    try:
        return max(0, min(100, int(v)))
    except (TypeError, ValueError):
        return None


def in_range(value, start, end):
    """Inclusive range on zero-padded strings ('MM-DD' or 'HH:MM'); wraps past the end of the year/day."""
    if start <= end:
        return start <= value <= end
    return value >= start or value <= end


def desired(cfg, now):
    """Return {'sound', 'volume', 'reason'} or None when automation is off.

    'sound' and 'image' are None when no preset applies (keep whatever is on the doorbell).
    """
    if not cfg.get("automation"):
        return None
    presets = cfg.get("presets", {})
    today = now.strftime("%m-%d")
    chosen, reason = None, None
    for rule in cfg.get("schedules", []):
        p = presets.get(rule.get("preset"))
        if p and in_range(today, rule["start"], rule["end"]):
            chosen, reason = p, f"schedule '{rule['preset']}'"
            break
    if chosen is None and presets.get(cfg.get("default_preset")):
        chosen, reason = presets[cfg["default_preset"]], f"default '{cfg['default_preset']}'"
    sound = chosen.get("sound") if chosen else None
    image = chosen.get("image") if chosen else None
    volume = volume_value(chosen.get("volume")) if chosen else None
    if volume is None:
        volume = volume_value(cfg.get("volume"))
    if cfg.get("quiet_enabled") and in_range(now.strftime("%H:%M"), cfg["quiet_start"], cfg["quiet_end"]):
        q = volume_value(cfg.get("quiet_volume"))
        if q is not None:
            volume = q
            reason = (reason + " + " if reason else "") + "quiet hours"
    return {"sound": sound or None, "image": image or None, "volume": volume, "reason": reason or "no rule"}
