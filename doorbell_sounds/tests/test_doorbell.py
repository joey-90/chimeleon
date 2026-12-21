import hashlib
import json
import unittest

import doorbell as d
from tests.fakes import FakeDoorbell, PROTECT_ENTRY

WAV = b"RIFF" + b"x" * 1000


def entry(conf):
    return next(e for e in conf["customSounds"] if e.get("soundStateName") == d.RING_STATE)


class DoorbellTests(unittest.TestCase):
    def conf(self, db):
        return json.loads(db.fs[d.CONF_PATH])

    def test_list_format_creates_entry_and_md5_without_newline(self):
        db = FakeDoorbell({"customSounds": [], "speakerVolume": 70})
        db.apply(WAV, 80)
        e = entry(self.conf(db))
        self.assertEqual((e["file"], e["enable"], e["volume"]), ("custom.wav", True, 80))
        self.assertEqual(db.fs[d.PERSIST_MD5], hashlib.md5(WAV).hexdigest().encode())  # no trailing newline
        self.assertTrue(db.matches(WAV, 80))
        self.assertFalse(db.matches(WAV, 50))
        self.assertFalse(db.matches(b"other"))
        self.assertEqual(db.killed, 1)

    def test_list_format_updates_existing_entry_and_keeps_others(self):
        db = FakeDoorbell({"customSounds": [{"enable": False, "file": "x.wav", "soundStateName": d.RING_STATE, "volume": 5},
                                            {"soundStateName": "OTHER"}]})
        db.apply(WAV)
        sounds = self.conf(db)["customSounds"]
        self.assertEqual(len(sounds), 2)
        self.assertEqual((sounds[0]["enable"], sounds[0]["file"], sounds[0]["volume"]), (True, "custom.wav", 5))

    def test_dict_format(self):
        db = FakeDoorbell({"customSounds": {"sounds_ring_button": "default.wav"}, "speakerVolume": 70})
        db.apply(WAV, 90)
        c = self.conf(db)
        self.assertEqual(c["customSounds"]["sounds_ring_button"], d.CONF_REL_WAV)
        self.assertEqual(c["speakerVolume"], 90)
        self.assertTrue(db.matches(WAV, 90))

    def test_missing_custom_sounds_key_treated_as_new_format(self):
        db = FakeDoorbell({"speakerVolume": 70})
        db.apply(WAV)
        self.assertIsInstance(self.conf(db)["customSounds"], list)

    def test_rejects_oversize(self):
        db = FakeDoorbell({"customSounds": []})
        with self.assertRaises(d.DoorbellError):
            db.apply(b"x" * (d.MAX_BYTES + 1))

    def test_bad_config_is_left_alone(self):
        db = FakeDoorbell({})
        db.fs[d.CONF_PATH] = b"not json"
        with self.assertRaises(d.DoorbellError):
            db.apply(WAV)
        self.assertEqual(db.fs[d.CONF_PATH], b"not json")

    def test_test_reports_format_and_firmware(self):
        db = FakeDoorbell({"customSounds": []})
        msg, fw = db.test()
        self.assertIn("newer (list)", msg)
        self.assertEqual(fw, "5.6.27")

    def test_backup_roundtrip(self):
        db = FakeDoorbell({"customSounds": [], "speakerVolume": 70})
        original = db.read_conf_text()
        db.apply(WAV, 100)
        db.restore_conf_text(original)
        self.assertEqual(self.conf(db)["customSounds"], [])
        with self.assertRaises(d.DoorbellError):
            db.restore_conf_text("[1, 2]")

    def test_diagnostics_has_sections(self):
        db = FakeDoorbell({"customSounds": []})
        text = db.diagnostics()
        for part in ("### firmware", "### sound settings", "format: list (newer)", "### tool"):
            self.assertIn(part, text)
        self.assertNotIn("password", text.lower())


STRIP = b"\x89PNG" + b"y" * 5000


