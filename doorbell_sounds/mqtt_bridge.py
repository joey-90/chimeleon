"""Optional MQTT bridge: Home Assistant discovery plus control of the doorbell sound.

Entities created in Home Assistant (all optional, only if an MQTT broker is configured):
  * select  "Ring sound"  - pick which sound is on the doorbell
  * select  "Idle image"  - pick which image is on the doorbell's idle screen
  * switch  "Scheduling"  - turn presets/schedules/quiet hours on or off
  * sensor  "Status"      - result of the last check
  * button  "Check now"
"""
import json
import re
import threading

try:
    import paho.mqtt.client as mqtt
except ImportError:  # optional dependency
    mqtt = None

NONE = "(none)"


def node_id(host):
    slug = re.sub(r"[^a-z0-9]+", "_", (host or "doorbell").lower()).strip("_") or "doorbell"
    return "chimeleon_" + slug


def topics(node):
    base = f"chimeleon/{node}"
    return {"avail": f"{base}/availability",
            "sound_state": f"{base}/sound/state", "sound_set": f"{base}/sound/set",
            "auto_state": f"{base}/automation/state", "auto_set": f"{base}/automation/set",
            "image_state": f"{base}/image/state", "image_set": f"{base}/image/set",
            "status": f"{base}/status", "check": f"{base}/check/press"}


def discovery(prefix, node, sounds, images=()):
    """Return {topic: payload_dict} for Home Assistant MQTT discovery."""
    t = topics(node)
    device = {"identifiers": [node], "name": "Doorbell sounds", "model": "Chimeleon"}
    common = {"availability_topic": t["avail"], "device": device}
    return {
        f"{prefix}/select/{node}/sound/config": {
            **common, "name": "Ring sound", "unique_id": f"{node}_sound", "icon": "mdi:bell-ring",
            "state_topic": t["sound_state"], "command_topic": t["sound_set"],
            "options": list(sounds) or [NONE]},
        f"{prefix}/select/{node}/image/config": {
            **common, "name": "Idle image", "unique_id": f"{node}_image", "icon": "mdi:image-frame",
            "state_topic": t["image_state"], "command_topic": t["image_set"],
            "options": list(images) or [NONE]},
        f"{prefix}/switch/{node}/automation/config": {
            **common, "name": "Scheduling", "unique_id": f"{node}_automation", "icon": "mdi:calendar-clock",
            "state_topic": t["auto_state"], "command_topic": t["auto_set"],
            "payload_on": "ON", "payload_off": "OFF"},
        f"{prefix}/sensor/{node}/status/config": {
            **common, "name": "Status", "unique_id": f"{node}_status", "icon": "mdi:doorbell",
            "state_topic": t["status"]},
        f"{prefix}/button/{node}/check/config": {
            **common, "name": "Check now", "unique_id": f"{node}_check", "icon": "mdi:refresh",
            "command_topic": t["check"], "payload_press": "PRESS"},
    }


class Bridge:
    def __init__(self, get_cfg, get_sounds, get_status, on_sound, on_automation, on_check, log=print,
                 get_images=lambda: [], on_image=None):
        self.get_cfg, self.get_sounds, self.get_status = get_cfg, get_sounds, get_status
        self.get_images, self.on_image = get_images, on_image
        self.on_sound, self.on_automation, self.on_check, self.log = on_sound, on_automation, on_check, log
        self.client = None
        self.node = node_id("")
        self.connected = False
        self._last_sounds = None

    # ---- lifecycle -------------------------------------------------------
    def start(self):
        self.stop()
        cfg = self.get_cfg()
        if not cfg.get("mqtt_host"):
            return
        if mqtt is None:
            self.log("MQTT is configured but the paho-mqtt library is not installed in this image.")
            return
        self.node = node_id(cfg.get("host"))
        t = topics(self.node)
        try:
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self.node)
        except AttributeError:  # paho 1.x
            client = mqtt.Client(client_id=self.node)
        if cfg.get("mqtt_user"):
            client.username_pw_set(cfg["mqtt_user"], cfg.get("mqtt_pass") or None)
        client.will_set(t["avail"], "offline", retain=True)
        client.on_connect, client.on_message, client.on_disconnect = self._on_connect, self._on_message, self._on_disconnect
        client.reconnect_delay_set(1, 60)
        try:
            client.connect_async(cfg["mqtt_host"], int(cfg.get("mqtt_port") or 1883), 30)
            client.loop_start()
        except Exception as e:
            self.log(f"MQTT could not start: {e}")
            return
        self.client = client

    def stop(self):
        c, self.client, self.connected, self._last_sounds = self.client, None, False, None
        if c is not None:
            try:
                c.publish(topics(self.node)["avail"], "offline", retain=True)
                c.loop_stop()
                c.disconnect()
            except Exception:
                pass

    # ---- callbacks (paho 1.x and 2.x signatures) --------------------------
    def _on_connect(self, client, userdata, flags, rc, *extra):
        failed = getattr(rc, "is_failure", None)
        if failed is None:
            failed = rc != 0
        if failed:
            self.log(f"MQTT connection refused ({rc}).")
            return
        t = topics(self.node)
        self.connected = True
        client.subscribe([(t["sound_set"], 0), (t["image_set"], 0), (t["auto_set"], 0), (t["check"], 0)])
        client.publish(t["avail"], "online", retain=True)
        self._publish_discovery(self.get_sounds(), self.get_images())
        self.publish_state()
        self.log("MQTT connected.")

    def _on_disconnect(self, *args):
        self.connected = False

    def _on_message(self, client, userdata, msg):
        t = topics(self.node)
        payload = msg.payload.decode(errors="replace").strip()
        if msg.topic == t["sound_set"] and payload in self.get_sounds():
            self._bg(self.on_sound, payload)
        elif msg.topic == t["image_set"] and self.on_image and payload in self.get_images():
            self._bg(self.on_image, payload)
        elif msg.topic == t["auto_set"]:
            self._bg(self.on_automation, payload.upper() == "ON")
        elif msg.topic == t["check"]:
            self._bg(self.on_check)

    def _bg(self, fn, *args):
        def run():
            try:
                fn(*args)
            except Exception as e:
                self.log(f"MQTT command failed: {e}")
            self.publish_state()
        threading.Thread(target=run, daemon=True).start()

    # ---- publishing -------------------------------------------------------
    def _publish_discovery(self, sounds, images=()):
        prefix = self.get_cfg().get("mqtt_prefix") or "homeassistant"
        for topic, payload in discovery(prefix, self.node, sounds, images).items():
            self.client.publish(topic, json.dumps(payload), retain=True)
        self._last_sounds = (list(sounds), list(images))

    def publish_state(self):
        c = self.client
        if c is None or not self.connected:
            return
        try:
            sounds, images = self.get_sounds(), self.get_images()
            st, t = self.get_status(), topics(self.node)
            if (sounds, images) != self._last_sounds:
                self._publish_discovery(sounds, images)
            if st.get("active") in sounds:
                c.publish(t["sound_state"], st["active"], retain=True)
            if st.get("active_image") in images:
                c.publish(t["image_state"], st["active_image"], retain=True)
            c.publish(t["auto_state"], "ON" if st.get("automation") else "OFF", retain=True)
            c.publish(t["status"], (st.get("last_result") or "")[:250], retain=True)
        except Exception as e:
            self.log(f"MQTT publish failed: {e}")
