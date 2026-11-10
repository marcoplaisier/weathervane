"""Publishes weather data to Home Assistant over MQTT, using MQTT discovery.

This component is optional and must never affect the display. To guarantee that:

* All network activity happens on one daemon thread. The main loop only calls
  ``publish``, which stores a copy of the data and returns immediately.
* Only the newest measurement is kept. Anything Home Assistant cannot receive in
  time is dropped, so memory use stays constant during an outage.
* Problems with the configuration, the MQTT library or the broker are logged and
  disable or delay publishing. They are never raised to the caller.

The MQTT library is imported lazily, so a missing package only disables this
component.
"""
import json
import logging
import re
import threading
from collections import deque
from configparser import ConfigParser
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Optional

from weathervane.parser import InvalidConfigException

KEEPALIVE_SECONDS = 60
LOOP_TIMEOUT_SECONDS = 1.0
INITIAL_RETRY_SECONDS = 1.0
MAX_RETRY_SECONDS = 60.0

PAYLOAD_ONLINE = "online"
PAYLOAD_OFFLINE = "offline"
PAYLOAD_ON = "ON"
PAYLOAD_OFF = "OFF"

# Home Assistant only accepts these characters in the node id of a discovery topic.
DEVICE_ID_PATTERN = re.compile(r"[a-zA-Z0-9_-]+")
TOPIC_WILDCARDS = ("+", "#")

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HomeAssistantConfig:
    host: str
    port: int = 1883
    username: Optional[str] = None
    password: Optional[str] = None
    tls: bool = False
    device_id: str = "weathervane"
    device_name: str = "Weathervane"
    discovery_prefix: str = "homeassistant"
    topic_prefix: str = "weathervane"


@dataclass(frozen=True)
class Entity:
    key: str
    name: str
    component: str = "sensor"
    device_class: Optional[str] = None
    unit: Optional[str] = None
    state_class: Optional[str] = None
    icon: Optional[str] = None
    diagnostic: bool = False


ENTITIES = (
    Entity("temperature", "Temperature", device_class="temperature", unit="°C", state_class="measurement"),
    Entity("feeltemperature", "Feels like temperature", device_class="temperature", unit="°C",
           state_class="measurement"),
    Entity("groundtemperature", "Ground temperature", device_class="temperature", unit="°C",
           state_class="measurement"),
    Entity("humidity", "Humidity", device_class="humidity", unit="%", state_class="measurement"),
    Entity("airpressure", "Air pressure", device_class="atmospheric_pressure", unit="hPa",
           state_class="measurement"),
    Entity("windspeed", "Wind speed", device_class="wind_speed", unit="m/s", state_class="measurement"),
    Entity("windgusts", "Wind gusts", device_class="wind_speed", unit="m/s", state_class="measurement"),
    Entity("windspeedBft", "Wind force", unit="Bft", state_class="measurement", icon="mdi:weather-windy"),
    Entity("winddirection", "Wind direction", icon="mdi:compass-outline"),
    Entity("winddirectiondegrees", "Wind bearing", unit="°", icon="mdi:compass"),
    Entity("precipitation", "Precipitation", device_class="precipitation_intensity", unit="mm/h",
           state_class="measurement"),
    Entity("rainFallLastHour", "Rain last hour", device_class="precipitation", unit="mm",
           state_class="measurement"),
    Entity("rainFallLast24Hour", "Rain last 24 hours", device_class="precipitation", unit="mm",
           state_class="measurement"),
    Entity("sunpower", "Solar irradiance", device_class="irradiance", unit="W/m²", state_class="measurement"),
    Entity("visibility", "Visibility", device_class="distance", unit="m", state_class="measurement"),
    Entity("weatherdescription", "Weather description", icon="mdi:weather-partly-cloudy"),
    Entity("stationname", "Weather station", icon="mdi:map-marker", diagnostic=True),
    Entity("timestamp", "Measured at", device_class="timestamp", diagnostic=True),
    Entity("data_from_fallback", "Using fallback station", component="binary_sensor", diagnostic=True),
)
ERROR_ENTITY = Entity("error", "Weather data error", component="binary_sensor", device_class="problem",
                      diagnostic=True)