class ImageTests(unittest.TestCase):
    def lcm(self, db):
        return json.loads(db.fs[d.LCM_CONF])

    def entry(self, db, gui="WELCOME"):
        return next(e for e in self.lcm(db)["customAnimations"] if e["guiId"] == gui)

    def test_apply_replaces_screen_entry_and_matches_protects_naming(self):
        db = FakeDoorbell({"customSounds": []})
        name = db.apply_image(STRIP, 36, 3000)
        self.assertRegex(name, d.GUID_PNG)
        e = self.entry(db)
        self.assertEqual((e["file"], e["count"], e["durationMs"], e["enable"], e["loop"]), (name, 36, 3000, True, True))
        self.assertEqual(len(self.lcm(db)["customAnimations"]), 1)           # replaced, not duplicated
        self.assertEqual(self.lcm(db)["other"], 1)                            # other settings untouched
        self.assertEqual(db.fs[f"{d.ANIM_DIR}/{name}.anim"], STRIP)
        self.assertEqual(db.fs[f"{d.ANIM_DIR}/{name}.md5"], hashlib.md5(STRIP).hexdigest().encode())  # 32 bytes, no newline
        self.assertEqual(db.killed, 2)                                        # display and sound processes restarted
        self.assertTrue(db.matches_image(STRIP, 36, 3000))
        self.assertFalse(db.matches_image(STRIP, 36, 2000))
        self.assertFalse(db.matches_image(b"other", 36, 3000))
        self.assertIn(d.LCM_BAK, db.fs)                                       # first-seen copy kept on the doorbell

    def test_previous_file_removed_but_never_protects_own(self):
        db = FakeDoorbell({"customSounds": []})
        first = db.apply_image(STRIP, 10, 1000)
        second = db.apply_image(STRIP + b"2", 10, 1000, previous=first)
        self.assertNotIn(f"{d.ANIM_DIR}/{first}.anim", db.fs)
        self.assertIn(f"{d.ANIM_DIR}/{second}.anim", db.fs)
        db.apply_image(STRIP + b"3", 10, 1000, previous=PROTECT_ENTRY["file"])
        self.assertIn(f"{d.ANIM_DIR}/{PROTECT_ENTRY['file']}.anim", db.fs)   # Protect's file is still there (we only delete files we recorded)
        db.apply_image(STRIP + b"4", 10, 1000, previous="../../etc/passwd")  # unsafe names are ignored

    def test_creates_entry_for_other_screens_and_missing_list(self):
        db = FakeDoorbell({"customSounds": []}, lcm={"x": 1})
        db.apply_image(STRIP, 5, 500, gui_id="RING")
        self.assertEqual(self.entry(db, "RING")["count"], 5)
        with self.assertRaises(d.DoorbellError):
            db.apply_image(STRIP, 5, 500, gui_id="bad id")

    def test_reset_restores_protects_animation(self):
        db = FakeDoorbell({"customSounds": []})
        name = db.apply_image(STRIP, 36, 3000)
        db.reset_image(name)
        self.assertEqual(self.entry(db), PROTECT_ENTRY)
        self.assertNotIn(f"{d.ANIM_DIR}/{name}.anim", db.fs)
        self.assertIn(f"{d.ANIM_DIR}/{PROTECT_ENTRY['file']}.anim", db.fs)

    def test_reset_removes_entry_when_there_was_none(self):
        db = FakeDoorbell({"customSounds": []}, lcm={"customAnimations": []})
        name = db.apply_image(STRIP, 3, 300)
        db.reset_image(name)
        self.assertEqual(self.lcm(db)["customAnimations"], [])

    def test_oversize_and_missing_settings_file(self):
        db = FakeDoorbell({"customSounds": []})
        with self.assertRaises(d.DoorbellError):
            db.apply_image(b"x" * (d.MAX_BYTES + 1), 3, 300)
        db = FakeDoorbell({"customSounds": []}, lcm=False)
        with self.assertRaises(d.DoorbellError) as cm:
            db.apply_image(STRIP, 3, 300)
        self.assertIn("display settings file was not found", str(cm.exception))

    def test_display_backup_roundtrip(self):
        db = FakeDoorbell({"customSounds": []})
        before = db.read_lcm_text()
        db.apply_image(STRIP, 36, 3000)
        db.restore_lcm_text(before)
        self.assertEqual(self.entry(db), PROTECT_ENTRY)
        with self.assertRaises(d.DoorbellError):
            db.restore_lcm_text("not json")

    def test_diagnostics_show_animations(self):
        text = FakeDoorbell({"customSounds": []}).diagnostics()
        self.assertIn("display animations", text)
        self.assertIn('"count": 57', text)
        self.assertIn("6e6accc0-fbc8-11b1-3820-29b877920fe2.png", text)


if __name__ == "__main__":
    unittest.main()


class VolumeKeyTests(unittest.TestCase):
    def test_global_volume_keys_follow_when_present(self):
        db = FakeDoorbell({"customSounds": [], "ringVolume": 80, "speakerVolume": 70})
        db.apply(b"RIFFxxxx", volume=30)
        conf = json.loads(db.fs[d.CONF_PATH])
        self.assertEqual((conf["ringVolume"], conf["speakerVolume"]), (30, 30))
        self.assertEqual(conf["customSounds"][0]["volume"], 30)

    def test_global_volume_keys_not_created(self):
        db = FakeDoorbell({"customSounds": []})
        db.apply(b"RIFFxxxx", volume=30)
        conf = json.loads(db.fs[d.CONF_PATH])
        self.assertNotIn("ringVolume", conf)

    def test_volume_untouched_when_blank(self):
        db = FakeDoorbell({"customSounds": [], "ringVolume": 80})
        db.apply(b"RIFFxxxx")
        self.assertEqual(json.loads(db.fs[d.CONF_PATH])["ringVolume"], 80)

