import unittest
from unittest.mock import patch, AsyncMock, MagicMock, Mock

import pytest

from weathervane.datasources import (
    BuienRadarDataSource,
    FALLBACK_FEED_URL,
    HTTP_OK,
    PRIMARY_FEED_URL,
    convert_1_1_feed,
    feed_is_valid,
)

V1_STATION = {
    "@id": "6391",
    "stationcode": "6391",
    "stationnaam": {"@regio": "Venlo", "#text": "Meetstation Arcen"},
    "lat": "51.50",
    "lon": "6.20",
    "datum": "06/19/2021 13:40:00",
    "luchtvochtigheid": "57",
    "temperatuurGC": "25.2",
    "windsnelheidMS": "0.6",
    "windsnelheidBF": "1",
    "windrichtingGR": "258",
    "windrichting": "WZW",
    "luchtdruk": "1014.8",
    "zichtmeters": "12100",
    "windstotenMS": "3.4",
    "regenMMPU": "-",
    "zonintensiteitWM2": "355",
    "icoonactueel": {"@zin": "Zwaar bewolkt"},
    "temperatuur10cm": "26.6",
}


def v1_feed(stations):
    return {
        "buienradarnl": {
            "weergegevens": {
                "actueel_weer": {
                    "weerstations": {
                        "weerstation": stations,
                    }
                }
            }
        }
    }


class TestFeedIsValid(unittest.TestCase):
    def test_valid_feed(self):
        self.assertTrue(feed_is_valid({"actual": {"stationmeasurements": [{"stationid": 6260}]}}))

    def test_empty_measurements(self):
        self.assertFalse(feed_is_valid({"actual": {"stationmeasurements": []}}))

    def test_missing_measurements(self):
        self.assertFalse(feed_is_valid({"actual": {}}))

    def test_almost_empty_response(self):
        self.assertFalse(feed_is_valid({"$id": "1", "buienradar": {}}))

    def test_not_a_dict(self):
        self.assertFalse(feed_is_valid(None))
        self.assertFalse(feed_is_valid([]))
        self.assertFalse(feed_is_valid({"actual": None}))


class TestConvert11Feed(unittest.TestCase):
    def test_converts_station_to_2_0_shape(self):
        converted = convert_1_1_feed(v1_feed([V1_STATION]))

        measurements = converted["actual"]["stationmeasurements"]
        self.assertEqual(len(measurements), 1)
        station = measurements[0]
        self.assertEqual(station["stationid"], 6391)
        self.assertEqual(station["stationname"], "Meetstation Arcen")
        self.assertEqual(station["regio"], "Venlo")
        self.assertEqual(station["timestamp"], "2021-06-19T13:40:00")
        self.assertEqual(station["winddirection"], "WZW")
        self.assertEqual(station["weatherdescription"], "Zwaar bewolkt")
        self.assertEqual(station["lat"], 51.5)
        self.assertEqual(station["lon"], 6.2)
        self.assertEqual(station["humidity"], 57.0)
        self.assertEqual(station["temperature"], 25.2)
        self.assertEqual(station["groundtemperature"], 26.6)
        self.assertEqual(station["windspeed"], 0.6)
        self.assertEqual(station["windspeedBft"], 1)
        self.assertEqual(station["winddirectiondegrees"], 258)
        self.assertEqual(station["airpressure"], 1014.8)
        self.assertEqual(station["visibility"], 12100)
        self.assertEqual(station["windgusts"], 3.4)
        self.assertEqual(station["sunpower"], 355.0)

    def test_unavailable_values_are_omitted(self):
        converted = convert_1_1_feed(v1_feed([V1_STATION]))
        station = converted["actual"]["stationmeasurements"][0]
        # regenMMPU is "-" (not available), so rainFallLastHour must be absent
        # and the parser will fall back to a secondary station for it
        self.assertNotIn("rainFallLastHour", station)

    def test_single_station_dict_is_wrapped(self):
        converted = convert_1_1_feed(v1_feed(V1_STATION))
        self.assertEqual(len(converted["actual"]["stationmeasurements"]), 1)

    def test_converted_feed_is_valid(self):
        self.assertTrue(feed_is_valid(convert_1_1_feed(v1_feed([V1_STATION]))))


def make_response(json_data):
    response = Mock()
    response.status_code = HTTP_OK
    response.elapsed = MagicMock()
    response.elapsed.total_seconds.return_value = 0.1
    response.json.return_value = json_data
    return response


