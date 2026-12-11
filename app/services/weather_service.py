import logging
import math
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.core.config import (
    HTTP_MAX_RETRIES,
    HTTP_TIMEOUT_SECONDS,
    OPEN_METEO_ARCHIVE_URL,
    OPEN_METEO_FORECAST_URL,
    OPEN_METEO_GEOCODING_URL,
    WEATHER_CACHE_TTL_SECONDS,
)
from app.schemas.irrigation import WeatherResponse

logger = logging.getLogger(__name__)


class WeatherService:
    def __init__(self):
        self._cache: Dict[Tuple[float, float, str], Tuple[float, WeatherResponse]] = {}
        self._geocode_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}

    def _get_from_cache(
        self, lat: float, lon: float, date_str: str
    ) -> Optional[WeatherResponse]:
        key = (round(lat, 3), round(lon, 3), date_str)
        if key in self._cache:
            cached_time, result = self._cache[key]
            if time.time() - cached_time < WEATHER_CACHE_TTL_SECONDS:
                return result
            del self._cache[key]
        return None

    def _save_to_cache(
        self, lat: float, lon: float, date_str: str, data: WeatherResponse
    ) -> None:
        key = (round(lat, 3), round(lon, 3), date_str)
        self._cache[key] = (time.time(), data)

    def search_locations(self, query: str, count: int = 5) -> List[Dict[str, Any]]:
        """Search Indian and global locations using Open-Meteo Geocoding API."""
        query_key = query.strip().lower()
        if not query_key:
            return []

        if query_key in self._geocode_cache:
            cached_time, results = self._geocode_cache[query_key]
            if time.time() - cached_time < 86400:
                return results

        params = {
            "name": query,
            "count": count,
            "language": "en",
            "format": "json",
        }

        try:
            with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
                response = client.get(OPEN_METEO_GEOCODING_URL, params=params)
                if response.status_code == 200:
                    data = response.json()
                    results = data.get("results", [])
                    self._geocode_cache[query_key] = (time.time(), results)
                    return results
                logger.warning(
                    "Open-Meteo Geocoding API returned status %d for query %s",
                    response.status_code,
                    query,
                )
        except Exception as exc:
            logger.error("Failed to query Open-Meteo Geocoding: %s", exc)

        # Fallback to Nominatim if Open-Meteo Geocoding is rate-limited (429) or unavailable
        nominatim_results = self._search_nominatim(query, count=count)
        if nominatim_results:
            self._geocode_cache[query_key] = (time.time(), nominatim_results)
        return nominatim_results

    def _search_nominatim(self, query: str, count: int = 5) -> List[Dict[str, Any]]:
        """Fallback geocoding via OpenStreetMap Nominatim."""
        url = "https://nominatim.openstreetmap.org/search"
        params = {
            "q": query,
            "format": "json",
            "addressdetails": 1,
            "limit": count,
        }
        headers = {"User-Agent": "SugarcaneIrrigationML/2.0 (weather-fallback)"}
        try:
            with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
                response = client.get(url, params=params, headers=headers)
                if response.status_code != 200:
                    logger.warning("Nominatim returned status %d for query %s", response.status_code, query)
                    return []
                raw = response.json()
                results: List[Dict[str, Any]] = []
                for item in raw:
                    addr = item.get("address", {})
                    name = (
                        item.get("name")
                        or addr.get("city")
                        or addr.get("town")
                        or addr.get("village")
                        or item.get("display_name", "").split(",")[0]
                    )
                    results.append(
                        {
                            "id": item.get("place_id"),
                            "name": name,
                            "latitude": float(item["lat"]),
                            "longitude": float(item["lon"]),
                            "country": addr.get("country"),
                            "admin1": addr.get("state"),
                            "admin2": addr.get("county") or addr.get("state_district"),
                        }
                    )
                return results
        except Exception as exc:
            logger.error("Nominatim geocoding fallback failed: %s", exc)
            return []

    def get_daily_weather(
        self, latitude: float, longitude: float, target_date: Optional[date] = None
    ) -> WeatherResponse:
        """Fetch daily weather data from Open-Meteo Forecast or Archive API."""
        if target_date is None:
            target_date = date.today()

        date_str = target_date.isoformat()
        cached = self._get_from_cache(latitude, longitude, date_str)
        if cached:
            return cached

        today = date.today()
        # Open-Meteo forecast provides up to 16 days forecast and past 7-14 days
        forecast_horizon = today + timedelta(days=16)

        if target_date > forecast_horizon:
            raise ValueError(
                f"Weather forecast is only available up to {forecast_horizon.isoformat()} (16 days ahead). "
                f"Requested date {date_str} is beyond the forecast horizon."
            )

        # Decide whether to use forecast or archive API
        # If target_date is more than 5 days in the past, use archive API for reliability
        is_historical = target_date < (today - timedelta(days=5))

        try:
            if is_historical:
                weather_data = self._fetch_archive_weather(latitude, longitude, target_date)
            else:
                weather_data = self._fetch_forecast_weather(latitude, longitude, target_date)
        except RuntimeError as open_meteo_err:
            logger.warning(
                "Open-Meteo unavailable (%s); trying fallback weather provider.",
                open_meteo_err,
            )
            weather_data = self._fetch_fallback_weather(
                latitude, longitude, target_date, is_historical=is_historical
            )

        self._save_to_cache(latitude, longitude, date_str, weather_data)
        return weather_data

    def _fetch_fallback_weather(
        self, latitude: float, longitude: float, target_date: date, is_historical: bool
    ) -> WeatherResponse:
        """Fallback to NASA POWER (historical) or MET Norway (current/forecast) when Open-Meteo fails/rate-limits."""
        if is_historical:
            return self._fetch_nasa_power_weather(latitude, longitude, target_date)

        # For recent/today/forecast dates, try MET Norway first; if target_date is in the past (e.g., 1-5 days ago),
        # fall back to NASA POWER if MET Norway doesn't cover that date.
        try:
            return self._fetch_met_no_weather(latitude, longitude, target_date)
        except Exception as met_err:
            logger.warning("MET Norway fallback failed (%s); trying NASA POWER.", met_err)
            if target_date <= date.today():
                return self._fetch_nasa_power_weather(latitude, longitude, target_date)
            raise RuntimeError(
                f"All weather providers failed for {target_date.isoformat()}: {met_err}"
            )

    @staticmethod
    def _estimate_solar_radiation_kwh(
        latitude: float, target_date: date, avg_cloud_fraction_pct: Optional[float] = None
    ) -> float:
        """Estimate daily shortwave solar radiation (kWh/m^2/day) via FAO-56 Angstrom-Prescott formula."""
        doy = target_date.timetuple().tm_yday
        lat_rad = math.radians(latitude)
        dr = 1.0 + 0.033 * math.cos(2.0 * math.pi * doy / 365.0)
        delta = 0.409 * math.sin(2.0 * math.pi * doy / 365.0 - 1.39)
        cos_ws = max(-1.0, min(1.0, -math.tan(lat_rad) * math.tan(delta)))
        ws = math.acos(cos_ws)
        gsc = 0.0820  # MJ m^-2 min^-1
        ra_mj = (
            (24.0 * 60.0 / math.pi)
            * gsc
            * dr
            * (
                ws * math.sin(lat_rad) * math.sin(delta)
                + math.cos(lat_rad) * math.cos(delta) * math.sin(ws)
            )
        )
        clear_sky_ratio = 1.0 - (avg_cloud_fraction_pct / 100.0 if avg_cloud_fraction_pct is not None else 0.3)
        clear_sky_ratio = max(0.0, min(1.0, clear_sky_ratio))
        rs_mj = (0.25 + 0.50 * clear_sky_ratio) * max(0.0, ra_mj)
        return round(rs_mj / 3.6, 4)

    def _fetch_met_no_weather(
        self, latitude: float, longitude: float, target_date: date
    ) -> WeatherResponse:
        """Fetch forecast/current weather from MET Norway Locationforecast 2.0 (free, no API key)."""
        url = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
        params = {"lat": round(latitude, 4), "lon": round(longitude, 4)}
        headers = {"User-Agent": "SugarcaneIrrigationML/2.0 (weather-fallback)"}

        with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
            response = client.get(url, params=params, headers=headers)
            if response.status_code != 200:
                raise RuntimeError(f"MET Norway returned HTTP {response.status_code}")
            data = response.json()

        timeseries = data.get("properties", {}).get("timeseries", [])
        target_str = target_date.isoformat()

        temps: List[float] = []
        humidities: List[float] = []
        winds: List[float] = []
        clouds: List[float] = []
        precip_total = 0.0

        for entry in timeseries:
            entry_time = entry.get("time", "")
            if not entry_time.startswith(target_str):
                continue
            instant = entry.get("data", {}).get("instant", {}).get("details", {})
            if "air_temperature" in instant:
                temps.append(float(instant["air_temperature"]))
            if "relative_humidity" in instant:
                humidities.append(float(instant["relative_humidity"]))
            if "wind_speed" in instant:
                winds.append(float(instant["wind_speed"]))
            if "cloud_area_fraction" in instant:
                clouds.append(float(instant["cloud_area_fraction"]))

            next_1h = entry.get("data", {}).get("next_1_hours", {}).get("details", {})
            next_6h = entry.get("data", {}).get("next_6_hours", {}).get("details", {})
            if "precipitation_amount" in next_1h:
                precip_total += float(next_1h["precipitation_amount"])
            elif "precipitation_amount" in next_6h:
                precip_total += float(next_6h["precipitation_amount"]) / 6.0

        if not temps or not humidities or not winds:
            raise ValueError(f"MET Norway has insufficient data for {target_str}")

        avg_cloud = sum(clouds) / len(clouds) if clouds else None
        solar_kwh = self._estimate_solar_radiation_kwh(latitude, target_date, avg_cloud)

        return WeatherResponse(
            date=target_str,
            temperature_mean_c=round(sum(temps) / len(temps), 2),
            temperature_max_c=round(max(temps), 2),
            temperature_min_c=round(min(temps), 2),
            relative_humidity_percent=round(sum(humidities) / len(humidities), 2),
            precipitation_mm_day=round(precip_total, 2),
            wind_speed_m_s=round(max(winds), 2),
            solar_radiation_kwh_m2_day=solar_kwh,
            source="MET Norway (Fallback)",
            data_type="forecast",
        )

    def _fetch_nasa_power_weather(
        self, latitude: float, longitude: float, target_date: date
    ) -> WeatherResponse:
        """Fetch daily agrometeorological weather from NASA POWER API (free, no API key)."""
        url = "https://power.larc.nasa.gov/api/temporal/daily/point"
        ymd = target_date.strftime("%Y%m%d")
        params = {
            "parameters": "T2M,T2M_MAX,T2M_MIN,RH2M,PRECTOTCORR,WS2M,ALLSKY_SFC_SW_DWN",
            "community": "AG",
            "longitude": round(longitude, 4),
            "latitude": round(latitude, 4),
            "start": ymd,
            "end": ymd,
            "format": "JSON",
        }

        with httpx.Client(timeout=max(HTTP_TIMEOUT_SECONDS, 15.0)) as client:
            response = client.get(url, params=params)
            if response.status_code != 200:
                raise RuntimeError(f"NASA POWER returned HTTP {response.status_code}")
            data = response.json()

        param_data = data.get("properties", {}).get("parameter", {})

        def get_power_val(key: str, default: Optional[float] = None) -> Optional[float]:
            val = param_data.get(key, {}).get(ymd)
            if val is None or float(val) <= -900:
                return default
            return float(val)

        temp_mean = get_power_val("T2M")
        temp_max = get_power_val("T2M_MAX")
        temp_min = get_power_val("T2M_MIN")
        humidity = get_power_val("RH2M")
        precip = get_power_val("PRECTOTCORR", 0.0)
        wind = get_power_val("WS2M")
        solar_kwh = get_power_val("ALLSKY_SFC_SW_DWN")

        if temp_mean is None or temp_max is None or temp_min is None or humidity is None or wind is None:
            raise ValueError(f"NASA POWER data incomplete for {target_date.isoformat()}")

        if solar_kwh is None:
            solar_kwh = self._estimate_solar_radiation_kwh(latitude, target_date)

        return WeatherResponse(
            date=target_date.isoformat(),
            temperature_mean_c=round(temp_mean, 2),
            temperature_max_c=round(temp_max, 2),
            temperature_min_c=round(temp_min, 2),
            relative_humidity_percent=round(humidity, 2),
            precipitation_mm_day=round(precip if precip is not None else 0.0, 2),
            wind_speed_m_s=round(wind, 2),
            solar_radiation_kwh_m2_day=round(solar_kwh, 4),
            source="NASA POWER (Fallback)",
            data_type="archive",
        )

    def _fetch_forecast_weather(
        self, latitude: float, longitude: float, target_date: date
    ) -> WeatherResponse:
        params = {
            "latitude": latitude,
            "longitude": longitude,
            "daily": [
                "temperature_2m_mean",
                "temperature_2m_max",
                "temperature_2m_min",
                "relative_humidity_2m_mean",
                "precipitation_sum",
                "wind_speed_10m_max",
                "shortwave_radiation_sum",
            ],
            "wind_speed_unit": "ms",
            "timezone": "auto",
            "past_days": 7,
            "forecast_days": 16,
        }

        data = self._make_request(OPEN_METEO_FORECAST_URL, params)
        return self._parse_daily_response(data, target_date, source="Open-Meteo", data_type="forecast")

    def _fetch_archive_weather(
        self, latitude: float, longitude: float, target_date: date
    ) -> WeatherResponse:
        date_str = target_date.isoformat()
        params = {
            "latitude": latitude,
            "longitude": longitude,
            "start_date": date_str,
            "end_date": date_str,
            "daily": [
                "temperature_2m_mean",
                "temperature_2m_max",
                "temperature_2m_min",
                "relative_humidity_2m_mean",
                "precipitation_sum",
                "wind_speed_10m_max",
                "shortwave_radiation_sum",
            ],
            "wind_speed_unit": "ms",
            "timezone": "auto",
        }

        data = self._make_request(OPEN_METEO_ARCHIVE_URL, params)
        return self._parse_daily_response(data, target_date, source="Open-Meteo Historical", data_type="archive")

    def _make_request(self, url: str, params: Dict[str, Any]) -> Dict[str, Any]:
        last_error = None
        for attempt in range(HTTP_MAX_RETRIES + 1):
            try:
                with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
                    response = client.get(url, params=params)
                    if response.status_code == 200:
                        return response.json()
                    elif response.status_code == 400:
                        detail = response.json().get("reason", response.text)
                        raise ValueError(f"Open-Meteo validation error: {detail}")
                    else:
                        raise RuntimeError(
                            f"Open-Meteo returned HTTP {response.status_code}: {response.text}"
                        )
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Weather API request attempt %d failed: %s", attempt + 1, exc
                )
                time.sleep(0.01 * (attempt + 1))

        raise RuntimeError(
            f"Failed to connect to weather data service ({url}): {last_error}"
        )

    def _parse_daily_response(
        self, data: Dict[str, Any], target_date: date, source: str, data_type: str
    ) -> WeatherResponse:
        daily = data.get("daily")
        if not daily or "time" not in daily:
            raise ValueError(f"Weather API response does not contain daily data for {target_date.isoformat()}")

        times = daily["time"]
        date_str = target_date.isoformat()

        if date_str not in times:
            raise ValueError(
                f"Requested prediction date {date_str} is not available in weather data. "
                f"Available dates: {times[0]} to {times[-1]}."
            )

        idx = times.index(date_str)

        def get_val(key: str, default: Optional[float] = None) -> Optional[float]:
            arr = daily.get(key)
            if arr is not None and idx < len(arr):
                val = arr[idx]
                if val is not None:
                    return float(val)
            return default

        temp_max = get_val("temperature_2m_max")
        temp_min = get_val("temperature_2m_min")
        temp_mean = get_val("temperature_2m_mean")

        if temp_max is None or temp_min is None:
            raise ValueError(f"Temperature data is missing for {date_str}")

        if temp_mean is None:
            temp_mean = round((temp_max + temp_min) / 2.0, 2)

        rel_humidity = get_val("relative_humidity_2m_mean")
        if rel_humidity is None:
            # If humidity is not directly in daily, estimate or validate
            raise ValueError(f"Relative humidity data is missing for {date_str}")

        precip = get_val("precipitation_sum", 0.0)
        if precip is None:
            precip = 0.0

        wind_speed = get_val("wind_speed_10m_max")
        if wind_speed is None:
            raise ValueError(f"Wind speed data is missing for {date_str}")

        shortwave_radiation_mj = get_val("shortwave_radiation_sum")
        if shortwave_radiation_mj is None:
            raise ValueError(f"Solar radiation data is missing for {date_str}")

        # Unit conversion: Open-Meteo shortwave_radiation_sum is in MJ/m²/day
        # 1 kWh = 3.6 MJ -> kWh/m²/day = MJ/m²/day / 3.6
        solar_radiation_kwh = round(shortwave_radiation_mj / 3.6, 4)

        return WeatherResponse(
            date=date_str,
            temperature_mean_c=round(temp_mean, 2),
            temperature_max_c=round(temp_max, 2),
            temperature_min_c=round(temp_min, 2),
            relative_humidity_percent=round(rel_humidity, 2),
            precipitation_mm_day=round(precip, 2),
            wind_speed_m_s=round(wind_speed, 2),
            solar_radiation_kwh_m2_day=round(solar_radiation_kwh, 4),
            source=source,
            data_type=data_type,
        )


weather_service = WeatherService()
