"""Publishes sensors to Home Assistant through MQTT discovery."""

import json
import logging
import re
import threading
import time

import paho.mqtt.client as mqtt

from .config import Config

log = logging.getLogger("wattdunit")


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def make_client(cfg: Config, client_id: str) -> mqtt.Client:
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
    if cfg.mqtt.username:
        client.username_pw_set(cfg.mqtt.username, cfg.mqtt.password or None)
    if cfg.mqtt.tls:
        client.tls_set(ca_certs=cfg.mqtt.ca_file or None)
    return client


class ForgetError(Exception):
    pass


def forget(cfg: Config) -> int:
    """Removes this server's device and sensors from Home Assistant, by clearing the retained
    messages that announced them. Returns how many messages were cleared."""
    node = slug(cfg.server.name)
    client = make_client(cfg, f"wattdunit-{node}-forget")
    connected, refused, found = threading.Event(), [], set()

    def on_connect(client, userdata, flags, reason, properties):
        if reason.is_failure:
            refused.append(str(reason))
        else:
            client.subscribe([(f"{cfg.mqtt.discovery_prefix}/sensor/wattdunit_{node}/+/config", 1),
                              (f"wattdunit/{node}/#", 1)])
        connected.set()

    def on_message(client, userdata, message):
        if message.retain and message.payload:
            found.add(message.topic)

    client.on_connect, client.on_message = on_connect, on_message
    try:
        client.connect(cfg.mqtt.host, cfg.mqtt.port)
    except OSError as e:
        raise ForgetError(f"cannot reach MQTT broker {cfg.mqtt.host}:{cfg.mqtt.port}: {e}") from e
    client.loop_start()
    try:
        if not connected.wait(10):
            raise ForgetError("the MQTT broker did not answer")
        if refused:
            raise ForgetError(f"the MQTT broker refused the connection: {refused[0]}")
        time.sleep(3)  # retained messages arrive right after subscribing
        for topic in sorted(found):
            client.publish(topic, b"", qos=1, retain=True).wait_for_publish(5)
    finally:
        client.disconnect()
        client.loop_stop()
    return len(found)


class Publisher:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.node = slug(cfg.server.name)
        self.status_topic = f"wattdunit/{self.node}/status"
        self.announced = {}
        self.reconnected = threading.Event()

        self.client = make_client(cfg, f"wattdunit-{self.node}")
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