def load_config(path: str) -> Optional[HomeAssistantConfig]:
    """Read the Home Assistant configuration file.

    @return: the configuration, or None when the file does not exist
    @raise InvalidConfigException: when the file exists but cannot be used
    """
    config_path = Path(path)
    if not config_path.exists():
        return None

    # Interpolation is disabled, because '%' is a legitimate character in a password.
    parser = ConfigParser(interpolation=None)
    with config_path.open(encoding="utf-8") as config_file:
        parser.read_file(config_file)

    host = parser.get("MQTT", "host", fallback="").strip()
    if not host:
        raise InvalidConfigException(f"{path}: option 'host' in section [MQTT] is required")

    port = parser.getint("MQTT", "port", fallback=1883)
    if not 0 < port < 65536:
        raise InvalidConfigException(f"{path}: port {port} is out of range")

    device_id = parser.get("Home Assistant", "device_id", fallback="weathervane").strip()
    if not DEVICE_ID_PATTERN.fullmatch(device_id):
        raise InvalidConfigException(f"{path}: device_id may only contain letters, digits, '_' and '-'")

    discovery_prefix = parser.get("Home Assistant", "discovery_prefix", fallback="homeassistant").strip().strip("/")
    topic_prefix = parser.get("Home Assistant", "topic_prefix", fallback="weathervane").strip().strip("/")
    for prefix in (discovery_prefix, topic_prefix):
        if not prefix or any(wildcard in prefix for wildcard in TOPIC_WILDCARDS):
            raise InvalidConfigException(f"{path}: '{prefix}' is not a valid MQTT topic prefix")

    return HomeAssistantConfig(
        host=host,
        port=port,
        username=parser.get("MQTT", "username", fallback="").strip() or None,
        password=parser.get("MQTT", "password", fallback="") or None,
        tls=parser.getboolean("MQTT", "tls", fallback=False),
        device_id=device_id,
        device_name=parser.get("Home Assistant", "device_name", fallback="Weathervane").strip(),
        discovery_prefix=discovery_prefix,
        topic_prefix=topic_prefix,
    )


def _create_mqtt_client(config: HomeAssistantConfig) -> Any:
    # Imported here so that a missing package only disables this component.
    import paho.mqtt.client as mqtt

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=config.device_id)
    if config.username:
        client.username_pw_set(config.username, config.password)
    if config.tls:
        client.tls_set()
    return client


