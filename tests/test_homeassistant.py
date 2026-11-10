import asyncio
import json
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

import main
from weathervane.homeassistant import (
    ENTITIES,
    HomeAssistantConfig,
    HomeAssistantPublisher,
    load_config,
    start_home_assistant,
)
from weathervane.parser import InvalidConfigException, WeathervaneConfigParser

ACCEPTED = SimpleNamespace(is_failure=False)
REFUSED = SimpleNamespace(is_failure=True)
WEATHER_DATA = {
    "error": False,
    "temperature": 19.0,
    "humidity": 78.0,
    "winddirection": "WZW",
    "stationname": "Meetstation Gilze Rijen",
    "timestamp": "2021-06-19T13:40:00",
    "data_from_fallback": True,
}


class FakeClient:
    """Records what would be sent to the broker."""

    def __init__(self):
        self.published = []
        self.will = None

    def will_set(self, topic, payload, qos, retain):
        self.will = (topic, payload, qos, retain)

    def publish(self, topic, payload, retain=False):
        self.published.append((topic, payload, retain))

    def payloads(self, topic):
        return [payload for published_topic, payload, _ in self.published if published_topic == topic]


@pytest.fixture
def client():
    return FakeClient()


@pytest.fixture
def publisher(client):
    return HomeAssistantPublisher(HomeAssistantConfig(host="broker"), client)


def wait_until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def write_config(tmp_path, text):
    path = tmp_path / "homeassistant.ini"
    path.write_text(text, encoding="utf-8")
    return str(path)


class TestLoadConfig:
    def test_missing_file_means_disabled(self, tmp_path):
        assert load_config(str(tmp_path / "absent.ini")) is None

    def test_only_host_is_required(self, tmp_path):
        config = load_config(write_config(tmp_path, "[MQTT]\nhost=broker\n"))
        assert config == HomeAssistantConfig(host="broker")

    def test_reads_all_options(self, tmp_path):
        config = load_config(write_config(tmp_path, (
            "[MQTT]\nhost=broker\nport=8883\nusername=user\npassword=p%ss\ntls=true\n"
            "[Home Assistant]\ndevice_id=vane_1\ndevice_name=Roof\ndiscovery_prefix=ha/\ntopic_prefix=home/vane\n"
        )))
        assert config == HomeAssistantConfig("broker", 8883, "user", "p%ss", True, "vane_1", "Roof", "ha", "home/vane")

    def test_the_example_file_is_valid(self):
        assert load_config("homeassistant.ini.example").host == "homeassistant.local"

    @pytest.mark.parametrize("text", [
        "[MQTT]\nport=1883\n",
        "[MQTT]\nhost=broker\nport=70000\n",
        "[MQTT]\nhost=broker\n[Home Assistant]\ndevice_id=has space\n",
        "[MQTT]\nhost=broker\n[Home Assistant]\ntopic_prefix=a/#\n",
    ])
    def test_rejects_invalid_settings(self, tmp_path, text):
        with pytest.raises(InvalidConfigException):
            load_config(write_config(tmp_path, text))


class TestDiscovery:
    def test_every_entity_is_registered_as_retained_on_one_device(self, publisher, client):
        publisher._on_connect(client, None, None, ACCEPTED)

        discovery = [message for message in client.published if message[0].endswith("/config")]
        assert len(discovery) == len(ENTITIES) + 1
        assert all(retain for _, _, retain in discovery)
        payloads = [json.loads(payload) for _, payload, _ in discovery]
        assert len({payload["unique_id"] for payload in payloads}) == len(payloads)
        assert all(payload["device"]["identifiers"] == ["weathervane"] for payload in payloads)

    def test_sensor_payload_matches_home_assistant_schema(self, publisher, client):
        publisher._on_connect(client, None, None, ACCEPTED)

        payload = json.loads(client.payloads("homeassistant/sensor/weathervane/temperature/config")[0])
        assert payload["state_topic"] == "weathervane/weathervane/state"
        assert payload["value_template"] == "{{ value_json.temperature }}"
        assert payload["device_class"] == "temperature"
        assert payload["unit_of_measurement"] == "°C"
        assert payload["state_class"] == "measurement"
        assert payload["availability_mode"] == "all"

    def test_error_sensor_stays_available_when_measurements_are_not(self, publisher, client):
        publisher._on_connect(client, None, None, ACCEPTED)

        payload = json.loads(client.payloads("homeassistant/binary_sensor/weathervane/error/config")[0])
        assert payload["state_topic"] == "weathervane/weathervane/error"
        assert payload["availability_topic"] == "weathervane/weathervane/status"
        assert "availability" not in payload

    def test_last_will_marks_device_offline(self, publisher, client):
        assert client.will == ("weathervane/weathervane/status", "offline", 1, True)

    def test_connecting_announces_device_online(self, publisher, client):
        publisher._on_connect(client, None, None, ACCEPTED)
        assert client.payloads("weathervane/weathervane/status") == ["online"]

    def test_refused_connection_sends_nothing(self, publisher, client):
        publisher._on_connect(client, None, None, REFUSED)
        assert client.published == []


