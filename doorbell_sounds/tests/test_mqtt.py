import json
import unittest

import mqtt_bridge as m


class FakeClient:
    def __init__(self):
        self.pub, self.subs = [], []

    def publish(self, topic, payload=None, retain=False):
        self.pub.append((topic, payload, retain))

    def subscribe(self, topics):
        self.subs.append(topics)


class Msg:
    def __init__(self, topic, payload):
        self.topic, self.payload = topic, payload.encode()


class MqttTests(unittest.TestCase):
    def make(self):
        self.calls = []
        b = m.Bridge(lambda: {"host": "192.168.10.135", "mqtt_prefix": "homeassistant"},
                     lambda: ["ding", "boo"], lambda: {"active": "ding", "active_image": "pumpkin", "automation": True, "last_result": "ok"},
                     lambda sid: self.calls.append(("sound", sid)),
                     lambda on: self.calls.append(("auto", on)),
                     lambda: self.calls.append(("check",)),
                     get_images=lambda: ["pumpkin"], on_image=lambda iid: self.calls.append(("image", iid)))
        b.node = m.node_id("192.168.10.135")
        b.client = FakeClient()
        return b

    def test_node_id(self):
        self.assertEqual(m.node_id("192.168.10.135"), "chimeleon_192_168_10_135")
        self.assertEqual(m.node_id(""), "chimeleon_doorbell")

    def test_discovery_payloads(self):
        d = m.discovery("homeassistant", "n1", ["a", "b"])
        self.assertEqual(len(d), 5)
        sel = d["homeassistant/select/n1/sound/config"]
        self.assertEqual(sel["options"], ["a", "b"])
        self.assertEqual(sel["unique_id"], "n1_sound")
        json.dumps(d)  # serialisable
        self.assertEqual(m.discovery("x", "n1", [])["x/select/n1/sound/config"]["options"], [m.NONE])
        img = m.discovery("homeassistant", "n1", ["a"], ["pumpkin", "snow"])["homeassistant/select/n1/image/config"]
        self.assertEqual((img["options"], img["unique_id"]), (["pumpkin", "snow"], "n1_image"))

    def test_connect_publishes_discovery_and_state(self):
        b = self.make()
        b._on_connect(b.client, None, {}, 0)
        topics = [t for t, _, _ in b.client.pub]
        self.assertTrue(any("/select/" in t for t in topics))
        self.assertIn("chimeleon/chimeleon_192_168_10_135/sound/state", topics)
        self.assertIn("chimeleon/chimeleon_192_168_10_135/image/state", topics)
        self.assertTrue(b.connected)

    def test_refused_connection(self):
        b = self.make()
        b._on_connect(b.client, None, {}, 5)
        self.assertFalse(b.connected)

    def test_commands(self):
        b = self.make()
        t = m.topics(b.node)
        import time
        for topic, payload in ((t["sound_set"], "boo"), (t["sound_set"], "nonsense"), (t["auto_set"], "OFF"), (t["check"], "PRESS"),
                               (t["image_set"], "pumpkin"), (t["image_set"], "nonsense")):
            b._on_message(b.client, None, Msg(topic, payload))
        time.sleep(0.3)
        self.assertEqual(sorted(map(str, self.calls)), sorted(map(str, [("sound", "boo"), ("auto", False), ("check",), ("image", "pumpkin")])))


if __name__ == "__main__":
    unittest.main()
