import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
from dotenv import load_dotenv
from sqlalchemy import text

from db import engine, log_pipeline_run

load_dotenv()

OPENAQ_API_KEY = os.getenv("OPENAQ_API_KEY")
BASE_URL = "https://api.openaq.org/v3"

TARGET_PARAMS = {"pm25", "pm10", "no2", "so2", "co", "o3"}

CPCB_BREAKPOINTS: dict[str, list[tuple[float, float, int, int]]] = {
    "pm25": [(0, 30, 0, 50), (30, 60, 51, 100), (60, 90, 101, 200), (90, 120, 201, 300), (120, 250, 301, 400), (250, 500, 401, 500)],
    "pm10": [(0, 50, 0, 50), (50, 100, 51, 100), (100, 250, 101, 200), (250, 350, 201, 300), (350, 430, 301, 400), (430, 1000, 401, 500)],
    "no2": [(0, 40, 0, 50), (40, 80, 51, 100), (80, 180, 101, 200), (180, 280, 201, 300), (280, 400, 301, 400), (400, 1000, 401, 500)],
    "so2": [(0, 40, 0, 50), (40, 80, 51, 100), (80, 380, 101, 200), (380, 800, 201, 300), (800, 1600, 301, 400), (1600, 3000, 401, 500)],
    "co": [(0.0, 1.0, 0, 50), (1.0, 2.0, 51, 100), (2.0, 10.0, 101, 200), (10.0, 17.0, 201, 300), (17.0, 34.0, 301, 400), (34.0, 100.0, 401, 500)],
    "o3": [(0, 50, 0, 50), (50, 100, 51, 100), (100, 168, 101, 200), (168, 208, 201, 300), (208, 748, 301, 400), (748, 1500, 401, 500)],
}


def compute_sub_index(pollutant: str, concentration: float | None) -> int | None:
    if concentration is None or concentration < 0:
        return None
    bands = CPCB_BREAKPOINTS.get(pollutant)
    if not bands:
        return None
    for bp_lo, bp_hi, i_lo, i_hi in bands:
        if bp_lo <= concentration <= bp_hi:
            sub = i_lo + ((i_hi - i_lo) / (bp_hi - bp_lo)) * (concentration - bp_lo)
            return round(sub)
    return 500


def compute_cpcb_aqi(readings: dict[str, float | None]) -> int | None:
    sub_indices = [
        idx
        for param, val in readings.items()
        if (idx := compute_sub_index(param, val)) is not None
    ]
    return max(sub_indices) if sub_indices else None


