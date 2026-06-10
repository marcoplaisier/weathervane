import asyncio
import logging
import subprocess
import sys
import time
from datetime import datetime

import httpx  # Ensure this is imported for RequestError

from weathervane.parser import BuienradarParser

HTTP_OK = 200

PRIMARY_FEED_URL = "https://data.buienradar.nl/2.0/feed/json"
FALLBACK_FEED_URL = "https://data.buienradar.nl/1.1/feed/json"

# Maps station measurement fields from the 1.1 feed to their 2.0 equivalents.
# All numeric values in the 1.1 feed are strings; "-" means not available.
V1_NUMERIC_FIELDS = {
    "lat": "lat",
    "lon": "lon",
    "luchtvochtigheid": "humidity",
    "temperatuurGC": "temperature",
    "temperatuur10cm": "groundtemperature",
    "windsnelheidMS": "windspeed",
    "windsnelheidBF": "windspeedBft",
    "windrichtingGR": "winddirectiondegrees",
    "luchtdruk": "airpressure",
    "zichtmeters": "visibility",
    "windstotenMS": "windgusts",
    "regenMMPU": "rainFallLastHour",
    "zonintensiteitWM2": "sunpower",
}


def feed_is_valid(data) -> bool:
    """Check that a 2.0-shaped feed contains at least one station measurement."""
    try:
        measurements = data["actual"]["stationmeasurements"]
    except (KeyError, TypeError):
        return False
    return isinstance(measurements, list) and len(measurements) > 0


def _v1_to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _convert_1_1_station(station: dict) -> dict:
    measurement = {"stationid": int(station["stationcode"])}

    station_name = station.get("stationnaam")
    if isinstance(station_name, dict):
        measurement["stationname"] = station_name.get("#text")
        measurement["regio"] = station_name.get("@regio")
    elif station_name is not None:
        measurement["stationname"] = station_name

    timestamp = station.get("datum")
    if timestamp:
        measurement["timestamp"] = datetime.strptime(timestamp, "%m/%d/%Y %H:%M:%S").isoformat()

    winddirection = station.get("windrichting")
    if winddirection:
        measurement["winddirection"] = winddirection

    icon = station.get("icoonactueel")
    if isinstance(icon, dict) and icon.get("@zin"):
        measurement["weatherdescription"] = icon["@zin"]

    for v1_field, v2_field in V1_NUMERIC_FIELDS.items():
        value = _v1_to_float(station.get(v1_field))
        if value is not None:
            measurement[v2_field] = value

    return measurement


def convert_1_1_feed(data: dict) -> dict:
    """Convert a 1.1 feed response into the 2.0 structure that BuienradarParser expects."""
    stations = data["buienradarnl"]["weergegevens"]["actueel_weer"]["weerstations"]["weerstation"]
    if isinstance(stations, dict):  # a single station is not wrapped in a list
        stations = [stations]
    return {"actual": {"stationmeasurements": [_convert_1_1_station(station) for station in stations]}}

DEFAULT_WEATHER_DATA = {
    "error": True,
    "airpressure": 900,
    "humidity": 0,
    "rain": True,
    "random": 0,
    "temperature": -39.9,
    "groundtemperature": -39.9,
    "feeltemperature": 0,
    "winddirection": "N",
    "winddirectiondegrees": 0,
    "windspeed": 0,
    "windgusts": 0,
    "windspeedBft": 0,
}

logger = logging.getLogger(__name__)


