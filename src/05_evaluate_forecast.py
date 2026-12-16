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
    """Compare stored 24h PM2.5 forecasts against actual PM2.5 24h later and two persistence baselines."""
    query = text("""
        SELECT
            f.station_id,
            COALESCE(r.region_name, 'Unassigned') AS region_name,
            s.station_name,
            f.run_at AS forecast_issued_at,
            f.current_pm25 AS baseline_same_as_now_pm25,
            f.predicted_pm25_24h AS physics_pred_pm25,
            f.upwind_fire_score,
            actual.pm25 AS actual_pm25_24h_later,
            yest.pm25 AS baseline_same_hour_yesterday_pm25
        FROM forecasts_and_hotspots f
        JOIN stations s ON f.station_id = s.station_id
        LEFT JOIN monitored_regions r ON s.region_id = r.region_id
        -- Actual observation ~24 hours after forecast was issued
        JOIN LATERAL (
            SELECT pm25
            FROM air_quality_readings a
            WHERE a.station_id = f.station_id
              AND a.recorded_at BETWEEN f.run_at + INTERVAL '23 hours'
                                    AND f.run_at + INTERVAL '25 hours'
            ORDER BY ABS(EXTRACT(EPOCH FROM (a.recorded_at - (f.run_at + INTERVAL '24 hours'))))
            LIMIT 1
        ) actual ON TRUE
        -- "Same hour yesterday" baseline (~24 hours before forecast issuance)
        LEFT JOIN LATERAL (
            SELECT pm25
            FROM air_quality_readings y
            WHERE y.station_id = f.station_id
              AND y.recorded_at BETWEEN f.run_at - INTERVAL '25 hours'
                                    AND f.run_at - INTERVAL '23 hours'
            ORDER BY ABS(EXTRACT(EPOCH FROM (y.recorded_at - (f.run_at - INTERVAL '24 hours'))))
            LIMIT 1
        ) yest ON TRUE
        WHERE f.predicted_pm25_24h IS NOT NULL
          AND f.base_reading_at IS NOT NULL
          AND (f.run_at - f.base_reading_at) <= INTERVAL '6 hours'
          AND actual.pm25 IS NOT NULL;
    """)
    with engine.connect() as conn:
        return pd.read_sql(query, conn)