class TestWeatherData:
    def test_publishes_state_and_clears_error(self, publisher, client):
        publisher._send_weather_data(WEATHER_DATA)

        state = json.loads(client.payloads("weathervane/weathervane/state")[0])
        assert state["temperature"] == 19.0
        assert state["winddirection"] == "WZW"
        assert state["data_from_fallback"] == "ON"
        assert client.payloads("weathervane/weathervane/error") == ["OFF"]

    def test_timestamp_gets_a_utc_offset(self, publisher, client):
        publisher._send_weather_data(WEATHER_DATA)

        state = json.loads(client.payloads("weathervane/weathervane/state")[0])
        assert state["timestamp"].startswith("2021-06-19T") and len(state["timestamp"]) > 19
        assert state["timestamp"][19] in "+-"

    def test_field_missing_from_station_is_null(self, publisher, client):
        publisher._send_weather_data(WEATHER_DATA)
        assert json.loads(client.payloads("weathervane/weathervane/state")[0])["visibility"] is None

    def test_placeholder_values_never_reach_home_assistant(self, publisher, client):
        publisher._send_weather_data({"error": True, "temperature": -39.9})

        assert client.payloads("weathervane/weathervane/state") == []
        assert client.payloads("weathervane/weathervane/error") == ["ON"]

    def test_publish_does_not_keep_a_reference_to_the_callers_data(self, publisher):
        data = {"temperature": 1.0}
        publisher.publish(data)
        data["temperature"] = 2.0
        assert publisher._pending[0]["temperature"] == 1.0

    def test_only_the_newest_data_is_kept(self, publisher):
        for temperature in range(1000):
            publisher.publish({"temperature": temperature})
        assert list(publisher._pending) == [{"temperature": 999}]

    def test_publish_swallows_bad_input(self, publisher):
        publisher.publish(None)
        assert not publisher._pending

    def test_reconnect_republishes_latest_data(self, publisher, client):
        publisher._latest = dict(WEATHER_DATA)
        publisher._on_connect(client, None, None, ACCEPTED)
        assert len(client.payloads("weathervane/weathervane/state")) == 1


class ScriptedClient(FakeClient):
    """Fails the first connections, then behaves like a connected broker."""

    def __init__(self, failures):
        super().__init__()
        self.failures = failures
        self.connect_attempts = 0
        self.on_connect = None
        self.on_disconnect = None
        self.pending_connack = False

    def connect(self, host, port, keepalive):
        self.connect_attempts += 1
        if self.connect_attempts <= self.failures:
            raise ConnectionRefusedError("broker is down")
        self.pending_connack = True

    def loop(self, timeout):
        if self.pending_connack:
            self.pending_connack = False
            self.on_connect(self, None, None, ACCEPTED)
        time.sleep(0.01)
        return 0


class TestWorkerThread:
    @pytest.fixture(autouse=True)
    def fast_retries(self):
        with mock.patch("weathervane.homeassistant.INITIAL_RETRY_SECONDS", 0.01):
            yield

    def test_retries_and_delivers_data_from_during_the_outage(self):
        client = ScriptedClient(failures=2)
        publisher = HomeAssistantPublisher(HomeAssistantConfig(host="broker"), client)
        publisher.publish(WEATHER_DATA)
        publisher.start()
        try:
            assert wait_until(lambda: client.payloads("weathervane/weathervane/state"))
            assert client.connect_attempts == 3
        finally:
            publisher.stop()

    def test_outage_is_logged_only_once(self, caplog):
        client = ScriptedClient(failures=5)
        publisher = HomeAssistantPublisher(HomeAssistantConfig(host="broker"), client)
        publisher._retry_seconds = 0.001
        publisher.start()
        try:
            assert wait_until(lambda: client.connect_attempts > 5)
        finally:
            publisher.stop()
        assert len([r for r in caplog.records if "Home Assistant unavailable" in r.message]) == 1


