"""SSH helper for a UniFi G4 Doorbell (Pro): custom ring sounds and (experimental) screen images.

Sound config formats seen in the wild:
  * newer firmware: "customSounds" is a LIST of entries; the audio file lives in
    /etc/persistent/sounds with a matching .md5 file (checksum text, no trailing newline).
  * older firmware: "customSounds" is a dict of slot -> relative path.
The format is detected from the config file itself.
"""
import hashlib
import json
import re
import shlex

import paramiko

CONF_PATH = "/var/etc/persistent/ubnt_sounds_leds.conf"
CONF_BAK = CONF_PATH + ".bak"

# newer (list) format
PERSIST_DIR = "/etc/persistent/sounds"
PERSIST_NAME = "custom.wav"
PERSIST_WAV = f"{PERSIST_DIR}/{PERSIST_NAME}"
PERSIST_MD5 = PERSIST_WAV + ".md5"
RING_STATE = "RING_BUTTON_PRESSED"
MAX_BYTES = 1048576  # the doorbell's whitelist limit

# Firmware versions this tool has been confirmed on (shown as a warning otherwise)
TESTED_FIRMWARE = ["5.6.27"]

# older (dict) format
SOUND_DIR = "/var/etc/sounds"
REMOTE_WAV = SOUND_DIR + "/custom.wav"
CONF_REL_WAV = "../../../../../../var/etc/sounds/custom.wav"

# idle-screen animation (a strip of 240x240 frames)
LCM_CONF = "/var/etc/persistent/ubnt_lcm_gui.conf"
LCM_BAK = LCM_CONF + ".bak"
ANIM_DIR = "/etc/persistent/lcm/animation"
DEFAULT_GUI = "WELCOME"
GUID_PNG = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.png$")


def device_image_name(data: bytes) -> str:
    """A name shaped like the ones Protect uses (<guid>.png), derived from the content."""
    h = hashlib.md5(data).hexdigest()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}.png"


# "symlink" method
SYMLINK = "/etc/sounds/chime.wav"
SYMLINK_BAK = "/etc/sounds/chime.wav.bak"

# screen animations (experimental)
LCM_CONF = "/var/etc/persistent/ubnt_lcm_gui.conf"
LCM_BAK = LCM_CONF + ".bak"
ANIM_DIR = "/etc/persistent/lcm/animation"
ANIM_GUI_ID = "WELCOME"
FRAME_PX = 240


class DoorbellError(Exception):
    pass