@patch('weathervane.datasources.logger', new_callable=MagicMock)
class TestFallbackTo11Feed(unittest.IsolatedAsyncioTestCase):

    def make_client(self, mock_async_client_class):
        mock_client_instance = AsyncMock()
        mock_async_client_class.return_value.__aenter__ = AsyncMock(return_value=mock_client_instance)
        mock_async_client_class.return_value.__aexit__ = AsyncMock(return_value=None)
        return mock_client_instance

    @patch('asyncio.sleep', new_callable=AsyncMock)
    @patch('httpx.AsyncClient')
    async def test_garbage_2_0_falls_back_to_1_1(self, mock_async_client_class, mock_sleep, mock_logger):
        mock_client_instance = self.make_client(mock_async_client_class)
        mock_client_instance.get.side_effect = [
            make_response({"$id": "1"}),  # 2.0 feed died: 200 OK but almost empty
            make_response(v1_feed([V1_STATION])),
        ]

        data_source = BuienRadarDataSource(queue=None, stations=[], bits=[])
        result = await data_source._BuienRadarDataSource__get_weather()

        self.assertEqual(result["actual"]["stationmeasurements"][0]["stationid"], 6391)
        urls = [call.args[0] for call in mock_client_instance.get.call_args_list]
        self.assertEqual(urls, [PRIMARY_FEED_URL, FALLBACK_FEED_URL])
        mock_sleep.assert_not_called()

    @patch('asyncio.sleep', new_callable=AsyncMock)
    @patch('httpx.AsyncClient')
    async def test_valid_2_0_does_not_hit_fallback(self, mock_async_client_class, mock_sleep, mock_logger):
        mock_client_instance = self.make_client(mock_async_client_class)
        expected = {"actual": {"stationmeasurements": [{"stationid": 6260}]}}
        mock_client_instance.get.return_value = make_response(expected)

        data_source = BuienRadarDataSource(queue=None, stations=[], bits=[])
        result = await data_source._BuienRadarDataSource__get_weather()

        self.assertEqual(result, expected)
        mock_client_instance.get.assert_called_once_with(PRIMARY_FEED_URL, timeout=5)

    @patch('asyncio.sleep', new_callable=AsyncMock)
    @patch('httpx.AsyncClient')
    async def test_both_feeds_garbage_raises_after_retries(self, mock_async_client_class, mock_sleep, mock_logger):
        mock_client_instance = self.make_client(mock_async_client_class)
        mock_client_instance.get.return_value = make_response({"$id": "1"})

        data_source = BuienRadarDataSource(queue=None, stations=[], bits=[])

        with pytest.raises(ConnectionError) as cm:
            await data_source._BuienRadarDataSource__get_weather()

        self.assertEqual(str(cm.value), "Buienradar: 2.0 and 1.1 feeds both returned invalid data")
        # 4 attempts, each fetching 2.0 and then 1.1
        self.assertEqual(mock_client_instance.get.call_count, 8)
        self.assertEqual(mock_sleep.call_count, 3)

    @patch('asyncio.sleep', new_callable=AsyncMock)
    @patch('httpx.AsyncClient')
    async def test_garbage_2_0_then_unparsable_1_1_retries(self, mock_async_client_class, mock_sleep, mock_logger):
        mock_client_instance = self.make_client(mock_async_client_class)
        mock_client_instance.get.side_effect = [
            make_response({"$id": "1"}),
            make_response({"buienradarnl": "gone"}),  # 1.1 feed unparsable
            make_response({"$id": "1"}),
            make_response(v1_feed([V1_STATION])),  # 1.1 recovers on second attempt
        ]

        data_source = BuienRadarDataSource(queue=None, stations=[], bits=[])
        result = await data_source._BuienRadarDataSource__get_weather()

        self.assertEqual(result["actual"]["stationmeasurements"][0]["stationid"], 6391)
        self.assertEqual(mock_client_instance.get.call_count, 4)
        self.assertEqual(mock_sleep.call_count, 1)


class TestConvertedFeedParses(unittest.TestCase):
    def test_parser_accepts_converted_feed(self):
        from datetime import datetime
        from weathervane.parser import BuienradarParser

        bits = [
            {"key": "winddirection"},
            {"key": "windspeed"},
            {"key": "windgusts"},
            {"key": "windspeedBft"},
            {"key": "airpressure"},
            {"key": "temperature"},
        ]
        station = dict(V1_STATION)
        station["datum"] = datetime.now().strftime("%m/%d/%Y %H:%M:%S")
        converted = convert_1_1_feed(v1_feed([station]))

        parser = BuienradarParser(stations=[6391], bits=bits)
        weather_data = parser.parse(converted)

        self.assertEqual(weather_data["winddirection"], "WZW")
        self.assertEqual(weather_data["windspeed"], 0.6)
        self.assertEqual(weather_data["airpressure"], 1014.8)
        self.assertFalse(weather_data["error"])