class BuienRadarDataSource:

    def __init__(self, queue, stations, bits):
        self.queue = queue
        self.bp = BuienradarParser(stations=stations, bits=bits)

    @staticmethod
    async def __fetch_feed(client, url, attempt, max_retries) -> dict:
        r = await client.get(url, timeout=5)

        if r.status_code == HTTP_OK:
            logger.info(
                f"Weather data retrieved in {r.elapsed.total_seconds() * 1000:.0f} ms on attempt {attempt + 1}")
            return r.json()
        else:
            logger.warning(
                f"Attempt {attempt + 1}/{max_retries + 1}: "
                f"Got response in {r.elapsed.total_seconds() * 1000:.0f} ms, "
                f"but unexpected status code {r.status_code}")
            raise ConnectionError(f"Buienradar: {r.status_code}")

    @staticmethod
    async def __get_weather() -> dict:
        max_retries = 3
        retry_delay_seconds = 10
        last_exception = None

        for attempt in range(max_retries + 1):
            try:
                async with httpx.AsyncClient() as client:
                    data = await BuienRadarDataSource.__fetch_feed(
                        client, PRIMARY_FEED_URL, attempt, max_retries)
                    if feed_is_valid(data):
                        return data

                    logger.warning(
                        f"Attempt {attempt + 1}/{max_retries + 1}: "
                        f"2.0 feed returned invalid or empty data. Falling back to the 1.1 feed.")
                    fallback_data = await BuienRadarDataSource.__fetch_feed(
                        client, FALLBACK_FEED_URL, attempt, max_retries)

                try:
                    data = convert_1_1_feed(fallback_data)
                except (KeyError, TypeError, ValueError) as e:
                    logger.error(f"Failed to convert 1.1 feed data: {e}")
                    data = {}

                if feed_is_valid(data):
                    logger.info("Using weather data converted from the 1.1 feed")
                    return data

                raise ConnectionError("Buienradar: 2.0 and 1.1 feeds both returned invalid data")

            except httpx.RequestError as e:
                logger.warning(f"Attempt {attempt + 1}/{max_retries + 1}: RequestError connecting to Buienradar: {e}")
                last_exception = e
            except ConnectionError as e:
                last_exception = e  # Ensure last_exception is updated

            if attempt < max_retries:
                logger.info(f"Waiting {retry_delay_seconds} seconds before retrying...")
                await asyncio.sleep(retry_delay_seconds)
            elif last_exception:  # If it's the last attempt and an exception occurred
                logger.error(f"All {max_retries + 1} attempts to connect to Buienradar failed.")
                raise last_exception

        logger.error("Exited retry loop for Buienradar without success or explicit error (should not happen).")
        raise ConnectionError("Failed to retrieve data from Buienradar after multiple attempts.")

    @staticmethod
    def _reboot_system():
        logger.info("Attempting system reboot using 'sudo reboot'...")
        try:
            logger.info("Reboot command issued. The system should now restart.")
            subprocess.Popen(["sudo", "reboot"])
            return True
        except FileNotFoundError:
            logger.error(
                "Reboot command failed: `sudo` or `reboot` not found. Ensure these utilities are installed and in PATH.")
            sys.exit(1)
        except Exception as e:
            logger.error(f"An unexpected error occurred while trying to issue reboot command: {e}")
            sys.exit(1)  # Exit the program with an error code

    @staticmethod
    def _reset_wifi_connection():
        logger.info("Attempting WiFi reset using 'sudo ifdown wlan0 && sudo ifup wlan0'...")
        try:
            cmd_string = "sudo ifdown wlan0 && sudo ifup wlan0"
            result = subprocess.run(cmd_string, shell=True, capture_output=True, text=True, check=False, timeout=60)
            if result.returncode == 0:
                logger.info("WiFi reset command executed successfully.")
                logger.info("Waiting 10 seconds for network to re-establish...")
                time.sleep(10)
                return True
            else:
                logger.error(f"WiFi reset command failed with return code {result.returncode}.")
                if result.stdout:
                    logger.error(f"STDOUT: {result.stdout.strip()}")
                if result.stderr:
                    logger.error(f"STDERR: {result.stderr.strip()}")
                return False
        except FileNotFoundError:
            logger.error(
                "WiFi reset command failed: `sudo`, `ifdown`, or `ifup` not found. Ensure these utilities are installed and in PATH.")
            return False
        except subprocess.TimeoutExpired:
            logger.error("WiFi reset command timed out after 60 seconds.")
            return False
        except Exception as e:
            logger.error(f"An unexpected error occurred during WiFi reset: {e}")
            return False

    async def fetch_weather_data(self):
        data = None
        try:
            data = await self.__get_weather()
        except (httpx.RequestError, ConnectionError) as e:
            logger.warning(f"Initial attempts to fetch weather data failed: {e}. Attempting WiFi reset.")

            # Use asyncio.to_thread for the blocking subprocess call
            wifi_reset_success = await asyncio.to_thread(self._reset_wifi_connection)

            if wifi_reset_success:
                logger.info("WiFi reset seemed successful. Attempting to fetch weather data one more time.")
                try:
                    data = await self.__get_weather()  # One more try
                except (httpx.RequestError, ConnectionError) as e_after_reset:
                    logger.error(f"Fetching weather data failed even after WiFi reset: {e_after_reset}")
                    logger.info("Proceeding to system reboot due to persistent connection issues after WiFi reset.")
                    reboot_issued = await asyncio.to_thread(self._reboot_system)
                    if reboot_issued:
                        logger.info("Reboot command dispatched. No further data will be queued in this cycle.")
                        return  # Exit fetch_weather_data early
                    else:
                        logger.error("System reboot command failed to dispatch. Proceeding with default weather data.")
                        data = None  # Fallback to default data
                except Exception as e_generic_after_reset:  # Catch any other unexpected error
                    logger.error(
                        f"An unexpected error occurred fetching weather data after WiFi reset: {e_generic_after_reset}")
                    logger.info("Proceeding to system reboot due to unexpected error after WiFi reset.")
                    reboot_issued = await asyncio.to_thread(self._reboot_system)
                    if reboot_issued:
                        logger.info("Reboot command dispatched. No further data will be queued in this cycle.")
                        return  # Exit fetch_weather_data early
                    else:
                        logger.error("System reboot command failed to dispatch. Proceeding with default weather data.")
                        data = None  # Fallback to default data
            else:  # wifi_reset_success is False
                logger.error("WiFi reset failed.")
                logger.info("Proceeding to system reboot due to WiFi reset failure.")
                reboot_issued = await asyncio.to_thread(self._reboot_system)
                if reboot_issued:
                    logger.info("Reboot command dispatched. No further data will be queued in this cycle.")
                    return  # Exit fetch_weather_data early
                else:
                    logger.error("System reboot command failed to dispatch. Proceeding with default weather data.")
                    data = None  # Fallback to default data
        except Exception as e_initial_unexpected:  # Catch any other unexpected error from initial __get_weather
            logger.error(f"An unexpected error occurred during initial weather data fetch: {e_initial_unexpected}")
            data = None  # Should already be None, but ensure it

        # This part is reached if:
        # 1. Initial __get_weather() succeeded.
        # 2. Reboot command failed to dispatch, and data was set to None.
        if data:
            try:
                wd = self.bp.parse(data)
            except Exception as e_parse:  # Broader exception catch for parsing issues
                logger.error(f"Data parsing failed: {e_parse}. Setting error.")
                wd = DEFAULT_WEATHER_DATA
        else:
            # This 'else' is hit if data is None. This can happen if:
            # - Initial __get_weather() failed, and all subsequent recovery (WiFi reset, reboot dispatch) also failed.
            # - An unexpected error occurred in the initial fetch.
            logger.error(
                "Setting default weather data as a last resort after other recovery attempts (including reboot dispatch failure).")
            wd = DEFAULT_WEATHER_DATA

        await self.queue.put(wd)