def openaq_get(endpoint: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    if not OPENAQ_API_KEY:
        raise ValueError("OPENAQ_API_KEY is missing in .env")

    headers = {"X-API-Key": OPENAQ_API_KEY}
    url = f"{BASE_URL}{endpoint}"

    for attempt in range(3):
        resp = requests.get(url, headers=headers, params=params, timeout=30)
        if resp.status_code == 429:
            time.sleep(15 * (attempt + 1))
            continue
        resp.raise_for_status()
        return resp.json()

    raise RuntimeError(f"OpenAQ API rate-limited after retries: {url}")


def parse_utc(ts_str: str) -> datetime:
    return datetime.fromisoformat(ts_str.replace("Z", "+00:00")).astimezone(timezone.utc)


def fetch_and_store_openaq(region_id: int | None = None) -> int:
    started_at = datetime.now(timezone.utc)
    cutoff_time = started_at - timedelta(hours=48)

    try:
        # 1. Load active monitored regions (or one specific region if triggered from UI)
        with engine.connect() as conn:
            if region_id is not None:
                regions = conn.execute(
                    text("SELECT * FROM monitored_regions WHERE region_id = :rid;"),
                    {"rid": region_id},
                ).mappings().all()
            else:
                regions = conn.execute(
                    text("SELECT * FROM monitored_regions WHERE is_active = TRUE ORDER BY region_id;")
                ).mappings().all()

        if not regions:
            raise RuntimeError("No active regions found in monitored_regions.")

        active_stations_map: dict[str, dict[str, Any]] = {}

        for reg in regions:
            if reg["query_mode"] == "bbox" and reg["bbox"]:
                query_params = {"bbox": reg["bbox"], "limit": 100}
            else:
                radius = min(int(reg["radius_m"] or 25000), 25000)
                query_params = {
                    "coordinates": f"{float(reg['center_lat']):.4f},{float(reg['center_lon']):.4f}",
                    "radius": radius,
                    "limit": 100,
                }

            loc_data = openaq_get("/locations", params=query_params)
            for loc in loc_data.get("results", []):
                dt_last_utc = (loc.get("datetimeLast") or {}).get("utc")
                if not dt_last_utc or parse_utc(dt_last_utc) < cutoff_time:
                    continue

                coords = loc.get("coordinates") or {}
                lat, lon = coords.get("latitude"), coords.get("longitude")
                if lat is None or lon is None:
                    continue

                sensor_map: dict[int, tuple[str, str]] = {}
                for s in loc.get("sensors", []):
                    param_info = s.get("parameter") or {}
                    p_name = (param_info.get("name") or "").lower()
                    p_units = (param_info.get("units") or "").lower()
                    if p_name in TARGET_PARAMS:
                        sensor_map[int(s["id"])] = (p_name, p_units)

                if not sensor_map:
                    continue

                sid = str(loc["id"])
                active_stations_map[sid] = {
                    "station_id": sid,
                    "region_id": int(reg["region_id"]),
                    "station_name": loc.get("name") or f"Station-{sid}",
                    "city": loc.get("locality") or reg["region_name"],
                    "latitude": float(lat),
                    "longitude": float(lon),
                    "sensor_map": sensor_map,
                }

        active_stations = list(active_stations_map.values())

        # 2. Upsert active stations into PostgreSQL
        station_upsert = text("""
            INSERT INTO stations (
                station_id, region_id, station_name, city, latitude, longitude, geom, is_active
            )
            VALUES (
                :station_id,
                :region_id,
                :station_name,
                :city,
                :latitude,
                :longitude,
                CAST(ST_SetSRID(ST_MakePoint(:longitude, :latitude), 4326) AS geography),
                TRUE
            )
            ON CONFLICT (station_id) DO UPDATE SET
                region_id = EXCLUDED.region_id,
                station_name = EXCLUDED.station_name,
                city = EXCLUDED.city,
                latitude = EXCLUDED.latitude,
                longitude = EXCLUDED.longitude,
                geom = EXCLUDED.geom,
                is_active = TRUE;
        """)

        with engine.begin() as conn:
            for st in active_stations:
                conn.execute(
                    station_upsert,
                    {
                        "station_id": st["station_id"],
                        "region_id": st["region_id"],
                        "station_name": st["station_name"],
                        "city": st["city"],
                        "latitude": st["latitude"],
                        "longitude": st["longitude"],
                    },
                )

        # 3. Fetch latest readings per active station and upsert into air_quality_readings
        reading_upsert = text("""
            INSERT INTO air_quality_readings (
                station_id, recorded_at, pm25, pm10, no2, so2, co, o3, cpcb_aqi
            )
            VALUES (
                :station_id, :recorded_at, :pm25, :pm10, :no2, :so2, :co, :o3, :cpcb_aqi
            )
            ON CONFLICT (station_id, recorded_at) DO UPDATE SET
                pm25 = COALESCE(EXCLUDED.pm25, air_quality_readings.pm25),
                pm10 = COALESCE(EXCLUDED.pm10, air_quality_readings.pm10),
                no2 = COALESCE(EXCLUDED.no2, air_quality_readings.no2),
                so2 = COALESCE(EXCLUDED.so2, air_quality_readings.so2),
                co = COALESCE(EXCLUDED.co, air_quality_readings.co),
                o3 = COALESCE(EXCLUDED.o3, air_quality_readings.o3),
                cpcb_aqi = COALESCE(EXCLUDED.cpcb_aqi, air_quality_readings.cpcb_aqi);
        """)

        rows_upserted = 0
        with engine.begin() as conn:
            for st in active_stations:
                latest_data = openaq_get(f"/locations/{st['station_id']}/latest")
                results = latest_data.get("results", [])

                hourly_buckets: dict[datetime, dict[str, float | None]] = {}
                for item in results:
                    s_id = int(item.get("sensorsId", -1))
                    if s_id not in st["sensor_map"]:
                        continue

                    val = item.get("value")
                    dt_utc_str = (item.get("datetime") or {}).get("utc")
                    if val is None or val < 0 or not dt_utc_str:
                        continue

                    param_name, units = st["sensor_map"][s_id]
                    val_float = float(val)

                    if param_name == "co" and ("µg" in units or "ug" in units):
                        val_float = round(val_float / 1000.0, 3)

                    ts_hour = parse_utc(dt_utc_str).replace(minute=0, second=0, microsecond=0)
                    bucket = hourly_buckets.setdefault(
                        ts_hour,
                        {"pm25": None, "pm10": None, "no2": None, "so2": None, "co": None, "o3": None},
                    )
                    bucket[param_name] = val_float

                for recorded_at, vals in hourly_buckets.items():
                    aqi = compute_cpcb_aqi(vals)
                    conn.execute(
                        reading_upsert,
                        {
                            "station_id": st["station_id"],
                            "recorded_at": recorded_at,
                            "pm25": vals["pm25"],
                            "pm10": vals["pm10"],
                            "no2": vals["no2"],
                            "so2": vals["so2"],
                            "co": vals["co"],
                            "o3": vals["o3"],
                            "cpcb_aqi": aqi,
                        },
                    )
                    rows_upserted += 1

                time.sleep(1.1)

        log_pipeline_run("openaq", "SUCCESS", rows_upserted, started_at)
        print(
            f"OpenAQ ingestion complete: {len(active_stations)} active stations across "
            f"{len(regions)} region(s), {rows_upserted} reading rows saved."
        )
        return rows_upserted

    except Exception as exc:
        log_pipeline_run("openaq", "FAILED", 0, started_at, str(exc))
        raise


if __name__ == "__main__":
    fetch_and_store_openaq()