def print_forecast_metrics(df: pd.DataFrame) -> None:
    if df.empty:
        print(
            "No paired (fresh forecast, actual +24h PM2.5) rows available yet. "
            "Keep the pipeline running for at least 24 hours so forecasts can be scored."
        )
        return

    models = {
        "Physics Dispersion Formula": "physics_pred_pm25",
        "Baseline 1: Same as now (t)": "baseline_same_as_now_pm25",
        "Baseline 2: Same hour yesterday (t-24h)": "baseline_same_hour_yesterday_pm25",
    }
    required_cols = ["actual_pm25_24h_later", *models.values()]
    common = df.dropna(subset=required_cols).copy()

    if common.empty:
        print(
            "No rows have all three baselines (t, t-24h, and +24h actual) populated yet. "
            "Wait until new cities have 48+ hours of history."
        )
        return

    print(f"\n=== 24-Hour PM2.5 Forecast Validation (n = {len(common)} paired station-hours) ===")
    summary_rows = []
    for label, col in models.items():
        err = common[col] - common["actual_pm25_24h_later"]
        mae = float(np.abs(err).mean())
        rmse = float(np.sqrt((err**2).mean()))
        summary_rows.append(
            {
                "Model / Baseline": label,
                "Samples": len(common),
                "MAE (µg/m³)": round(mae, 2),
                "RMSE (µg/m³)": round(rmse, 2),
            }
        )

    summary_df = pd.DataFrame(summary_rows)
    print(summary_df.to_string(index=False))

    phys_row = next(
        (r for r in summary_rows if r["Model / Baseline"] == "Physics Dispersion Formula"),
        None,
    )
    baseline_rows = [r for r in summary_rows if r["Model / Baseline"] != "Physics Dispersion Formula"]
    if phys_row and baseline_rows:
        best_base = min(baseline_rows, key=lambda r: r["MAE (µg/m³)"])
        diff = phys_row["MAE (µg/m³)"] - best_base["MAE (µg/m³)"]
        if diff > 0:
            print(
                f"\nResult: Physics formula MAE ({phys_row['MAE (µg/m³)']} µg/m³) trails "
                f"'{best_base['Model / Baseline']}' ({best_base['MAE (µg/m³)']} µg/m³) "
                f"by +{diff:.2f} µg/m³ — flags model for retraining."
            )
        else:
            print(
                f"\nResult: Physics formula MAE ({phys_row['MAE (µg/m³)']} µg/m³) beats "
                f"'{best_base['Model / Baseline']}' ({best_base['MAE (µg/m³)']} µg/m³) "
                f"by {abs(diff):.2f} µg/m³."
            )

    if common["region_name"].nunique() > 1:
        print("\n=== Per-Region PM2.5 MAE Breakdown (µg/m³) ===")
        reg_rows = []
        for reg_name, grp in common.groupby("region_name"):
            reg_rows.append(
                {
                    "Region": reg_name,
                    "Station-Hours": len(grp),
                    "Physics MAE": round(float(np.abs(grp["physics_pred_pm25"] - grp["actual_pm25_24h_later"]).mean()), 2),
                    "Now (t) MAE": round(float(np.abs(grp["baseline_same_as_now_pm25"] - grp["actual_pm25_24h_later"]).mean()), 2),
                    "Yesterday (t-24h) MAE": round(float(np.abs(grp["baseline_same_hour_yesterday_pm25"] - grp["actual_pm25_24h_later"]).mean()), 2),
                }
            )
        print(pd.DataFrame(reg_rows).to_string(index=False))


def evaluate_fire_attribution() -> None:
    """Compare observed PM2.5 within the same region and month on high vs. zero upwind-fire hours."""
    query = text("""
        SELECT
            COALESCE(r.region_name, 'Unassigned') AS region_name,
            TO_CHAR(f.run_at AT TIME ZONE 'UTC', 'YYYY-MM') AS year_month,
            f.upwind_fire_score,
            f.current_pm25
        FROM forecasts_and_hotspots f
        JOIN stations s ON f.station_id = s.station_id
        LEFT JOIN monitored_regions r ON s.region_id = r.region_id
        WHERE f.current_pm25 IS NOT NULL
          AND f.upwind_fire_score IS NOT NULL;
    """)
    with engine.connect() as conn:
        df = pd.read_sql(query, conn)

    if df.empty:
        print("\nNo PM2.5 + valid fire-score records found yet.")
        return

    print("\n=== Within-Region & Same-Month Upwind Fire Check (PM2.5 µg/m³) ===")
    rows = []
    for (reg_name, ym), grp in df.groupby(["region_name", "year_month"]):
        high_fire = grp[grp["upwind_fire_score"] >= 10.0]["current_pm25"]
        zero_fire = grp[grp["upwind_fire_score"] == 0.0]["current_pm25"]
        if high_fire.empty or zero_fire.empty:
            continue
        rows.append(
            {
                "Region": reg_name,
                "Month": ym,
                "High Fire (n)": len(high_fire),
                "High Fire Mean": round(float(high_fire.mean()), 1),
                "Zero Fire (n)": len(zero_fire),
                "Zero Fire Mean": round(float(zero_fire.mean()), 1),
            }
        )

    if not rows:
        print("No region-month pairs have both high-fire (>= 10) and zero-fire hours yet.")
    else:
        print(pd.DataFrame(rows).to_string(index=False))
        print("Note: Elevated PM2.5 during high upwind-fire hours is consistent with upwind fire influence, not standalone causal proof.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate 24h PM2.5 forecasts and within-region upwind fire patterns.")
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