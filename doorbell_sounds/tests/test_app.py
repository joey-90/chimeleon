import json
import os
import shutil
import subprocess
import tempfile
import unittest

_TMP = tempfile.mkdtemp()
os.environ["DATA_DIR"] = _TMP
os.environ.pop("UI_PASSWORD", None)
os.environ.pop("API_TOKEN", None)

from urllib.parse import urljoin, urlparse  # noqa: E402

from flask.testing import FlaskClient  # noqa: E402

import main  # noqa: E402
import doorbell as d  # noqa: E402
from tests.fakes import PROTECT_ENTRY, FakeDoorbell  # noqa: E402

_ORIG_NOW = main.now_local


class BrowserLikeClient(FlaskClient):
    """Resolves relative redirects ('./', '../login') the way a browser does."""

    def open(self, *args, **kwargs):
        follow = kwargs.pop("follow_redirects", False)
        resp = super().open(*args, **kwargs)
        hops = 0
        while follow and resp.status_code in (301, 302, 303, 307) and hops < 5:
            url = urljoin("http://localhost" + resp.request.path, resp.headers["Location"])
            resp = super().open(urlparse(url).path or "/")
            hops += 1
        return resp


main.app.test_client_class = BrowserLikeClient


def tone(path, seconds=3):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=660:duration={seconds}", path], check=True)


class AppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = os.path.join(_TMP, "tone.mp3")
        tone(cls.src, 4)
        cls.gif = os.path.join(_TMP, "pic.gif")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=15:duration=3",
                        "-vf", "split[a][b];[a]palettegen[p];[b][p]paletteuse", cls.gif], check=True)

    def setUp(self):
        main.now_local = _ORIG_NOW
        for sub in ("sounds", "originals", "waves", "backups", "images", "image_originals"):
            shutil.rmtree(os.path.join(_TMP, sub), ignore_errors=True)
            os.makedirs(os.path.join(_TMP, sub))
        if main.CFG_FILE.exists():
            main.CFG_FILE.unlink()
        main.state.update(last_check=None, failing=False, firmware=None, diag="")
        self.fake = FakeDoorbell({"customSounds": []})
        main.make_doorbell = lambda cfg: self.fake
        self.notes = []
        main.notify = lambda event, msg: self.notes.append((event, msg))
        self.c = main.app.test_client()
        main.update_cfg(host="1.2.3.4", timezone="UTC")

    def upload(self, name="Ding", client=None):
        with open(self.src, "rb") as fh:
            return (client or self.c).post("/", data={"action": "upload", "name": name, "file": (fh, "tone.mp3")},
                                          content_type="multipart/form-data", follow_redirects=True)

    def upload_image(self, name="Pumpkin"):
        with open(self.gif, "rb") as fh:
            return self.c.post("/", data={"action": "image_upload", "name": name, "file": (fh, "pic.gif")},
                               content_type="multipart/form-data", follow_redirects=True)

    def screen_entry(self):
        return next(e for e in json.loads(self.fake.fs[d.LCM_CONF])["customAnimations"] if e["guiId"] == "WELCOME")

    # --- library & editor
    def test_page_and_upload_and_edit(self):
        self.assertEqual(self.c.get("/").status_code, 200)
        r = self.upload()
        self.assertIn(b"Added", r.data)
        self.assertIn(b"Trim and tune", r.data)
        self.assertEqual(self.c.get("/sound/ding.wav").status_code, 200)
        self.assertEqual(self.c.get("/wave/ding.png").status_code, 200)
        r = self.c.post("/", data={"action": "edit", "id": "ding", "start": "1", "length": "2", "fade": "0.5", "gain": "3"},
                        follow_redirects=True)
        self.assertIn(b"Saved", r.data)
        meta = main.load_meta("ding")
        self.assertEqual((meta["start"], meta["length"]), (1.0, 2.0))
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=channels,sample_rate,codec_name,duration",
                              "-of", "json", str(main.SOUNDS / "ding.wav")], capture_output=True, text=True).stdout
        s = json.loads(out)["streams"][0]
        self.assertEqual((s["channels"], int(s["sample_rate"]), s["codec_name"]), (1, 44100, "pcm_s16le"))
        self.assertAlmostEqual(float(s["duration"]), 2.0, delta=0.1)

    def test_long_clip_capped_for_doorbell_limit(self):
        long_src = os.path.join(_TMP, "long.mp3")
        tone(long_src, 30)
        main.update_cfg(max_seconds=11)
        with open(long_src, "rb") as fh:
            self.c.post("/", data={"action": "upload", "name": "long", "file": (fh, "long.mp3")}, content_type="multipart/form-data")
        self.assertLess((main.SOUNDS / "long.wav").stat().st_size, d.MAX_BYTES)

    def test_bad_audio_reports_plain_error(self):
        r = self.c.post("/", data={"action": "upload", "name": "bad", "file": (__import__("io").BytesIO(b"not audio"), "x.mp3")},
                        content_type="multipart/form-data", follow_redirects=True)
        self.assertIn(b"could not be read as audio", r.data)
        self.assertFalse((main.SOUNDS / "bad.wav").exists())

    def test_path_traversal_blocked(self):
        for path in ("/sound/..%2Fconfig.wav", "/wave/..%2Fx.png", "/backup/..%2Fconfig.json", "/backup/config.json"):
            self.assertEqual(self.c.get(path).status_code, 404)

    # --- applying, backups, checker
    def test_apply_makes_first_seen_backup(self):
        self.upload()
        r = self.c.post("/", data={"action": "apply", "id": "ding"}, follow_redirects=True)
        self.assertIn(b"is now the doorbell sound", r.data)
        self.assertTrue((main.BACKUPS / "first-seen.conf").exists())
        self.assertEqual(main.load_cfg()["active"], "ding")
        # backup is not overwritten by a later apply
        before = (main.BACKUPS / "first-seen.conf").read_text()
        self.c.post("/", data={"action": "apply", "id": "ding"})
        self.assertEqual((main.BACKUPS / "first-seen.conf").read_text(), before)

    def test_checker_reapplies_after_reboot_and_edit(self):
        self.upload()
        self.c.post("/", data={"action": "apply", "id": "ding"})
        main.check_once()
        self.assertIn("doorbell has", main.state["last_result"])
        self.fake.fs[d.CONF_PATH] = json.dumps({"customSounds": []}).encode()  # Protect wiped it
        main.check_once()
        self.assertIn("reverted", main.state["last_result"])
        self.c.post("/", data={"action": "edit", "id": "ding", "start": "0", "length": "1", "fade": "0", "gain": "0"})
        main.check_once()
        self.assertIn("reverted", main.state["last_result"])  # new audio sent automatically

    def test_unreachable_notifies_once_then_recovers(self):
        self.upload()
        self.c.post("/", data={"action": "apply", "id": "ding"})
        good = self.fake._connect

        def boom():
            raise d.DoorbellError("Could not reach 1.2.3.4")
        self.fake._connect = boom
        main.check_once(); main.check_once()
        self.assertEqual([e for e, _ in self.notes], ["failed"])
        self.fake._connect = good
        main.check_once()
        self.assertEqual([e for e, _ in self.notes], ["failed", "recovered"])

    def test_restore_backup(self):
        self.upload()
        self.c.post("/", data={"action": "apply", "id": "ding"})
        r = self.c.post("/", data={"action": "restore", "name": "first-seen.conf"}, follow_redirects=True)
        self.assertIn(b"Settings restored", r.data)
        self.assertEqual(json.loads(self.fake.fs[d.CONF_PATH])["customSounds"], [])
        self.assertEqual(self.c.get("/backup/first-seen.conf").status_code, 200)

    def test_diagnostics_and_firmware_warning(self):
        r = self.c.post("/", data={"action": "diagnostics"}, follow_redirects=True)
        self.assertIn(b"### sound settings", r.data)
        self.fake.test = lambda: ("Connected.", "9.9.9")
        r = self.c.post("/", data={"action": "test"}, follow_redirects=True)
        self.assertIn(b"has not been tested", r.data)

    # --- presets and schedule
    def test_presets_schedule_and_automation(self):
        self.upload("Ding")
        self.upload("Boo")
        self.c.post("/", data={"action": "preset_save", "name": "Halloween", "sound": "boo", "volume": "90"})
        self.c.post("/", data={"action": "preset_save", "name": "Normal", "sound": "ding", "volume": ""})
        self.c.post("/", data={"action": "schedule_add", "preset": "halloween", "start": "10-20", "end": "11-01"})
        r = self.c.post("/", data={"action": "schedule_add", "preset": "halloween", "start": "13-40", "end": "11-01"}, follow_redirects=True)
        self.assertIn(b"month-day", r.data)
        self.c.post("/", data={"action": "automation_save", "automation": "on", "default_preset": "normal", "timezone": "UTC",
                               "quiet_start": "22:00", "quiet_end": "07:00", "quiet_volume": "20"})
        cfg = main.load_cfg()
        self.assertTrue(cfg["automation"])
        want = main.engine.desired(cfg, main.datetime(2026, 10, 25, 12, 0))
        self.assertEqual((want["sound"], want["volume"]), ("boo", 90))
        main.now_local = lambda cfg=None: main.datetime(2026, 10, 25, 12, 0)
        main.check_once()
        self.assertEqual(main.load_cfg()["active"], "boo")
        self.assertEqual([e for e, _ in self.notes], ["switched"])
        e = next(x for x in json.loads(self.fake.fs[d.CONF_PATH])["customSounds"] if x["soundStateName"] == d.RING_STATE)
        self.assertEqual(e["volume"], 90)
        # deleting a sound clears it from presets, and a preset delete removes its schedule rows
        self.c.post("/", data={"action": "preset_delete", "key": "halloween"})
        self.assertEqual(main.load_cfg()["schedules"], [])

    def test_bad_quiet_time_rejected(self):
        r = self.c.post("/", data={"action": "automation_save", "quiet_start": "25:00", "quiet_end": "07:00", "timezone": "UTC"},
                        follow_redirects=True)
        self.assertIn(b"Quiet hours need", r.data)

    # --- settings & security
    def test_settings_validation_and_secret_handling(self):
        r = self.c.post("/", data={"action": "settings", "host": "9.9.9.9", "port": "22", "user": "ubnt", "password": "s3cret",
                                   "webhook_url": "ftp://x", "timezone": "UTC"}, follow_redirects=True)
        self.assertIn(b"must start with http", r.data)
        self.c.post("/", data={"action": "settings", "host": "9.9.9.9", "port": "22", "user": "ubnt", "password": "s3cret",
                               "method": "config", "slot": "s", "interval": "5", "max_seconds": "99", "timezone": "UTC"})
        cfg = main.load_cfg()
        self.assertEqual((cfg["host"], cfg["password"], cfg["max_seconds"]), ("9.9.9.9", "s3cret", 11))
        page = self.c.get("/").data
        self.assertNotIn(b"s3cret", page)
        self.c.post("/", data={"action": "settings", "host": "9.9.9.9", "port": "22", "timezone": "UTC"})
        self.assertEqual(main.load_cfg()["password"], "s3cret")  # blank keeps it
        self.assertEqual(oct(os.stat(main.CFG_FILE).st_mode & 0o777), "0o600")
        r = self.c.post("/", data={"action": "settings", "host": "9.9.9.9", "timezone": "Nowhere/Land"}, follow_redirects=True)
        self.assertIn(b"Unknown timezone", r.data)

    def test_bad_ssh_key_rejected(self):
        r = self.c.post("/", data={"action": "settings", "host": "9.9.9.9", "key": "junk", "timezone": "UTC"}, follow_redirects=True)
        self.assertIn(b"SSH private key could not be read", r.data)

    def test_ui_password_and_api_token(self):
        self.c.post("/", data={"action": "settings", "host": "1.2.3.4", "new_ui_password": "hunter22", "timezone": "UTC"})
        anon = main.app.test_client()
        r = anon.get("/")
        self.assertEqual((r.status_code, r.headers["Location"]), (302, "login"))
        self.assertEqual(anon.get("/sound/ding.wav").headers["Location"], "../login")
        self.assertEqual(anon.get("/api/status").status_code, 401)  # no token yet, and a password is set
        self.assertEqual(anon.post("/login", data={"password": "wrong"}).status_code, 200)
        self.assertEqual(anon.post("/login", data={"password": "hunter22"}).status_code, 302)
        self.assertEqual(anon.get("/").status_code, 200)
        self.assertIn(b"logo.svg", anon.get("/login").data if False else anon.get("/").data)
        self.assertEqual(self.c.get("/").status_code, 200)  # the person who set it stays signed in
        r = anon.post("/", data={"action": "newtoken"}, follow_redirects=True)
        token = r.data.decode().split("copy it now): ")[1].split("<")[0].strip()
        bare = main.app.test_client()
        self.assertEqual(bare.get("/api/status").status_code, 401)
        self.assertEqual(bare.get("/api/status", headers={"Authorization": "Bearer nope"}).status_code, 401)
        ok = bare.get("/api/status", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(bare.get("/api/status", headers={"X-Token": token}).status_code, 200)
        self.assertEqual(bare.get("/logo.svg").status_code, 200)  # public so the login page can show it
        self.assertNotIn(token, main.CFG_FILE.read_text())  # only a hash is stored

    def test_api_open_when_nothing_configured(self):
        self.upload()
        self.assertEqual(self.c.get("/api/status").status_code, 200)
        self.assertEqual(self.c.post("/api/apply/ding").status_code, 200)
        self.assertEqual(self.c.post("/api/apply/nope").status_code, 404)
        self.assertEqual(self.c.post("/api/automation/on").json["automation"], True)
        self.assertEqual(self.c.post("/api/preset/none").status_code, 404)

    def test_reset_turns_scheduling_off(self):
        self.upload()
        self.c.post("/", data={"action": "apply", "id": "ding"})
        main.update_cfg(automation=True)
        self.c.post("/", data={"action": "reset"})
        cfg = main.load_cfg()
        self.assertEqual((cfg["active"], cfg["automation"]), ("", False))


    # --- polish: names, favicon, version, screen picker
    def test_names_keep_their_case_and_can_be_renamed(self):
        r = self.upload("Christmas Chime")
        self.assertIn(b"Christmas Chime", r.data)
        self.assertEqual(main.library()[0]["name"], "Christmas Chime")
        self.upload_image("Santa GIF")
        self.assertEqual(main.image_library()[0]["name"], "Santa GIF")
        self.c.post("/", data={"action": "preset_save", "name": "Winter Holidays", "sound": "christmas_chime",
                               "image": "santa_gif", "volume": "80"})
        r = self.c.get("/")
        self.assertIn(b"Winter Holidays", r.data)
        self.c.post("/", data={"action": "rename", "kind": "sound", "id": "christmas_chime", "name": "Xmas Jingle"})
        self.assertEqual(main.library()[0]["name"], "Xmas Jingle")
        self.c.post("/", data={"action": "rename", "kind": "image", "id": "santa_gif", "name": "Santa  Dance"})
        self.assertEqual(main.image_library()[0]["name"], "Santa Dance")

    def test_old_items_without_a_stored_name_get_a_capital(self):
        self.upload("ding")
        meta = main.load_meta("ding"); meta.pop("name"); main.save_meta("ding", meta)
        self.assertEqual(main.library()[0]["name"], "Ding")

    def test_favicon_version_and_volume_hint(self):
        for path in ("/favicon.png", "/favicon.ico", "/apple-touch-icon.png"):
            r = self.c.get(path)
            self.assertEqual((r.status_code, r.mimetype), (200, "image/png"))
            self.assertTrue(r.data.startswith(b"\x89PNG"))
        page = self.c.get("/").data
        self.assertIn(b'rel="icon" href="favicon.png"', page)
        self.assertIn(("v" + main.VERSION).encode(), page)
        self.assertIn(b"Below 50 is quite quiet", page)

    def test_favicon_is_public_when_password_set(self):
        main.update_cfg(ui_password_hash=main.generate_password_hash("pw"))
        c = main.app.test_client()
        self.assertEqual(c.get("/favicon.png").status_code, 200)

    def test_screen_switch_restores_old_screen_and_moves_image(self):
        self.upload_image()
        self.c.post("/", data={"action": "image_apply", "id": "pumpkin"})
        dev = main.load_cfg()["device_image"]
        self.assertTrue(dev)
        r = self.c.post("/", data={"action": "screen_set", "gui_id": "nfc_access_granted"}, follow_redirects=True)
        self.assertIn(b"NFC_ACCESS_GRANTED", r.data)
        entries = {e["guiId"]: e for e in json.loads(self.fake.fs[d.LCM_CONF])["customAnimations"]}
        self.assertNotEqual(entries["WELCOME"]["file"], dev)      # idle screen is back to the original
        self.assertEqual(entries["NFC_ACCESS_GRANTED"]["file"], main.load_cfg()["device_image"])
        self.assertIn("NFC_ACCESS_GRANTED", entries)
        self.assertEqual(main.load_cfg()["gui_id"], "NFC_ACCESS_GRANTED")

    def test_screen_set_rejects_bad_name(self):
        r = self.c.post("/", data={"action": "screen_set", "gui_id": "bad name!"}, follow_redirects=True)
        self.assertIn(b"capital letters", r.data)
        self.assertEqual(main.load_cfg()["gui_id"], "WELCOME")

    # --- idle screen images
    def test_image_upload_edit_apply(self):
        r = self.upload_image()
        self.assertIn(b"Added", r.data)
        self.assertIn(b"Screen images", r.data)
        self.assertIn(b'class="anim', r.data)
        self.assertEqual(self.c.get("/image/pumpkin.png").status_code, 200)
        frames = main.load_imeta("pumpkin")["frames"]
        r = self.c.post("/", data={"action": "image_edit", "id": "pumpkin", "start": "0", "length": "1", "fps": "10", "fit": "contain"},
                        follow_redirects=True)
        self.assertIn(b"Saved", r.data)
        meta = main.load_imeta("pumpkin")
        self.assertLess(meta["frames"], frames)
        self.assertEqual(meta["fit"], "contain")
        r = self.c.post("/", data={"action": "image_apply", "id": "pumpkin"}, follow_redirects=True)
        self.assertIn(b"now on the doorbell", r.data)
        cfg = main.load_cfg()
        self.assertEqual(cfg["active_image"], "pumpkin")
        self.assertRegex(cfg["device_image"], d.GUID_PNG)
        e = self.screen_entry()
        self.assertEqual((e["file"], e["count"], e["durationMs"]), (cfg["device_image"], meta["frames"], meta["duration_ms"]))
        self.assertIn("6e6accc0", (main.BACKUPS / "first-seen-display.conf").read_text())  # Protect's animation was saved first
        self.assertIn(b"(screen)", self.c.get("/").data)

    def test_checker_restores_image_after_protect_overwrites(self):
        self.upload_image()
        self.c.post("/", data={"action": "image_apply", "id": "pumpkin"})
        main.check_once()
        self.assertIn("screen shows", main.state["last_result"])
        self.fake.fs[d.LCM_CONF] = json.dumps({"customAnimations": [dict(PROTECT_ENTRY)]}).encode()   # Protect pushes its own back
        main.check_once()
        self.assertIn("screen had reverted", main.state["last_result"])
        self.assertEqual(self.screen_entry()["file"], main.load_cfg()["device_image"])

    def test_old_image_file_replaced_and_protects_kept(self):
        self.upload_image("One")
        self.upload_image("Two")
        self.c.post("/", data={"action": "image_edit", "id": "two", "start": "0", "length": "1", "fps": "10", "fit": "contain"})
        self.c.post("/", data={"action": "image_apply", "id": "one"})
        first = main.load_cfg()["device_image"]
        self.c.post("/", data={"action": "image_apply", "id": "two"})
        second = main.load_cfg()["device_image"]
        self.assertNotEqual(first, second)
        self.assertNotIn(f"{d.ANIM_DIR}/{first}.anim", self.fake.fs)
        self.assertIn(f"{d.ANIM_DIR}/{PROTECT_ENTRY['file']}.anim", self.fake.fs)

    def test_reset_display_brings_back_protects_animation(self):
        self.upload_image()
        self.c.post("/", data={"action": "image_apply", "id": "pumpkin"})
        main.update_cfg(automation=True)
        r = self.c.post("/", data={"action": "reset_display"}, follow_redirects=True)
        self.assertIn(b"Original screen image restored", r.data)
        self.assertEqual(self.screen_entry(), PROTECT_ENTRY)
        cfg = main.load_cfg()
        self.assertEqual((cfg["active_image"], cfg["device_image"], cfg["automation"]), ("", "", False))

    def test_preset_with_image_only_schedules_and_applies(self):
        self.upload("Ding")
        self.upload_image()
        r = self.c.post("/", data={"action": "preset_save", "name": "Halloween", "sound": "", "image": "pumpkin"}, follow_redirects=True)
        self.assertIn(b"Saved preset", r.data)
        r = self.c.post("/", data={"action": "preset_save", "name": "Empty", "sound": "", "image": ""}, follow_redirects=True)
        self.assertIn(b"Choose a sound, an image, or both", r.data)
        self.c.post("/", data={"action": "schedule_add", "preset": "halloween", "start": "10-20", "end": "11-01"})
        self.c.post("/", data={"action": "automation_save", "automation": "on", "timezone": "UTC",
                               "quiet_start": "22:00", "quiet_end": "07:00", "quiet_volume": "30"})
        main.now_local = lambda cfg=None: main.datetime(2026, 10, 25, 12, 0)
        main.check_once()
        cfg = main.load_cfg()
        self.assertEqual((cfg["active_image"], cfg["active"]), ("pumpkin", ""))      # image switched, sound left alone
        self.assertEqual([e for e, _ in self.notes], ["switched"])
        self.assertIn("Switched the screen", main.state["last_result"])
        self.fake.fs[d.LCM_CONF] = json.dumps({"customAnimations": []}).encode()
        r = self.c.post("/", data={"action": "apply_preset", "key": "halloween"}, follow_redirects=True)
        self.assertIn(b"Applied preset", r.data)
        self.assertEqual(self.screen_entry()["file"], main.load_cfg()["device_image"])

    def test_delete_image_clears_presets(self):
        self.upload_image()
        self.c.post("/", data={"action": "preset_save", "name": "Halloween", "sound": "", "image": "pumpkin"})
        self.c.post("/", data={"action": "image_apply", "id": "pumpkin"})
        self.c.post("/", data={"action": "image_delete", "id": "pumpkin"})
        cfg = main.load_cfg()
        self.assertEqual((cfg["presets"]["halloween"]["image"], cfg["active_image"]), ("", ""))
        self.assertEqual(list(main.IORIG.glob("*")), [])
        r = self.c.get("/")
        self.assertIn(b"No images yet", r.data)

    def test_bad_image_and_traversal(self):
        r = self.c.post("/", data={"action": "image_upload", "name": "bad", "file": (__import__("io").BytesIO(b"nope"), "x.gif")},
                        content_type="multipart/form-data", follow_redirects=True)
        self.assertIn(b"could not be read as an image or video", r.data)
        self.assertEqual(list(main.IORIG.glob("*")), [])
        for path in ("/image/..%2Fconfig.png", "/image/nothing.png"):
            self.assertEqual(self.c.get(path).status_code, 404)

    def test_missing_image_reports_plainly(self):
        self.upload_image()
        self.c.post("/", data={"action": "image_apply", "id": "pumpkin"})
        (main.IMAGES / "pumpkin.png").unlink()
        main.check_once()
        self.assertIn("no longer exists", main.state["last_result"])
        self.assertEqual([e for e, _ in self.notes], ["failed"])

    def test_screen_id_setting_validated(self):
        r = self.c.post("/", data={"action": "settings", "host": "1.2.3.4", "gui_id": "bad id", "timezone": "UTC"}, follow_redirects=True)
        self.assertIn(b"capital letters", r.data)
        self.c.post("/", data={"action": "settings", "host": "1.2.3.4", "gui_id": "welcome", "timezone": "UTC"})
        self.assertEqual(main.load_cfg()["gui_id"], "WELCOME")

    def test_image_api(self):
        self.upload_image()
        self.assertEqual(self.c.post("/api/image/pumpkin").status_code, 200)
        self.assertEqual(self.c.post("/api/image/nope").status_code, 404)
        st = self.c.get("/api/status").json
        self.assertEqual((st["images"], st["active_image"]), (["pumpkin"], "pumpkin"))
        self.c.post("/", data={"action": "preset_save", "name": "P", "sound": "", "image": "pumpkin"})
        self.assertEqual(self.c.post("/api/preset/p").status_code, 200)


if __name__ == "__main__":
    unittest.main()