class HomeAssistantPublisher:
    def __init__(self, config: HomeAssistantConfig, client: Any):
        self.config = config
        self.client = client
        base_topic = f"{config.topic_prefix}/{config.device_id}"
        self.status_topic = f"{base_topic}/status"
        self.state_topic = f"{base_topic}/state"
        self.error_topic = f"{base_topic}/error"

        self._pending: Deque[dict] = deque(maxlen=1)
        self._latest: Optional[dict] = None
        self._connected = False
        self._retry_seconds = INITIAL_RETRY_SECONDS
        self._outage_reported = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="homeassistant-mqtt", daemon=True)

        client.will_set(self.status_topic, PAYLOAD_OFFLINE, qos=1, retain=True)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=LOOP_TIMEOUT_SECONDS * 5)

    def publish(self, weather_data: dict) -> None:
        """Hand over new weather data. Never blocks and never raises."""
        try:
            self._pending.append(dict(weather_data))
        except Exception:
            logger.exception("Could not queue weather data for Home Assistant")

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._run_session()
            except Exception as e:
                # Any failure in this thread only delays publishing; it must stay alive to reconnect.
                self._report_failure(f"{type(e).__name__}: {e}")
            self._connected = False
            self._stop.wait(self._retry_seconds)
            self._retry_seconds = min(self._retry_seconds * 2, MAX_RETRY_SECONDS)

    def _run_session(self) -> None:
        self.client.connect(self.config.host, self.config.port, KEEPALIVE_SECONDS)
        while not self._stop.is_set():
            result = self.client.loop(timeout=LOOP_TIMEOUT_SECONDS)
            if result != 0:
                raise ConnectionError(f"MQTT connection lost (code {result})")
            if self._connected and self._pending:
                self._latest = self._pending.pop()
                self._send_weather_data(self._latest)

    def _on_connect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        if reason_code.is_failure:
            self._report_failure(f"broker refused the connection: {reason_code}")
            return

        logger.info(f"Connected to MQTT broker {self.config.host}:{self.config.port}")
        self._connected = True
        self._retry_seconds = INITIAL_RETRY_SECONDS
        self._outage_reported = False
        self._send_discovery()
        self.client.publish(self.status_topic, PAYLOAD_ONLINE, retain=True)
        if self._latest is not None:
            self._send_weather_data(self._latest)

    def _on_disconnect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        self._connected = False

    def _report_failure(self, failure: str) -> None:
        # Log an ongoing outage once, because the broker may stay away for days.
        if not self._outage_reported:
            logger.warning(f"Home Assistant unavailable, weather data is not being published: {failure}")
            self._outage_reported = True

    def _send_discovery(self) -> None:
        for entity in (*ENTITIES, ERROR_ENTITY):
            topic = (f"{self.config.discovery_prefix}/{entity.component}/"
                     f"{self.config.device_id}/{entity.key}/config")
            self.client.publish(topic, json.dumps(self._discovery_payload(entity)), retain=True)

    def _discovery_payload(self, entity: Entity) -> dict:
        payload: dict = {
            "name": entity.name,
            "unique_id": f"{self.config.device_id}_{entity.key}",
            "device": {
                "identifiers": [self.config.device_id],
                "name": self.config.device_name,
                "model": "Weathervane",
            },
        }
        if entity is ERROR_ENTITY:
            # The error state has to stay visible while the measurements are unavailable.
            payload["state_topic"] = self.error_topic
            payload["availability_topic"] = self.status_topic
        else:
            payload["state_topic"] = self.state_topic
            payload["value_template"] = f"{{{{ value_json.{entity.key} }}}}"
            payload["availability_mode"] = "all"
            payload["availability"] = [
                {"topic": self.status_topic},
                {"topic": self.error_topic, "payload_available": PAYLOAD_OFF, "payload_not_available": PAYLOAD_ON},
            ]

        optional_fields = {
            "device_class": entity.device_class,
            "unit_of_measurement": entity.unit,
            "state_class": entity.state_class,
            "icon": entity.icon,
            "entity_category": "diagnostic" if entity.diagnostic else None,
        }
        payload.update({field: value for field, value in optional_fields.items() if value is not None})
        return payload

    def _send_weather_data(self, weather_data: dict) -> None:
        # With the error flag set the values can be placeholders (such as -39.9 degrees) or hours
        # old. They are withheld, and the error topic makes the sensors unavailable instead.
        if weather_data.get("error"):
            self.client.publish(self.error_topic, PAYLOAD_ON, retain=True)
            return
        self.client.publish(self.state_topic, json.dumps(self._state_payload(weather_data)), retain=True)
        self.client.publish(self.error_topic, PAYLOAD_OFF, retain=True)

    @staticmethod
    def _state_payload(weather_data: dict) -> dict:
        state = {entity.key: weather_data.get(entity.key) for entity in ENTITIES}
        state["data_from_fallback"] = PAYLOAD_ON if weather_data.get("data_from_fallback") else PAYLOAD_OFF
        state["timestamp"] = _to_aware_timestamp(weather_data.get("timestamp"))
        return state


def _to_aware_timestamp(timestamp: Optional[str]) -> Optional[str]:
    """Buienradar reports local time without an offset; Home Assistant requires one."""
    try:
        return datetime.fromisoformat(timestamp).astimezone().isoformat()
    except (TypeError, ValueError):
        return None


def start_home_assistant(config_path: str) -> Optional[HomeAssistantPublisher]:
    """Start publishing to Home Assistant, if it is configured.

    @return: the running publisher, or None when the integration is not configured or cannot start
    """
    try:
        config = load_config(config_path)
        if config is None:
            logger.info(f"{config_path} not found; Home Assistant integration is disabled")
            return None
        publisher = HomeAssistantPublisher(config, _create_mqtt_client(config))
        publisher.start()
        return publisher
    except Exception:
        # Whatever is wrong with this optional component, the display has to keep working.
        logger.exception("Home Assistant integration is disabled because it could not be started")
        return None
