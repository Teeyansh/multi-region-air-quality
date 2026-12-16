import argparse
import math
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd
from sklearn.cluster import KMeans
from sklearn.preprocessing import StandardScaler
from sqlalchemy import text

from db import engine, log_pipeline_run

PM25_BREAKPOINTS: list[tuple[float, float, int, int]] = [
    (0, 30, 0, 50),
    (30, 60, 51, 100),
    (60, 90, 101, 200),
    (90, 120, 201, 300),
    (120, 250, 301, 400),
    (250, 500, 401, 500),
]


def clean_num(val: Any, default: float) -> float:
    """Safely replace None or pandas NaN with a finite float fallback."""
    if val is None or pd.isna(val):
        return default
    return float(val)


def pm25_to_aqi(pm25: float | None) -> int | None:
    if pm25 is None or pd.isna(pm25) or pm25 < 0:
        return None
    for bp_lo, bp_hi, i_lo, i_hi in PM25_BREAKPOINTS:
        if bp_lo <= pm25 <= bp_hi:
            return round(i_lo + ((i_hi - i_lo) / (bp_hi - bp_lo)) * (pm25 - bp_lo))
    return 500


def degrees_to_compass(deg: float | None) -> str:
    if deg is None or pd.isna(deg):
        return "Variable"
    dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    idx = round((float(deg) % 360) / 45.0) % 8
    return dirs[idx]


def angular_diff_deg(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def assign_region_clusters(region_df: pd.DataFrame) -> pd.Series:
    """Cluster stations within a single region from cleanest (0) to worst (k-1) by CPCB AQI."""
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
        "WHERE station_id IN (SELECT station_id FROM stations WHERE is_active = TRUE AND region_id = :rid)"
        if region_id is not None
        else ""
    )
    precip_station_filter = "AND station_id IN (SELECT station_id FROM stations WHERE is_active = TRUE AND region_id = :rid)" if region_id is not None else ""
    query_params: dict[str, Any] = {"rid": region_id} if region_id is not None else {}

    try:
        with engine.connect() as conn:
            aq_df = pd.read_sql(
                text(f"""
                    SELECT DISTINCT ON (s.station_id)
                        s.station_id,
                        COALESCE(s.region_id, 1) AS region_id,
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
                      AND r.recorded_at >= NOW() - INTERVAL '36 hours'
                      {station_filter}
                    ORDER BY s.station_id, r.recorded_at DESC;
                """),
                conn,
                params=query_params,
            )

            if aq_df.empty:
                raise RuntimeError("No recent air quality readings found. Run 01_fetch_openaq.py first.")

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
                      {precip_station_filter}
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

        # Wind-aligned Upwind Fire Score per station
        wind_lookup = dict(zip(df["station_id"], df["wind_direction_deg"]))
        upwind_scores: dict[str, float] = {sid: 0.0 for sid in df["station_id"]}

        for row in station_fires_df.itertuples(index=False):
            wind_deg = wind_lookup.get(row.station_id)
            if wind_deg is None or pd.isna(wind_deg) or pd.isna(row.bearing_to_fire_deg):
                continue

            diff = angular_diff_deg(float(row.bearing_to_fire_deg), float(wind_deg))
            if diff <= 60.0:
                alignment = math.cos(math.radians(diff))
                dist = max(float(row.distance_km), 5.0)
                upwind_scores[row.station_id] += (float(row.frp) * alignment) / dist

        df["upwind_fire_score"] = df["station_id"].map(upwind_scores).round(2)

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

            curr_wind = clean_num(row.wind_speed_ms, 2.0)
            curr_blh = clean_num(row.boundary_layer_height_m, 500.0)
            fut_wind = clean_num(row.fut_wind_speed_ms, 2.0)
            fut_blh = clean_num(row.fut_blh_m, 500.0)
            precip_24h = clean_num(row.precip_next_24h, 0.0)

            curr_vent = max(curr_wind * curr_blh, 150.0)
            fut_vent = max(fut_wind * fut_blh, 150.0)

            dispersion_factor = float(np.clip((curr_vent / fut_vent) ** 0.35, 0.72, 1.32))
            fire_boost = 0.35 * min(float(row.upwind_fire_score), 80.0)
            rain_factor = 0.85 if precip_24h >= 1.0 else 1.0

            if curr_pm25 is not None:
                pred_pm25 = round(max((curr_pm25 * dispersion_factor + fire_boost) * rain_factor, 5.0), 1)
                pm25_pred_aqi = pm25_to_aqi(pred_pm25)
            else:
                pred_pm25 = None
                pm25_pred_aqi = None

            if curr_aqi is not None:
                scaled_curr_aqi = round(max((curr_aqi * dispersion_factor + fire_boost * 1.5) * rain_factor, 10.0))
                pred_aqi = max(pm25_pred_aqi or 0, scaled_curr_aqi)
            else:
                pred_aqi = pm25_pred_aqi

            compass = degrees_to_compass(row.wind_direction_deg)
            if row.upwind_fire_score >= 10.0:
                source_dir = f"{compass} (Upwind Fires + Urban)"
            elif row.upwind_fire_score > 0.0:
                source_dir = f"{compass} (Minor Upwind Fires)"
            else:
                source_dir = f"{compass} (Local Urban / Traffic)"

            records_to_upsert.append(
                {
                    "station_id": row.station_id,
                    "run_at": run_at,
                    "current_pm25": curr_pm25,
                    "current_aqi": curr_aqi,
                    "predicted_pm25_24h": pred_pm25,
                    "predicted_aqi_24h": pred_aqi,
                    "cluster_id": int(row.cluster_id),
                    "is_hotspot": bool(row.is_hotspot),
                    "upwind_fire_score": float(row.upwind_fire_score),
                    "estimated_source_dir": source_dir,
                }
            )

        upsert_sql = text("""
            INSERT INTO forecasts_and_hotspots (
                station_id, run_at, current_pm25, current_aqi,
                predicted_pm25_24h, predicted_aqi_24h, cluster_id,
                is_hotspot, upwind_fire_score, estimated_source_dir
            )
            VALUES (
                :station_id, :run_at, :current_pm25, :current_aqi,
                :predicted_pm25_24h, :predicted_aqi_24h, :cluster_id,
                :is_hotspot, :upwind_fire_score, :estimated_source_dir
            )
            ON CONFLICT (station_id, run_at) DO UPDATE SET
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
            f"Analysis & forecast complete: {rows_count} stations processed, "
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