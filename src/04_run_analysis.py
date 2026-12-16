import argparse
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.cluster import KMeans
from sklearn.preprocessing import StandardScaler
from sqlalchemy import text

SRC_DIR = Path(__file__).resolve().parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from db import engine, log_pipeline_run  # noqa: E402
from utils import compute_sub_index  # noqa: E402

def degrees_to_compass(deg: float | None) -> str:
    if deg is None or pd.isna(deg):
        return "Variable"
    dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    idx = round((float(deg) % 360) / 45.0) % 8
    return dirs[idx]


def angular_diff_deg(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def assign_region_clusters(region_df: pd.DataFrame) -> pd.Series:
    """Cluster fresh stations within a single region from cleanest (0) to worst (k-1)."""
    pollutant_cols = ["pm25", "pm10", "no2", "so2", "co", "o3"]
    feat_matrix = region_df[pollutant_cols].copy()
    for col in pollutant_cols:
        median_val = feat_matrix[col].median()
        feat_matrix[col] = feat_matrix[col].fillna(0.0 if pd.isna(median_val) else median_val)

    n_clusters = min(3, len(region_df))
    if n_clusters < 2 or feat_matrix.nunique().max() <= 1:
        return pd.Series(0, index=region_df.index, dtype=int)

    scaled = StandardScaler().fit_transform(feat_matrix)
    raw_labels = KMeans(n_clusters=n_clusters, random_state=42, n_init=10).fit_predict(scaled)

    temp = region_df.copy()
    temp["_raw"] = raw_labels
    rank_col = "cpcb_aqi" if temp["cpcb_aqi"].notna().any() else "pm25"
    order = temp.groupby("_raw")[rank_col].mean().fillna(0).sort_values().index.tolist()
    label_map = {old_id: new_id for new_id, old_id in enumerate(order)}
    return temp["_raw"].map(label_map).astype(int)


def run_spatial_and_forecast_analysis(region_id: int | None = None) -> int:
    started_at = datetime.now(timezone.utc)
    run_at = started_at.replace(minute=0, second=0, microsecond=0)

    station_filter = "AND s.region_id = :rid" if region_id is not None else ""
    weather_station_filter = (
        "AND station_id IN (SELECT station_id FROM stations WHERE is_active = TRUE AND region_id = :rid)"
        if region_id is not None
        else ""
    )
    query_params: dict[str, Any] = {"rid": region_id} if region_id is not None else {}

    try:
        with engine.connect() as conn:
            # Only cluster and forecast stations with fresh readings (<= 6 hours old)
            aq_df = pd.read_sql(
                text(f"""
                    SELECT DISTINCT ON (s.station_id)
                        s.station_id,
                        s.region_id,
                        s.station_name,
                        r.recorded_at AS aq_time,
                        r.pm25,
                        r.pm10,
                        r.no2,
                        r.so2,
                        r.co,
                        r.o3,
                        r.cpcb_aqi
                    FROM stations s
                    JOIN air_quality_readings r ON s.station_id = r.station_id
                    WHERE s.is_active = TRUE
                      AND s.region_id IS NOT NULL
                      AND r.recorded_at >= NOW() - INTERVAL '6 hours'
                      {station_filter}
                    ORDER BY s.station_id, r.recorded_at DESC;
                """),
                conn,
                params=query_params,
            )

            if aq_df.empty:
                log_pipeline_run("analysis_forecast", "SUCCESS", 0, started_at)
                print("Analysis & forecast skipped: 0 stations with readings <= 6 hours old.")
                return 0

            curr_weather_df = pd.read_sql(
                text(f"""
                    SELECT DISTINCT ON (station_id)
                        station_id,
                        wind_speed_ms,
                        wind_direction_deg,
                        boundary_layer_height_m,
                        temp_c,
                        humidity_pct
                    FROM weather_observations
                    WHERE recorded_at BETWEEN NOW() - INTERVAL '48 hours' AND NOW() + INTERVAL '72 hours'
                      {weather_station_filter}
                    ORDER BY station_id, ABS(EXTRACT(EPOCH FROM (recorded_at - NOW())));
                """),
                conn,
                params=query_params,
            )

            fut_weather_df = pd.read_sql(
                text(f"""
                    SELECT DISTINCT ON (station_id)
                        station_id,
                        wind_speed_ms AS fut_wind_speed_ms,
                        boundary_layer_height_m AS fut_blh_m
                    FROM weather_observations
                    WHERE recorded_at BETWEEN NOW() - INTERVAL '48 hours' AND NOW() + INTERVAL '72 hours'
                      {weather_station_filter}
                    ORDER BY station_id, ABS(EXTRACT(EPOCH FROM (recorded_at - (NOW() + INTERVAL '24 hours'))));
                """),
                conn,
                params=query_params,
            )

            precip_df = pd.read_sql(
                text(f"""
                    SELECT
                        station_id,
                        COALESCE(SUM(precipitation_mm), 0) AS precip_next_24h
                    FROM weather_observations
                    WHERE recorded_at > NOW()
                      AND recorded_at <= NOW() + INTERVAL '24 hours'
                      {weather_station_filter}
                    GROUP BY station_id;
                """),
                conn,
                params=query_params,
            )

            station_fires_df = pd.read_sql(
                text(f"""
                    SELECT
                        s.station_id,
                        COALESCE(f.frp, 5.0) AS frp,
                        ST_Distance(s.geom, f.geom) / 1000.0 AS distance_km,
                        degrees(ST_Azimuth(s.geom, f.geom)) AS bearing_to_fire_deg
                    FROM stations s
                    JOIN fire_detections f
                      ON ST_DWithin(s.geom, f.geom, 400000)
                    WHERE s.is_active = TRUE
                      AND s.region_id IS NOT NULL
                      {station_filter}
                      AND f.detected_at >= NOW() - INTERVAL '24 hours'
                      AND ST_Distance(s.geom, f.geom) > 50;
                """),
                conn,
                params=query_params,
            )

        df = (
            aq_df.merge(curr_weather_df, on="station_id", how="left")
            .merge(fut_weather_df, on="station_id", how="left")
            .merge(precip_df, on="station_id", how="left")
        )

        # Wind-aligned Upwind Fire Score per station (None when wind direction is missing)
        wind_lookup = dict(zip(df["station_id"], df["wind_direction_deg"]))
        upwind_scores: dict[str, float | None] = {
            sid: (None if pd.isna(wdeg) else 0.0)
            for sid, wdeg in wind_lookup.items()
        }

        for row in station_fires_df.itertuples(index=False):
            wind_deg = wind_lookup.get(row.station_id)
            if wind_deg is None or pd.isna(wind_deg) or pd.isna(row.bearing_to_fire_deg):
                continue

            diff = angular_diff_deg(float(row.bearing_to_fire_deg), float(wind_deg))
            if diff <= 60.0:
                alignment = math.cos(math.radians(diff))
                dist = max(float(row.distance_km), 5.0)
                current_score = upwind_scores[row.station_id] or 0.0
                upwind_scores[row.station_id] = current_score + (float(row.frp) * alignment) / dist

        df["upwind_fire_score"] = df["station_id"].map(
            lambda sid: round(upwind_scores[sid], 2) if upwind_scores[sid] is not None else None
        )

        # Per-region KMeans hotspot clustering
        df["cluster_id"] = 0
        df["is_hotspot"] = False
        for _, region_group in df.groupby("region_id"):
            clusters = assign_region_clusters(region_group)
            df.loc[region_group.index, "cluster_id"] = clusters
            max_c = int(clusters.max())
            is_top_tier = (clusters == max_c) & (max_c >= 1) & (region_group["cpcb_aqi"].fillna(0) >= 150)
            df.loc[region_group.index, "is_hotspot"] = is_top_tier | (
                    region_group["cpcb_aqi"].fillna(0) >= 300
            )

        records_to_upsert: list[dict[str, Any]] = []
        for row in df.itertuples(index=False):
            curr_pm25 = None if pd.isna(row.pm25) else float(row.pm25)
            curr_aqi = None if pd.isna(row.cpcb_aqi) else int(round(float(row.cpcb_aqi)))
            base_reading_at = row.aq_time.to_pydatetime() if hasattr(row.aq_time, "to_pydatetime") else row.aq_time

            weather_ok = all(
                pd.notna(v)
                for v in (
                    row.wind_speed_ms,
                    row.boundary_layer_height_m,
                    row.fut_wind_speed_ms,
                    row.fut_blh_m,
                )
            )

            fire_score = None if pd.isna(row.upwind_fire_score) else float(row.upwind_fire_score)

            if weather_ok and curr_pm25 is not None:
                curr_vent = max(float(row.wind_speed_ms) * float(row.boundary_layer_height_m), 150.0)
                fut_vent = max(float(row.fut_wind_speed_ms) * float(row.fut_blh_m), 150.0)

                dispersion_factor = float(np.clip((curr_vent / fut_vent) ** 0.35, 0.72, 1.32))
                fire_boost = 0.35 * min(fire_score or 0.0, 80.0)
                precip_24h = 0.0 if pd.isna(row.precip_next_24h) else float(row.precip_next_24h)
                rain_factor = 0.85 if precip_24h >= 1.0 else 1.0

                pred_pm25 = round(max((curr_pm25 * dispersion_factor + fire_boost) * rain_factor, 5.0), 1)
                pred_aqi = compute_sub_index("pm25", pred_pm25)
            else:
                pred_pm25 = None
                pred_aqi = None

            if pd.isna(row.wind_direction_deg):
                source_dir = "Variable (Wind Data Missing)"
            else:
                compass = degrees_to_compass(row.wind_direction_deg)
                if (fire_score or 0.0) >= 10.0:
                    source_dir = f"{compass} (Upwind Fires + Urban)"
                elif (fire_score or 0.0) > 0.0:
                    source_dir = f"{compass} (Minor Upwind Fires)"
                else:
                    source_dir = f"{compass} (Local Urban / Traffic)"

            records_to_upsert.append(
                {
                    "station_id": row.station_id,
                    "run_at": run_at,
                    "base_reading_at": base_reading_at,
                    "current_pm25": curr_pm25,
                    "current_aqi": curr_aqi,
                    "predicted_pm25_24h": pred_pm25,
                    "predicted_aqi_24h": pred_aqi,
                    "cluster_id": int(row.cluster_id),
                    "is_hotspot": bool(row.is_hotspot),
                    "upwind_fire_score": fire_score,
                    "estimated_source_dir": source_dir,
                }
            )

        upsert_sql = text("""
            INSERT INTO forecasts_and_hotspots (
                station_id, run_at, base_reading_at, current_pm25, current_aqi,
                predicted_pm25_24h, predicted_aqi_24h, cluster_id,
                is_hotspot, upwind_fire_score, estimated_source_dir
            )
            VALUES (
                :station_id, :run_at, :base_reading_at, :current_pm25, :current_aqi,
                :predicted_pm25_24h, :predicted_aqi_24h, :cluster_id,
                :is_hotspot, :upwind_fire_score, :estimated_source_dir
            )
            ON CONFLICT (station_id, run_at) DO UPDATE SET
                base_reading_at = EXCLUDED.base_reading_at,
                current_pm25 = EXCLUDED.current_pm25,
                current_aqi = EXCLUDED.current_aqi,
                predicted_pm25_24h = EXCLUDED.predicted_pm25_24h,
                predicted_aqi_24h = EXCLUDED.predicted_aqi_24h,
                cluster_id = EXCLUDED.cluster_id,
                is_hotspot = EXCLUDED.is_hotspot,
                upwind_fire_score = EXCLUDED.upwind_fire_score,
                estimated_source_dir = EXCLUDED.estimated_source_dir;
        """)

        with engine.begin() as conn:
            conn.execute(upsert_sql, records_to_upsert)

        rows_count = len(records_to_upsert)
        hotspot_count = sum(1 for r in records_to_upsert if r["is_hotspot"])
        log_pipeline_run("analysis_forecast", "SUCCESS", rows_count, started_at)
        print(
            f"Analysis & forecast complete: {rows_count} fresh stations processed, "
            f"{hotspot_count} active hotspots identified."
        )
        return rows_count

    except Exception as exc:
        log_pipeline_run("analysis_forecast", "FAILED", 0, started_at, str(exc))
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--region-id", type=int, default=None)
    args = parser.parse_args()
    run_spatial_and_forecast_analysis(region_id=args.region_id)