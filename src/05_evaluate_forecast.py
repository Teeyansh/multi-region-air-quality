import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import text

SRC_DIR = Path(__file__).resolve().parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from db import engine, log_pipeline_run  # noqa: E402


def evaluate_logged_forecasts() -> pd.DataFrame:
    """Compare stored 24h forecasts against actual AQI/PM2.5 24h later and two persistence baselines."""
    query = text("""
        SELECT
            f.station_id,
            COALESCE(r.region_name, 'Unassigned') AS region_name,
            s.station_name,
            f.run_at AS forecast_issued_at,
            f.current_aqi AS baseline_same_as_now_aqi,
            f.current_pm25 AS baseline_same_as_now_pm25,
            f.predicted_aqi_24h AS physics_pred_aqi,
            f.predicted_pm25_24h AS physics_pred_pm25,
            f.upwind_fire_score,
            actual.cpcb_aqi AS actual_aqi_24h_later,
            actual.pm25 AS actual_pm25_24h_later,
            yest.cpcb_aqi AS baseline_same_hour_yesterday_aqi,
            yest.pm25 AS baseline_same_hour_yesterday_pm25
        FROM forecasts_and_hotspots f
        JOIN stations s ON f.station_id = s.station_id
        LEFT JOIN monitored_regions r ON s.region_id = r.region_id
        -- Actual observation ~24 hours after forecast was issued
        JOIN LATERAL (
            SELECT cpcb_aqi, pm25
            FROM air_quality_readings a
            WHERE a.station_id = f.station_id
              AND a.recorded_at BETWEEN f.run_at + INTERVAL '23 hours'
                                    AND f.run_at + INTERVAL '25 hours'
            ORDER BY ABS(EXTRACT(EPOCH FROM (a.recorded_at - (f.run_at + INTERVAL '24 hours'))))
            LIMIT 1
        ) actual ON TRUE
        -- "Same hour yesterday" baseline (~24 hours before forecast issuance)
        LEFT JOIN LATERAL (
            SELECT cpcb_aqi, pm25
            FROM air_quality_readings y
            WHERE y.station_id = f.station_id
              AND y.recorded_at BETWEEN f.run_at - INTERVAL '25 hours'
                                    AND f.run_at - INTERVAL '23 hours'
            ORDER BY ABS(EXTRACT(EPOCH FROM (y.recorded_at - (f.run_at - INTERVAL '24 hours'))))
            LIMIT 1
        ) yest ON TRUE
        WHERE f.predicted_aqi_24h IS NOT NULL
          AND f.predicted_pm25_24h IS NOT NULL
          AND f.base_reading_at IS NOT NULL
          AND (f.run_at - f.base_reading_at) <= INTERVAL '6 hours'
          AND actual.cpcb_aqi IS NOT NULL;
    """)
    with engine.connect() as conn:
        return pd.read_sql(query, conn)

def print_forecast_metrics(df: pd.DataFrame) -> None:
    if df.empty:
        print(
            "No paired (forecast, actual +24h) rows available yet. "
            "Keep scheduler.py running for at least 24 hours so forecasts can be scored."
        )
        return

    print(f"\n=== 24-Hour CPCB AQI Forecast Validation (n = {len(df)} station-hours) ===")
    models = {
        "Physics Dispersion Formula": "physics_pred_aqi",
        "Baseline 1: Same as now (t)": "baseline_same_as_now_aqi",
        "Baseline 2: Same hour yesterday (t-24h)": "baseline_same_hour_yesterday_aqi",
    }

    summary_rows = []
    for label, col in models.items():
        valid = df[["actual_aqi_24h_later", col]].dropna()
        if valid.empty:
            continue
        err = valid[col] - valid["actual_aqi_24h_later"]
        mae = float(np.abs(err).mean())
        rmse = float(np.sqrt((err**2).mean()))
        summary_rows.append({"Model / Baseline": label, "Samples": len(valid), "MAE (AQI)": round(mae, 2), "RMSE (AQI)": round(rmse, 2)})

    summary_df = pd.DataFrame(summary_rows)
    print(summary_df.to_string(index=False))

    if len(summary_rows) >= 2:
        phys_mae = summary_rows[0]["MAE (AQI)"]
        best_base = min(summary_rows[1:], key=lambda r: r["MAE (AQI)"])
        diff = phys_mae - best_base["MAE (AQI)"]
        if diff > 0:
            print(
                f"\nResult: Physics formula MAE ({phys_mae}) trails '{best_base['Model / Baseline']}' "
                f"({best_base['MAE (AQI)']}) by +{diff:.2f} AQI points — triggers scheduled XGBoost retraining."
            )
        else:
            print(
                f"\nResult: Physics formula MAE ({phys_mae}) beats '{best_base['Model / Baseline']}' "
                f"({best_base['MAE (AQI)']}) by {abs(diff):.2f} AQI points."
            )


def evaluate_fire_attribution() -> None:
    """Compare observed PM2.5 on high upwind-fire-score hours vs. zero-fire hours."""
    query = text("""
        SELECT
            f.run_at,
            EXTRACT(MONTH FROM f.run_at) AS month_num,
            f.upwind_fire_score,
            f.current_pm25
        FROM forecasts_and_hotspots f
        WHERE f.current_pm25 IS NOT NULL;
    """)
    with engine.connect() as conn:
        df = pd.read_sql(query, conn)

    if df.empty:
        print("\nNo PM2.5 + fire-score records found yet.")
        return

    high_fire = df[df["upwind_fire_score"] >= 10.0]["current_pm25"]
    low_fire = df[df["upwind_fire_score"] == 0.0]["current_pm25"]

    print("\n=== Upwind Fire Attribution Check (PM2.5 µg/m³) ===")
    print(
        f"High Upwind Fire Score (>= 10): n={len(high_fire)}, "
        f"mean={high_fire.mean():.1f}, median={high_fire.median():.1f}"
        if not high_fire.empty
        else "High Upwind Fire Score (>= 10): n=0"
    )
    print(
        f"Zero Upwind Fire Score (== 0):  n={len(low_fire)}, "
        f"mean={low_fire.mean():.1f}, median={low_fire.median():.1f}"
        if not low_fire.empty
        else "Zero Upwind Fire Score (== 0):  n=0"
    )

    stubble_df = df[df["month_num"].isin([10, 11])]
    if not stubble_df.empty:
        oct_nov_high = stubble_df[stubble_df["upwind_fire_score"] >= 10.0]["current_pm25"]
        oct_nov_low = stubble_df[stubble_df["upwind_fire_score"] == 0.0]["current_pm25"]
        print(
            f"Oct–Nov Stubble Window — High Fire mean: {oct_nov_high.mean():.1f} (n={len(oct_nov_high)}) "
            f"vs. Zero Fire mean: {oct_nov_low.mean():.1f} (n={len(oct_nov_low)})"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate 24h AQI forecasts and upwind fire attribution.")
    parser.parse_args()
    started_at = datetime.now(timezone.utc)
    try:
        eval_df = evaluate_logged_forecasts()
        print_forecast_metrics(eval_df)
        evaluate_fire_attribution()
        log_pipeline_run("forecast_eval", "SUCCESS", len(eval_df), started_at)
    except Exception as exc:
        log_pipeline_run("forecast_eval", "FAILED", 0, started_at, str(exc))
        raise


if __name__ == "__main__":
    main()