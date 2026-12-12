"""Publishes sensors to Home Assistant through MQTT discovery."""

import json
import logging
import re
import threading

import paho.mqtt.client as mqtt

from .config import Config

log = logging.getLogger("wattdunit")


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


class Publisher:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.node = slug(cfg.server.name)
        self.status_topic = f"wattdunit/{self.node}/status"
        self.announced = {}
        self.reconnected = threading.Event()

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id=f"wattdunit-{self.node}")
        if cfg.mqtt.username:
            self.client.username_pw_set(cfg.mqtt.username, cfg.mqtt.password or None)
        if cfg.mqtt.tls:
            self.client.tls_set(ca_certs=cfg.mqtt.ca_file or None)
        self.client.will_set(self.status_topic, "offline", qos=1, retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_connect_fail = lambda *_: log.warning(
            "cannot reach MQTT broker %s:%s, retrying", cfg.mqtt.host, cfg.mqtt.port)
        self.client.on_disconnect = self._on_disconnect

    def start(self):
        self.client.connect_async(self.cfg.mqtt.host, self.cfg.mqtt.port)
        self.client.loop_start()  # connects and reconnects in the background

    def stop(self):
        if self.client.is_connected():
            info = self.client.publish(self.status_topic, "offline", qos=1, retain=True)
            try:
                info.wait_for_publish(timeout=3)
            except (RuntimeError, ValueError):
                pass
        self.client.disconnect()
        self.client.loop_stop()

    def _on_connect(self, client, userdata, flags, reason, properties):
        if reason.is_failure:
            log.error("MQTT broker refused the connection: %s", reason)
            return
        log.info("connected to MQTT broker %s:%s", self.cfg.mqtt.host, self.cfg.mqtt.port)
        client.publish(self.status_topic, "online", qos=1, retain=True)
        self.reconnected.set()

    def _on_disconnect(self, client, userdata, flags, reason, properties):
        if reason.is_failure:
            log.warning("disconnected from MQTT broker: %s", reason)

    def publish(self, sensors: dict[str, tuple[str, float | None]]):
        if not self.client.is_connected():
            return
        if self.reconnected.is_set():
            self.reconnected.clear()
            self.announced.clear()  # the broker may have lost its retained messages
        for key, (name, watts) in sensors.items():
            key = slug(key)
            topic = f"wattdunit/{self.node}/{key}/watts"
            if self.announced.get(key) != name:
                self.client.publish(
                    f"{self.cfg.mqtt.discovery_prefix}/sensor/wattdunit_{self.node}/{key}/config",
                    json.dumps(self._discovery(key, name, topic)), qos=1, retain=True)
                self.announced[key] = name
            # Home Assistant shows the payload "None" as unknown.
            self.client.publish(topic, "None" if watts is None else f"{watts:.1f}")

    def _discovery(self, key: str, name: str, topic: str) -> dict:
        return {
            "name": name,
            "unique_id": f"wattdunit_{self.node}_{key}",
            "state_topic": topic,
            "availability_topic": self.status_topic,
            "expire_after": int(max(30, self.cfg.server.interval * 3)),
            "device_class": "power",
            "state_class": "measurement",
            "unit_of_measurement": "W",
            "suggested_display_precision": 1,
            "device": {
                "identifiers": [f"wattdunit_{self.node}"],
                "name": self.cfg.server.name,
                "model": "Linux power meter",
            },
            "origin": {"name": "wattdunit"},
        }
