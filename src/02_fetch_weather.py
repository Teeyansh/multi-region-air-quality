import argparse
import time
from datetime import datetime, timezone
from typing import Any

import requests
from psycopg2.extras import execute_values
from sqlalchemy import text

from db import engine, log_pipeline_run

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
BATCH_SIZE = 15


def chunk_list(items: list[Any], size: int) -> list[list[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def fetch_open_meteo_batch(
        session: requests.Session,
        params: dict[str, Any],
        max_retries: int = 2,
) -> dict | list | None:
    for attempt in range(max_retries):
        try:
            resp = session.get(OPEN_METEO_URL, params=params, timeout=(45, 60))
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            wait_s = (2 ** attempt) * 5
            print(
                f"Open-Meteo network/TLS error ({type(exc).__name__}); "
                f"attempt {attempt + 1}/{max_retries}"
            )
            if attempt < max_retries - 1:
                time.sleep(wait_s)
            continue

        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 429 or resp.status_code >= 500:
            retry_after = resp.headers.get("Retry-After")
            wait_s = (
                min(int(retry_after), 60)
                if retry_after and retry_after.isdigit()
                else (2 ** attempt) * 5
            )
            print(f"Open-Meteo HTTP {resp.status_code}; attempt {attempt + 1}/{max_retries}")
            if attempt < max_retries - 1:
                time.sleep(wait_s)
            continue
        resp.raise_for_status()

    print("Warning: Open-Meteo request failed after retries; skipping batch.")
    return None


def fetch_and_store_weather(region_id: int | None = None) -> int:
    started_at = datetime.now(timezone.utc)

    try:
        # 1. Load active stations (optionally filtered to one region)
        with engine.connect() as conn:
            if region_id is not None:
                stations = conn.execute(
                    text("""
                        SELECT station_id, latitude, longitude
                        FROM stations
                        WHERE is_active = TRUE AND region_id = :rid
                        ORDER BY station_id;
                    """),
                    {"rid": region_id},
                ).mappings().all()
            else:
                stations = conn.execute(
                    text("""
                        SELECT station_id, latitude, longitude
                        FROM stations
                        WHERE is_active = TRUE
                        ORDER BY station_id;
                    """)
                ).mappings().all()

        if not stations:
            raise RuntimeError("No active stations found in DB. Run 01_fetch_openaq.py first.")

        rows_to_upsert: list[dict[str, Any]] = []
        batches = chunk_list(list(stations), BATCH_SIZE)
        consecutive_failures = 0
        failed_batches = 0

        # 2. Reuse one HTTPS session across batched coordinate requests with retry
        with requests.Session() as session:
            for idx, batch in enumerate(batches):
                if idx > 0:
                    time.sleep(1.5)

                lats = ",".join(f"{s['latitude']:.5f}" for s in batch)
                lons = ",".join(f"{s['longitude']:.5f}" for s in batch)

                params = {
                    "latitude": lats,
                    "longitude": lons,
                    "hourly": (
                        "temperature_2m,relative_humidity_2m,wind_speed_10m,"
                        "wind_direction_10m,boundary_layer_height,precipitation"
                    ),
                    "wind_speed_unit": "ms",
                    "timezone": "UTC",
                    "past_hours": 24,
                    "forecast_hours": 48,
                }

                payload = fetch_open_meteo_batch(session, params)
                if payload is None:
                    failed_batches += 1
                    consecutive_failures += 1
                    if consecutive_failures >= 2:
                        print("Two consecutive Open-Meteo batches failed; skipping remaining batches.")
                        break
                    continue
                consecutive_failures = 0

                # Open-Meteo returns a dict for 1 location and a list of dicts for 2+ locations
                location_results = payload if isinstance(payload, list) else [payload]

                for station, loc_data in zip(batch, location_results):
                    hourly = loc_data.get("hourly") or {}
                    times = hourly.get("time") or []
                    temps = hourly.get("temperature_2m") or []
                    humidities = hourly.get("relative_humidity_2m") or []
                    wind_speeds = hourly.get("wind_speed_10m") or []
                    wind_dirs = hourly.get("wind_direction_10m") or []
                    bl_heights = hourly.get("boundary_layer_height") or []
                    precips = hourly.get("precipitation") or []

                    for i, t_str in enumerate(times):
                        recorded_at = datetime.fromisoformat(f"{t_str}+00:00")
                        rows_to_upsert.append(
                            {
                                "station_id": station["station_id"],
                                "recorded_at": recorded_at,
                                "temp_c": temps[i] if i < len(temps) else None,
                                "humidity_pct": humidities[i] if i < len(humidities) else None,
                                "wind_speed_ms": wind_speeds[i] if i < len(wind_speeds) else None,
                                "wind_direction_deg": wind_dirs[i] if i < len(wind_dirs) else None,
                                "boundary_layer_height_m": bl_heights[i] if i < len(bl_heights) else None,
                                "precipitation_mm": precips[i] if i < len(precips) else None,
                            }
                        )

        # 3. Bulk upsert into weather_observations (if any batches succeeded)
        if not rows_to_upsert:
            log_pipeline_run(
                "open_meteo",
                "DEGRADED",
                0,
                started_at,
                "Open-Meteo failed after retries (timeout/network error, 429, or 5xx); weather will sync on next hourly run.",
            )
            print("Open-Meteo skipped after repeated errors; continuing pipeline.")
            return 0

        # Deduplicate in memory to avoid duplicate keys inside the same multi-row INSERT
        deduped_map = {
            (r["station_id"], r["recorded_at"]): (
                r["station_id"],
                r["recorded_at"],
                r["temp_c"],
                r["humidity_pct"],
                r["wind_speed_ms"],
                r["wind_direction_deg"],
                r["boundary_layer_height_m"],
                r["precipitation_mm"],
            )
            for r in rows_to_upsert
        }
        values = list(deduped_map.values())

        weather_upsert_sql = """
            INSERT INTO weather_observations (
                station_id, recorded_at, temp_c, humidity_pct,
                wind_speed_ms, wind_direction_deg, boundary_layer_height_m, precipitation_mm
            )
            VALUES %s
            ON CONFLICT (station_id, recorded_at) DO UPDATE SET
                temp_c = EXCLUDED.temp_c,
                humidity_pct = EXCLUDED.humidity_pct,
                wind_speed_ms = EXCLUDED.wind_speed_ms,
                wind_direction_deg = EXCLUDED.wind_direction_deg,
                boundary_layer_height_m = EXCLUDED.boundary_layer_height_m,
                precipitation_mm = EXCLUDED.precipitation_mm;
        """

        with engine.begin() as conn:
            with conn.connection.cursor() as cur:
                execute_values(cur, weather_upsert_sql, values, page_size=1000)

        rows_count = len(values)
        status = "PARTIAL" if failed_batches else "SUCCESS"
        note = f"{failed_batches}/{len(batches)} batch(es) failed." if failed_batches else None
        log_pipeline_run("open_meteo", status, rows_count, started_at, note)
        print(
            f"Open-Meteo weather complete ({status}): {rows_count} hourly rows saved "
            f"across {len(stations)} stations ({failed_batches} failed batch(es))."
        )
        return rows_count

    except Exception as exc:
        log_pipeline_run("open_meteo", "FAILED", 0, started_at, str(exc))
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--region-id", type=int, default=None)
    args = parser.parse_args()
    fetch_and_store_weather(region_id=args.region_id)