class TestRetryDelay:
    def test_retry_delay_grows_and_is_capped(self):
        client = mock.MagicMock()
        client.connect.side_effect = OSError("no route to host")
        publisher = HomeAssistantPublisher(HomeAssistantConfig(host="broker"), client)
        delays = []

        def record_delay(seconds):
            delays.append(seconds)
            if len(delays) == 10:
                publisher._stop.set()

        with mock.patch.object(publisher._stop, "wait", record_delay):
            publisher._run()
        assert delays[:3] == [1.0, 2.0, 4.0]
        assert delays[-1] == 60.0


class TestStartHomeAssistant:
    def test_without_config_file_it_is_disabled(self, tmp_path):
        assert start_home_assistant(str(tmp_path / "absent.ini")) is None

    @pytest.mark.parametrize("text", ["not an ini file", "[MQTT]\nport=abc\nhost=b\n", "[MQTT]\n"])
    def test_broken_config_disables_it_without_raising(self, tmp_path, text):
        assert start_home_assistant(write_config(tmp_path, text)) is None

    def test_missing_mqtt_library_disables_it_without_raising(self, tmp_path):
        with mock.patch.dict("sys.modules", {"paho": None, "paho.mqtt": None, "paho.mqtt.client": None}):
            assert start_home_assistant(write_config(tmp_path, "[MQTT]\nhost=broker\n")) is None


class TestDisplayIsIsolated:
    """The requirement that matters most: Home Assistant can never affect the display."""

    @staticmethod
    def run_weathervane(home_assistant):
        parser = WeathervaneConfigParser()
        parser.read("tests/config-test1.ini")
        configuration = parser.parse_config()
        configuration.update(test=True, data_collection_interval=3600, data_display_interval=0)

        with mock.patch("main.WeatherVaneInterface") as interface, mock.patch("main.SLEEP_INTERVAL", 0.001):
            async def run_until_displayed():
                weathervane = main.WeatherVane(**configuration)
                weathervane.home_assistant = home_assistant

                async def fake_fetch():
                    await weathervane.queue.put({"error": False, "temperature": 19.0})

                weathervane.data_source.fetch_weather_data = fake_fetch
                task = asyncio.create_task(weathervane.loop())
                while interface.return_value.send.call_count < 3:
                    await asyncio.sleep(0.001)
                task.cancel()

            asyncio.run(asyncio.wait_for(run_until_displayed(), timeout=5))
        return interface.return_value.send

    def test_display_updates_without_home_assistant(self):
        assert self.run_weathervane(None).call_count >= 3

    def test_display_updates_while_broker_is_unreachable(self):
        client = mock.MagicMock()
        client.connect.side_effect = OSError("no route to host")
        publisher = HomeAssistantPublisher(HomeAssistantConfig(host="broker"), client)
        publisher.start()
        try:
            assert self.run_weathervane(publisher).call_count >= 3
        finally:
            publisher.stop()

    def test_display_is_not_delayed_by_a_hanging_broker(self):
        client = mock.MagicMock()
        release = threading.Event()
        client.connect.side_effect = lambda *args: release.wait(30)
        publisher = HomeAssistantPublisher(HomeAssistantConfig(host="broker"), client)
        publisher.start()
        try:
            started = time.monotonic()
            self.run_weathervane(publisher)
            assert time.monotonic() - started < 2
        finally:
            release.set()
            publisher.stop()

    def test_display_updates_when_publishing_raises_in_the_worker(self):
        client = mock.MagicMock()
        client.loop.return_value = 0
        client.publish.side_effect = RuntimeError("bug in the MQTT layer")
        publisher = HomeAssistantPublisher(HomeAssistantConfig(host="broker"), client)
        publisher._connected = True
        publisher.start()
        try:
            assert self.run_weathervane(publisher).call_count >= 3
        finally:
            publisher.stop()