class Doorbell:
    def __init__(self, host, user="ubnt", password="", port=22,
                 method="config", slot="sounds_ring_button", timeout=10, key_text=""):
        if not host:
            raise DoorbellError("No doorbell IP address set. Add it under Settings.")
        self.host, self.user, self.password = host, user, password
        self.port, self.method, self.slot, self.timeout = int(port), method, slot, timeout
        self.key_text = (key_text or "").strip()

    # ---- low level -------------------------------------------------------
    def _connect(self):
        c = paramiko.SSHClient()
        c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        pkey = self._load_key(self.key_text) if self.key_text else None
        try:
            c.connect(self.host, port=self.port, username=self.user, password=self.password or None,
                      pkey=pkey,
                      timeout=self.timeout, banner_timeout=self.timeout, auth_timeout=self.timeout,
                      look_for_keys=False, allow_agent=False)
        except paramiko.AuthenticationException:
            raise DoorbellError("Login rejected. Check the SSH username and password.")
        except Exception as e:  # network errors, timeouts, refused
            raise DoorbellError(f"Could not reach {self.host}:{self.port} over SSH ({e}). "
                                "Is SSH enabled on the doorbell?")
        return c

    @staticmethod
    def _load_key(text):
        for name in ("Ed25519Key", "ECDSAKey", "RSAKey"):
            cls = getattr(paramiko, name, None)
            if cls is None:
                continue
            try:
                return cls.from_private_key(io.StringIO(text))
            except Exception:
                continue
        raise DoorbellError("The SSH private key could not be read. Use an unencrypted "
                            "OpenSSH/PEM key (ed25519, ECDSA or RSA).")

    @staticmethod
    def _run(c, cmd):
        _, out, err = c.exec_command(cmd, timeout=30)
        o, e = out.read().decode(errors="replace"), err.read().decode(errors="replace")
        return out.channel.recv_exit_status(), o, e

    def _run_ok(self, c, cmd):
        code, o, e = self._run(c, cmd)
        if code != 0:
            raise DoorbellError(f"Command failed ({cmd}): {e.strip() or o.strip()}")
        return o

    @staticmethod
    def _put(c, data: bytes, remote: str):
        # Uses `cat` over an exec channel so it works even without an SFTP server.
        stdin, out, err = c.exec_command(f"cat > {shlex.quote(remote)}", timeout=60)
        stdin.write(data)
        stdin.flush()
        stdin.channel.shutdown_write()
        if out.channel.recv_exit_status() != 0:
            raise DoorbellError(f"Upload to {remote} failed: {err.read().decode(errors='replace').strip()}")

    def _remote_md5(self, c, path):
        code, o, _ = self._run(c, f"md5sum {shlex.quote(path)}")
        return o.split()[0] if code == 0 and o.strip() else None

    def _read_json(self, c, path, label):
        raw = self._run_ok(c, f"cat {shlex.quote(path)}")
        try:
            conf = json.loads(raw)
        except ValueError:
            raise DoorbellError(f"{label} is not plain JSON, so it was left untouched.")
        if not isinstance(conf, dict):
            raise DoorbellError(f"{label} has an unexpected layout, so it was left untouched.")
        return conf

    def _read_conf(self, c):
        return self._read_json(c, CONF_PATH, CONF_PATH)

    def _write_json(self, c, path, conf):
        self._put(c, json.dumps(conf, indent=2).encode(), path)

    def _write_conf(self, c, conf):
        self._write_json(c, CONF_PATH, conf)

    @staticmethod
    def _is_list_format(conf):
        # Newer firmware uses a list; a missing key is treated as newer too.
        return not isinstance(conf.get("customSounds"), dict)

    @staticmethod
    def _ring_entry(conf):
        sounds = conf.get("customSounds")
        if isinstance(sounds, list):
            for e in sounds:
                if isinstance(e, dict) and e.get("soundStateName") == RING_STATE:
                    return e
        return None

    def _restart_sound_service(self, c):
        # The doorbell restarts this process by itself; it picks up the new config.
        self._run(c, "killall ubnt_sounds_leds || true")

    # ---- information -----------------------------------------------------
    def _firmware(self, c):
        _, o, _ = self._run(c, "cat /etc/motd /etc/issue /usr/lib/version /etc/version 2>/dev/null")
        m = re.search(r"v?(\d+\.\d+\.\d+)", o)
        return m.group(1) if m else ""

    def firmware(self, c=None):
        """Best-effort firmware version such as '5.6.27', or None if it can't be found."""
        own = c is None
        c = c or self._connect()
        try:
            _, o, _ = self._run(c, "cat /usr/lib/version /etc/version 2>/dev/null; "
                                   "grep -i welcome /etc/motd 2>/dev/null")
            m = re.search(r"\bv(\d+\.\d+\.\d+)", o)
            return m.group(1) if m else None
        finally:
            if own:
                c.close()

    def test(self):
        """Returns (message, firmware_version_or_None)."""
        c = self._connect()
        try:
            fw = self.firmware(c)
            code, _, _ = self._run(c, f"test -f {shlex.quote(CONF_PATH)}")
            if code != 0:
                return ("Connected, but the sound settings file was not found. "
                        "Try the 'symlink' method in Settings.", fw)
            fmt = "newer (list)" if self._is_list_format(self._read_conf(c)) else "older (dictionary)"
            return f"Connected. Sound settings found, {fmt} format.", fw
        finally:
            c.close()

    def read_conf_text(self):
        c = self._connect()
        try:
            self._read_conf(c)  # validates it is JSON
            return self._run_ok(c, f"cat {shlex.quote(CONF_PATH)}")
        finally:
            c.close()

    def restore_conf_text(self, text):
        try:
            if not isinstance(json.loads(text), dict):
                raise ValueError
        except ValueError:
            raise DoorbellError("That backup is not a valid settings file.")
        c = self._connect()
        try:
            self._put(c, text.encode(), CONF_PATH)
            self._restart_sound_service(c)
        finally:
            c.close()

    def diagnostics(self):
        c = self._connect()
        parts = []

        def sh(title, cmd):
            _, o, e = self._run(c, cmd)
            parts.append(f"### {title}\n{(o + e).strip() or '(nothing)'}")
        try:
            sh("firmware", "cat /usr/lib/version /etc/version 2>&1")
            sh("system", "uname -a")
            sh("sounds folder", f"ls -l {PERSIST_DIR}")
            sh("animation folder", "ls -l /etc/persistent/lcm/animation")
            try:
                conf = self._read_conf(c)
                fmt = "list (newer)" if self._is_list_format(conf) else "dictionary (older)"
                parts.append("### sound settings\nformat: %s\ntop-level keys: %s\ncustomSounds: %s" % (
                    fmt, ", ".join(sorted(conf)), json.dumps(conf.get("customSounds"), indent=2)))
            except DoorbellError as e:
                parts.append(f"### sound settings\n{e}")
            _, o, _ = self._run(c, "cat /var/etc/persistent/ubnt_lcm_gui.conf 2>/dev/null")
            try:
                parts.append("### display animations (customAnimations)\n"
                             + json.dumps(json.loads(o).get("customAnimations"), indent=2))
            except Exception:
                parts.append("### display animations (customAnimations)\n(not readable)")
            sh("sound process", "ps | grep ubnt_sounds | grep -v grep")
            # Read-only searches to find out which other sounds/events exist (fingerprint, fob, etc.)
            sh("sound files on the doorbell",
               "ls -l /etc/sounds /usr/share/sounds /etc/persistent/sounds 2>&1; "
               "find / -xdev \\( -name '*.wav' -o -name '*.mp3' \\) -not -path '/proc/*' 2>/dev/null | head -80")
            sh("possible sound event names (from the sound program)",
               "B=$(which ubnt_sounds_leds 2>/dev/null); [ -n \"$B\" ] && "
               "grep -a -o -E '[A-Z][A-Z0-9]{2,}(_[A-Z0-9]+)+' \"$B\" | grep -E '^[A-Z]+(_[A-Z]+)+$' | sort -u | head -400 "
               "|| echo '(program not found)'")
            parts.append(f"### tool\nmethod={self.method} slot={self.slot} key_auth={'yes' if self.key_text else 'no'}")
        finally:
            c.close()
        return "\n\n".join(parts)

    def apply(self, wav: bytes, volume=None):
        if self.method != "symlink" and len(wav) > MAX_BYTES:
            raise DoorbellError("That sound is over the doorbell's 1 MB limit. "
                                "Lower the maximum length in Settings (11 seconds or less) and add it again.")
        c = self._connect()
        try:
            if self.method == "symlink":
                self._run_ok(c, f"mkdir -p {SOUND_DIR}")
                self._put(c, wav, REMOTE_WAV)
                self._run_ok(c, f"[ -e {SYMLINK_BAK} ] || [ -L {SYMLINK} ] || cp {SYMLINK} {SYMLINK_BAK}")
                self._run_ok(c, f"ln -sf {REMOTE_WAV} {SYMLINK}")
            else:
                self._run_ok(c, f"[ -e {CONF_BAK} ] || cp {CONF_PATH} {CONF_BAK}")
                conf = self._read_conf(c)
                if self._is_list_format(conf):
                    self._apply_list(c, conf, wav, volume)
                else:
                    self._apply_dict(c, conf, wav, volume)
                self._restart_sound_service(c)
            self._verify(c, wav, volume)
        finally:
            c.close()

    def _apply_list(self, c, conf, wav, volume):
        self._run_ok(c, f"mkdir -p {PERSIST_DIR}")
        self._put(c, wav, PERSIST_WAV)
        self._put(c, hashlib.md5(wav).hexdigest().encode(), PERSIST_MD5)  # no trailing newline
        sounds = conf.get("customSounds")
        if not isinstance(sounds, list):
            sounds = conf["customSounds"] = []
        entry = self._ring_entry(conf)
        if entry is None:
            entry = {"enable": True, "file": PERSIST_NAME, "repeatTimes": 1,
                     "soundStateName": RING_STATE, "volume": 100}
            sounds.append(entry)
        entry["enable"] = True
        entry["file"] = PERSIST_NAME
        if volume is not None:
            entry["volume"] = int(volume)
            # The doorbell also has global volume keys. Which one it obeys is unconfirmed, so keep
            # them in step when they exist (never create them).
            for k in ("ringVolume", "speakerVolume"):
                if k in conf:
                    conf[k] = int(volume)
        self._write_conf(c, conf)

    def _apply_dict(self, c, conf, wav, volume):
        self._run_ok(c, f"mkdir -p {SOUND_DIR}")
        self._put(c, wav, REMOTE_WAV)
        conf.setdefault("customSounds", {})[self.slot] = CONF_REL_WAV
        if volume is not None:
            conf["speakerVolume"] = int(volume)
        self._write_conf(c, conf)

    def _verify(self, c, wav, volume=None):
        if not self._is_current(c, wav, volume):
            raise DoorbellError("The sound was sent, but the doorbell does not show it as set. "
                                "Check the activity log or try the 'symlink' method.")

    def _is_current(self, c, wav, volume=None):
        want = hashlib.md5(wav).hexdigest()
        if self.method == "symlink":
            if self._remote_md5(c, REMOTE_WAV) != want:
                return False
            code, o, _ = self._run(c, f"readlink {SYMLINK}")
            return code == 0 and o.strip() == REMOTE_WAV
        conf = self._read_conf(c)
        if self._is_list_format(conf):
            e = self._ring_entry(conf)
            return bool(e and e.get("enable") and e.get("file") == PERSIST_NAME
                        and (volume is None or e.get("volume") == int(volume))
                        and self._remote_md5(c, PERSIST_WAV) == want)
        return (self._remote_md5(c, REMOTE_WAV) == want
                and conf.get("customSounds", {}).get(self.slot) == CONF_REL_WAV
                and (volume is None or conf.get("speakerVolume") == int(volume)))

    def matches(self, wav: bytes, volume=None):
        """True if the doorbell currently holds this exact sound (and volume) and is pointed at it."""
        c = self._connect()
        try:
            return self._is_current(c, wav, volume)
        finally:
            c.close()

    def reset(self):
        c = self._connect()
        try:
            if self.method == "symlink":
                self._run_ok(c, f"[ -e {SYMLINK_BAK} ] && mv -f {SYMLINK_BAK} {SYMLINK} || true")
            else:
                self._run_ok(c, f"[ -e {CONF_BAK} ] && cp {CONF_BAK} {CONF_PATH} || true")
                self._restart_sound_service(c)
            self._run(c, f"rm -f {PERSIST_WAV} {PERSIST_MD5} {REMOTE_WAV}")
        finally:
            c.close()

    # ---- screen animations (experimental) ---------------------------------
    @staticmethod
    def _anim_paths(name):
        base = f"{ANIM_DIR}/{name}.png"
        return base + ".anim", base + ".md5"

    def _restart_lcm(self, c):
        self._run(c, "killall ubnt_lcm_gui || true")
        self._run(c, "killall ubnt_sounds_leds || true")

    @staticmethod
    def _anim_entry(conf):
        anims = conf.get("customAnimations")
        if isinstance(anims, list):
            for e in anims:
                if isinstance(e, dict) and e.get("guiId") == ANIM_GUI_ID:
                    return e
        return None

    def apply_animation(self, png: bytes, name, count, duration_ms, loop=True):
        if len(png) > MAX_BYTES:
            raise DoorbellError("That image is over the doorbell's 1 MB limit. Use fewer frames.")
        anim, md5 = self._anim_paths(name)
        c = self._connect()
        try:
            self._run_ok(c, f"test -f {LCM_CONF}")
            self._run_ok(c, f"[ -e {LCM_BAK} ] || cp {LCM_CONF} {LCM_BAK}")
            conf = self._read_json(c, LCM_CONF, LCM_CONF)
            self._run_ok(c, f"mkdir -p {ANIM_DIR}")
            self._put(c, png, anim)
            self._put(c, hashlib.md5(png).hexdigest().encode(), md5)
            anims = conf.get("customAnimations")
            if not isinstance(anims, list):
                anims = conf["customAnimations"] = []
            entry = self._anim_entry(conf)
            if entry is None:
                entry = {"guiId": ANIM_GUI_ID}
                anims.append(entry)
            entry.update(count=int(count), durationMs=int(duration_ms), enable=True,
                         file=f"{name}.png", loop=bool(loop))
            self._write_json(c, LCM_CONF, conf)
            self._restart_lcm(c)
            if not self._animation_current(c, png, name):
                raise DoorbellError("The image was sent, but the doorbell does not show it as set.")
        finally:
            c.close()

    def _animation_current(self, c, png, name):
        anim, _ = self._anim_paths(name)
        code, _, _ = self._run(c, f"test -f {LCM_CONF}")
        if code != 0:
            return False
        e = self._anim_entry(self._read_json(c, LCM_CONF, LCM_CONF))
        return bool(e and e.get("enable") and e.get("file") == f"{name}.png"
                    and self._remote_md5(c, anim) == hashlib.md5(png).hexdigest())

    def animation_matches(self, png: bytes, name):
        c = self._connect()
        try:
            return self._animation_current(c, png, name)
        finally:
            c.close()

    def reset_animation(self, name=None):
        c = self._connect()
        try:
            self._run_ok(c, f"[ -e {LCM_BAK} ] && cp {LCM_BAK} {LCM_CONF} || true")
            if name:
                anim, md5 = self._anim_paths(name)
                self._run(c, f"rm -f {anim} {md5}")
            self._restart_lcm(c)
        finally:
            c.close()

    # ---- idle-screen animation -----------------------------------------------
    def _read_lcm(self, c):
        code, raw, err = self._run(c, f"cat {shlex.quote(LCM_CONF)}")
        if code != 0:
            raise DoorbellError("The doorbell's display settings file was not found, "
                                "so images can't be changed on this firmware.")
        try:
            conf = json.loads(raw)
        except ValueError:
            raise DoorbellError(f"{LCM_CONF} is not plain JSON, so it was left untouched.")
        if not isinstance(conf, dict):
            raise DoorbellError(f"{LCM_CONF} has an unexpected layout, so it was left untouched.")
        return conf

    @staticmethod
    def _anim_entry(conf, gui_id):
        entries = conf.get("customAnimations")
        if isinstance(entries, list):
            for e in entries:
                if isinstance(e, dict) and e.get("guiId") == gui_id:
                    return e
        return None

    def _restart_display(self, c):
        # The doorbell restarts these itself. The sound process is restarted too, or the display
        # does not refresh until the button is pressed.
        self._run(c, "killall ubnt_lcm_gui || true")
        self._run(c, "killall ubnt_sounds_leds || true")

    def read_lcm_text(self):
        c = self._connect()
        try:
            self._read_lcm(c)
            return self._run_ok(c, f"cat {shlex.quote(LCM_CONF)}")
        finally:
            c.close()

    def restore_lcm_text(self, text):
        try:
            if not isinstance(json.loads(text), dict):
                raise ValueError
        except ValueError:
            raise DoorbellError("That backup is not a valid display settings file.")
        c = self._connect()
        try:
            self._put(c, text.encode(), LCM_CONF)
            self._restart_display(c)
        finally:
            c.close()

    def apply_image(self, strip: bytes, frames: int, duration_ms: int, gui_id=DEFAULT_GUI, previous=None):
        """Put a strip on the doorbell's idle screen. Returns the file name used on the doorbell."""
        if len(strip) > MAX_BYTES:
            raise DoorbellError("That image is over the doorbell's 1 MB limit. Shorten it or lower the frame rate.")
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,30}", gui_id or ""):
            raise DoorbellError("The screen ID should be capital letters, such as WELCOME.")
        c = self._connect()
        try:
            self._run_ok(c, f"[ -e {LCM_BAK} ] || cp {LCM_CONF} {LCM_BAK}")
            conf = self._read_lcm(c)
            name = device_image_name(strip)
            self._run_ok(c, f"mkdir -p {ANIM_DIR}")
            self._put(c, strip, f"{ANIM_DIR}/{name}.anim")
            self._put(c, hashlib.md5(strip).hexdigest().encode(), f"{ANIM_DIR}/{name}.md5")
            entries = conf.get("customAnimations")
            if not isinstance(entries, list):
                entries = conf["customAnimations"] = []
            entry = self._anim_entry(conf, gui_id)
            if entry is None:
                entry = {"guiId": gui_id}
                entries.append(entry)
            entry.update({"count": int(frames), "durationMs": int(duration_ms), "enable": True,
                          "file": name, "loop": True})
            self._put(c, json.dumps(conf, indent=2).encode(), LCM_CONF)
            if previous and previous != name and GUID_PNG.match(previous):
                # Never remove a file that the original settings, or another screen, still refer to.
                keep = {e.get("file") for e in entries if isinstance(e, dict) and e is not entry}
                code, raw, _ = self._run(c, f"cat {shlex.quote(LCM_BAK)}")
                if code == 0:
                    try:
                        keep |= {e.get("file") for e in (json.loads(raw).get("customAnimations") or []) if isinstance(e, dict)}
                    except (ValueError, AttributeError):
                        pass
                if previous not in keep:
                    self._run(c, f"rm -f {ANIM_DIR}/{previous}.anim {ANIM_DIR}/{previous}.md5")
            self._restart_display(c)
            if not self._image_is_current(c, strip, frames, duration_ms, gui_id):
                raise DoorbellError("The image was sent, but the doorbell does not show it as set. "
                                    "Collect diagnostics and check the display animations section.")
            return name
        finally:
            c.close()

    def _image_is_current(self, c, strip, frames, duration_ms, gui_id):
        conf = self._read_lcm(c)
        e = self._anim_entry(conf, gui_id)
        name = device_image_name(strip)
        return bool(e and e.get("enable") and e.get("file") == name
                    and e.get("count") == int(frames) and e.get("durationMs") == int(duration_ms)
                    and self._remote_md5(c, f"{ANIM_DIR}/{name}.anim") == hashlib.md5(strip).hexdigest())

    def matches_image(self, strip: bytes, frames: int, duration_ms: int, gui_id=DEFAULT_GUI):
        c = self._connect()
        try:
            return self._image_is_current(c, strip, frames, duration_ms, gui_id)
        finally:
            c.close()

    def reset_image(self, name=None, gui_id=DEFAULT_GUI):
        """Put back whatever animation the doorbell had on this screen before, and remove our file."""
        c = self._connect()
        try:
            conf = self._read_lcm(c)
            original = None
            code, raw, _ = self._run(c, f"cat {shlex.quote(LCM_BAK)}")
            if code == 0:
                try:
                    original = self._anim_entry(json.loads(raw), gui_id)
                except ValueError:
                    original = None
            entries = [e for e in (conf.get("customAnimations") or [])
                       if not (isinstance(e, dict) and e.get("guiId") == gui_id)]
            if original:
                entries.append(original)
            conf["customAnimations"] = entries
            self._put(c, json.dumps(conf, indent=2).encode(), LCM_CONF)
            if name and GUID_PNG.match(name) and not (original and original.get("file") == name):
                self._run(c, f"rm -f {ANIM_DIR}/{name}.anim {ANIM_DIR}/{name}.md5")
            self._restart_display(c)
        finally:
            c.close()
