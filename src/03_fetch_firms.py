import argparse
import csv
import io
import os
from datetime import datetime, timezone
from typing import Any

import requests
from dotenv import load_dotenv
from sqlalchemy import text

from db import engine, log_pipeline_run

load_dotenv()

FIRMS_MAP_KEY = os.getenv("FIRMS_MAP_KEY")
FIRMS_AREA_URL = "https://firms.modaps.eosdis.nasa.gov/api/area/csv"

VIIRS_SOURCES = [
    "VIIRS_SNPP_NRT",
    "VIIRS_NOAA20_NRT",
    "VIIRS_NOAA21_NRT",
]

UPWIND_PAD_DEG = 4.0  # ~400 km regional fire buffer around each watched region


def parse_firms_timestamp(acq_date: str, acq_time: str) -> datetime:
    hhmm = f"{int(acq_time):04d}"
    hour = int(hhmm[:2])
    minute = int(hhmm[2:])
    dt_naive = datetime.strptime(acq_date.strip(), "%Y-%m-%d").replace(hour=hour, minute=minute)
    return dt_naive.replace(tzinfo=timezone.utc)


def get_dynamic_upwind_boxes(region_id: int | None = None) -> list[str]:
    """Compute a padded ~400 km bounding box for active monitored regions (optionally one region)."""
    region_filter = "AND r.region_id = :rid" if region_id is not None else ""
    params: dict[str, Any] = {"pad": UPWIND_PAD_DEG}
    if region_id is not None:
        params["rid"] = region_id

    with engine.connect() as conn:
        rows = conn.execute(
            text(f"""
                SELECT
                    r.region_id,
                    COALESCE(MIN(s.longitude), r.center_lon) - :pad AS min_lon,
                    COALESCE(MIN(s.latitude), r.center_lat) - :pad AS min_lat,
                    COALESCE(MAX(s.longitude), r.center_lon) + :pad AS max_lon,
                    COALESCE(MAX(s.latitude), r.center_lat) + :pad AS max_lat
                FROM monitored_regions r
                LEFT JOIN stations s
                  ON r.region_id = s.region_id AND s.is_active = TRUE
                WHERE r.is_active = TRUE
                  {region_filter}
                GROUP BY r.region_id, r.center_lon, r.center_lat;
            """),
            params,
        ).mappings().all()

    boxes: list[str] = []
    for row in rows:
        if row["min_lon"] is None or row["min_lat"] is None:
            continue
        min_lon = max(-180.0, float(row["min_lon"]))
        min_lat = max(-90.0, float(row["min_lat"]))
        max_lon = min(180.0, float(row["max_lon"]))
        max_lat = min(90.0, float(row["max_lat"]))
        boxes.append(f"{min_lon:.2f},{min_lat:.2f},{max_lon:.2f},{max_lat:.2f}")

    return boxes or ["73.50,27.00,79.50,32.50"]


def fetch_and_store_firms(day_range: int = 2, region_id: int | None = None) -> int:
    started_at = datetime.now(timezone.utc)

    try:
        if not FIRMS_MAP_KEY:
            raise ValueError("FIRMS_MAP_KEY is missing in .env")

        upwind_boxes = get_dynamic_upwind_boxes(region_id=region_id)
        deduped_fires: dict[tuple[float, float, datetime, str], dict[str, Any]] = {}

        for bbox in upwind_boxes:
            for source in VIIRS_SOURCES:
                url = f"{FIRMS_AREA_URL}/{FIRMS_MAP_KEY}/{source}/{bbox}/{day_range}"
                resp = requests.get(url, timeout=45)
                resp.raise_for_status()

                body = resp.text.strip()
                if not body or body.startswith("Invalid"):
                    raise RuntimeError(f"NASA FIRMS API error for {source}: {body[:200]}")

                reader = csv.DictReader(io.StringIO(body))
                for row in reader:
                    lat_str = row.get("latitude")
                    lon_str = row.get("longitude")
                    acq_date = row.get("acq_date")
                    acq_time = row.get("acq_time")
                    if not (lat_str and lon_str and acq_date and acq_time):
                        continue

                    lat = round(float(lat_str), 5)
                    lon = round(float(lon_str), 5)
                    detected_at = parse_firms_timestamp(acq_date, acq_time)
                    frp_val = float(row["frp"]) if row.get("frp") not in (None, "") else None
                    confidence = (row.get("confidence") or "").strip()
                    satellite = (row.get("satellite") or source).strip()

                    key = (lat, lon, detected_at, satellite)
                    deduped_fires[key] = {
                        "detected_at": detected_at,
                        "latitude": lat,
                        "longitude": lon,
                        "frp": frp_val,
                        "confidence": confidence,
                        "satellite": satellite,
                    }

        fire_rows = list(deduped_fires.values())

        if fire_rows:
            fire_upsert = text("""
                INSERT INTO fire_detections (
                    detected_at, latitude, longitude, frp, confidence, satellite, geom
                )
                VALUES (
                    :detected_at,
                    :latitude,
                    :longitude,
                    :frp,
                    :confidence,
                    :satellite,
                    CAST(ST_SetSRID(ST_MakePoint(:longitude, :latitude), 4326) AS geography)
                )
                ON CONFLICT (latitude, longitude, detected_at, satellite) DO UPDATE SET
                    frp = EXCLUDED.frp,
                    confidence = EXCLUDED.confidence;
            """)

            with engine.begin() as conn:
                conn.execute(fire_upsert, fire_rows)

        rows_count = len(fire_rows)
        log_pipeline_run("nasa_firms", "SUCCESS", rows_count, started_at)
        print(
            f"NASA FIRMS ingestion complete: {rows_count} unique active fire detections saved "
            f"across {len(upwind_boxes)} region box(es)."
        )
        return rows_count

    except Exception as exc:
        log_pipeline_run("nasa_firms", "FAILED", 0, started_at, str(exc))
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--region-id", type=int, default=None)
    parser.add_argument("--day-range", type=int, default=2)
    args = parser.parse_args()
    fetch_and_store_firms(day_range=args.day_range, region_id=args.region_id)