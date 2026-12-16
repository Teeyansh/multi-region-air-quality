import hmac
import importlib.util
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pydeck as pdk
import requests
import streamlit as st
from dotenv import load_dotenv
from sqlalchemy import text

# Load .env before importing src/ modules so API keys and DATABASE_URL are available immediately
load_dotenv()

# Ensure src/ modules can be imported cleanly without colliding with the root db/ SQL folder
ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

_db_spec = importlib.util.spec_from_file_location("src_db", SRC_DIR / "db.py")
assert _db_spec is not None and _db_spec.loader is not None
_src_db = importlib.util.module_from_spec(_db_spec)
_db_spec.loader.exec_module(_src_db)
engine = _src_db.engine

_utils_spec = importlib.util.spec_from_file_location("src_utils", SRC_DIR / "utils.py")
assert _utils_spec is not None and _utils_spec.loader is not None
_src_utils = importlib.util.module_from_spec(_utils_spec)
_utils_spec.loader.exec_module(_src_utils)
CPCB_BREAKPOINTS = _src_utils.CPCB_BREAKPOINTS
aqi_category = _src_utils.aqi_category
compute_sub_index = _src_utils.compute_sub_index

fetch_openaq_fn = importlib.import_module("01_fetch_openaq").fetch_and_store_openaq
fetch_weather_fn = importlib.import_module("02_fetch_weather").fetch_and_store_weather
fetch_firms_fn = importlib.import_module("03_fetch_firms").fetch_and_store_firms
run_analysis_fn = importlib.import_module("04_run_analysis").run_spatial_and_forecast_analysis

st.set_page_config(
    page_title="Multi-Region Live Air Quality & Hotspot Intelligence",
    page_icon="🌫️",
    layout="wide",
)


def get_secret_or_env(key: str) -> str | None:
    """Read from .env / environment first, falling back to st.secrets on Streamlit Cloud."""
    val = os.getenv(key)
    if val:
        return val
    try:
        return st.secrets.get(key)
    except Exception:
        return None


OPENAQ_API_KEY = get_secret_or_env("OPENAQ_API_KEY")
OPENAQ_BASE_URL = "https://api.openaq.org/v3"
MAX_ACTIVE_REGIONS = 10


@st.cache_data(ttl=60)
def run_query_1m(sql: str, params: dict[str, Any] | None = None) -> pd.DataFrame:
    with engine.connect() as db_conn:
        return pd.read_sql(text(sql), db_conn, params=params)


@st.cache_data(ttl=300)
def run_query_5m(sql: str, params: dict[str, Any] | None = None) -> pd.DataFrame:
    with engine.connect() as db_conn:
        return pd.read_sql(text(sql), db_conn, params=params)


def geocode_city(city_name: str, india_only: bool = True) -> dict[str, Any] | None:
    geo_resp = requests.get(
        "https://geocoding-api.open-meteo.com/v1/search",
        params={"name": city_name, "count": 5, "language": "en", "format": "json"},
        timeout=15,
    )
    geo_resp.raise_for_status()
    results = geo_resp.json().get("results") or []
    if india_only:
        results = [r for r in results if r.get("country_code") == "IN"]
    return results[0] if results else None


def add_city_to_watchlist(city_name: str, india_only: bool = True, is_admin: bool = False) -> tuple[bool, str]:
    """Geocode a city, insert into monitored_regions, and ingest its initial live data."""
    with engine.connect() as db_conn:
        active_count = db_conn.execute(
            text("SELECT COUNT(*) FROM monitored_regions WHERE is_active = TRUE;")
        ).scalar() or 0
        if active_count >= MAX_ACTIVE_REGIONS and not is_admin:
            return False, f"Watchlist limit reached ({MAX_ACTIVE_REGIONS} active cities)."

    place = geocode_city(city_name, india_only=india_only)
    if not place:
        scope = "in India" if india_only else "globally"
        return False, f"Could not find '{city_name}' {scope}."

    display_name = place["name"]
    lat = float(place["latitude"])
    lon = float(place["longitude"])
    approx_bbox = f"{lon - 0.23:.2f},{lat - 0.23:.2f},{lon + 0.23:.2f},{lat + 0.23:.2f}"

    with engine.begin() as db_conn:
        # Block near-duplicate regions within ~25 km (e.g., "Delhi" when "Delhi-NCR" exists)
        existing = db_conn.execute(
            text("""
                SELECT region_name FROM monitored_regions
                WHERE ABS(center_lat - :lat) < 0.25 AND ABS(center_lon - :lon) < 0.25
                LIMIT 1;
            """),
            {"lat": lat, "lon": lon},
        ).fetchone()
        if existing and existing[0].lower() != display_name.lower():
            return False, f"'{display_name}' overlaps with existing watchlist region '{existing[0]}'."

        conflict_clause = (
            "bbox = EXCLUDED.bbox, center_lat = EXCLUDED.center_lat, center_lon = EXCLUDED.center_lon, is_active = TRUE"
            if is_admin
            else "bbox = EXCLUDED.bbox, center_lat = EXCLUDED.center_lat, center_lon = EXCLUDED.center_lon"
        )
        row = db_conn.execute(
            text(f"""
                INSERT INTO monitored_regions (
                    region_name, query_mode, bbox, center_lat, center_lon, radius_m, is_active
                )
                VALUES (:name, 'radius', :bbox, :lat, :lon, 25000, TRUE)
                ON CONFLICT (region_name) DO UPDATE SET
                    {conflict_clause}
                RETURNING region_id, (xmax = 0) AS is_new, is_active;
            """),
            {"name": display_name, "bbox": approx_bbox, "lat": lat, "lon": lon},
        ).fetchone()
        new_region_id, is_new, is_active = int(row[0]), bool(row[1]), bool(row[2])

    if not is_active:
        return False, f"'{display_name}' is currently paused on the watchlist."

    try:
        readings_saved = fetch_openaq_fn(region_id=new_region_id)
    except Exception:
        if is_new:
            with engine.begin() as db_conn:
                db_conn.execute(
                    text("DELETE FROM monitored_regions WHERE region_id = :rid;"),
                    {"rid": new_region_id},
                )
        raise

    if readings_saved == 0:
        if is_new:
            with engine.begin() as db_conn:
                db_conn.execute(
                    text("DELETE FROM monitored_regions WHERE region_id = :rid;"),
                    {"rid": new_region_id},
                )
        return False, f"No active OpenAQ monitors within 25 km of '{display_name}', so it wasn't added."

    fetch_weather_fn(region_id=new_region_id)
    fetch_firms_fn(region_id=new_region_id)
    run_analysis_fn(region_id=new_region_id)
    return True, f"Added '{display_name}' and ingested {readings_saved} live station reading(s)!"


def toggle_region_active(region_id: int, new_state: bool) -> None:
    with engine.begin() as db_conn:
        db_conn.execute(
            text("UPDATE monitored_regions SET is_active = :state WHERE region_id = :rid;"),
            {"state": new_state, "rid": region_id},
        )


def delete_region(region_id: int) -> None:
    with engine.begin() as db_conn:
        db_conn.execute(
            text("DELETE FROM forecasts_and_hotspots WHERE station_id IN (SELECT station_id FROM stations WHERE region_id = :rid);"),
            {"rid": region_id},
        )
        db_conn.execute(
            text("DELETE FROM air_quality_readings WHERE station_id IN (SELECT station_id FROM stations WHERE region_id = :rid);"),
            {"rid": region_id},
        )
        db_conn.execute(
            text("DELETE FROM weather_observations WHERE station_id IN (SELECT station_id FROM stations WHERE region_id = :rid);"),
            {"rid": region_id},
        )
        db_conn.execute(
            text("DELETE FROM stations WHERE region_id = :rid;"),
            {"rid": region_id},
        )
        db_conn.execute(
            text("DELETE FROM monitored_regions WHERE region_id = :rid;"),
            {"rid": region_id},
        )


@st.cache_data(ttl=300)
def lookup_city_one_off(city_name: str, india_only: bool = True) -> tuple[dict[str, Any] | None, pd.DataFrame]:
    """Quick one-off lookup for any city without saving it to the hourly watchlist."""
    city_info = geocode_city(city_name, india_only=india_only)
    if not city_info:
        return None, pd.DataFrame()

    lat, lon = float(city_info["latitude"]), float(city_info["longitude"])

    try:
        w_resp = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,relative_humidity_2m,wind_speed_10m,wind_direction_10m",
                "wind_speed_unit": "ms",
            },
            timeout=15,
        )
        w_resp.raise_for_status()
        city_info["weather"] = w_resp.json().get("current") or {}
    except requests.RequestException:
        city_info["weather"] = {}

    if not OPENAQ_API_KEY:
        return city_info, pd.DataFrame()

    headers = {"X-API-Key": OPENAQ_API_KEY}
    loc_resp = requests.get(
        f"{OPENAQ_BASE_URL}/locations",
        headers=headers,
        params={"coordinates": f"{lat:.4f},{lon:.4f}", "radius": 25000, "limit": 15},
        timeout=20,
    )
    loc_resp.raise_for_status()
    locations = loc_resp.json().get("results") or []

    cutoff = datetime.now(timezone.utc) - timedelta(hours=48)
    rows: list[dict[str, Any]] = []

    for loc in locations[:8]:
        dt_last = (loc.get("datetimeLast") or {}).get("utc")
        if not dt_last:
            continue
        last_dt = datetime.fromisoformat(dt_last.replace("Z", "+00:00"))
        if last_dt < cutoff:
            continue

        sensor_map = {}
        for s in loc.get("sensors", []):
            p = (s.get("parameter") or {}).get("name", "").lower()
            u = (s.get("parameter") or {}).get("units", "").lower()
            if p in CPCB_BREAKPOINTS:
                sensor_map[int(s["id"])] = (p, u)

        latest_resp = requests.get(
            f"{OPENAQ_BASE_URL}/locations/{loc['id']}/latest",
            headers=headers,
            timeout=15,
        )
        if latest_resp.status_code != 200:
            continue

        vals: dict[str, float | None] = {"pm25": None, "pm10": None, "no2": None, "so2": None, "co": None, "o3": None}
        for item in latest_resp.json().get("results") or []:
            sid = int(item.get("sensorsId", -1))
            val = item.get("value")
            if sid in sensor_map and val is not None and val >= 0:
                p_name, units = sensor_map[sid]
                v_float = float(val)
                if p_name == "co" and ("µg" in units or "ug" in units):
                    v_float = round(v_float / 1000.0, 3)
                vals[p_name] = v_float

        sub_scores = [idx for p, v in vals.items() if (idx := compute_sub_index(p, v)) is not None]
        aqi = max(sub_scores) if sub_scores else None
        rows.append(
            {
                "Station": loc.get("name"),
                "Last Updated (UTC)": last_dt.strftime("%Y-%m-%d %H:%M"),
                "Instantaneous AQI": aqi,
                "Category": aqi_category(aqi),
                "PM2.5 (µg/m³)": vals["pm25"],
                "PM10 (µg/m³)": vals["pm10"],
                "NO₂ (µg/m³)": vals["no2"],
            }
        )

    out_df = pd.DataFrame(rows)
    if not out_df.empty:
        out_df = out_df.sort_values(by="Instantaneous AQI", ascending=False, na_position="last")
    return city_info, out_df


# --- Load Watchlist Regions ---
regions_df = run_query_1m(
    """
    SELECT region_id, region_name, query_mode, bbox, center_lat, center_lon, radius_m, is_active
    FROM monitored_regions
    ORDER BY region_id ASC;
    """
)

# ==============================================================================
# SIDEBAR: Multi-Region Watchlist Manager
# ==============================================================================
with st.sidebar:
    st.header("Monitored Watchlist")
    st.caption("Cities here are tracked automatically every hour.")

    admin_secret = get_secret_or_env("ADMIN_PASSWORD") or ""
    entered_pw = st.text_input("Admin password (for pause/delete)", type="password")
    is_admin = bool(admin_secret) and hmac.compare_digest(entered_pw.encode(), admin_secret.encode())

    active_count = int(regions_df["is_active"].sum()) if not regions_df.empty else 0
    add_submitted = False
    new_city = ""
    india_scope = True

    if active_count >= MAX_ACTIVE_REGIONS and not is_admin:
        st.info(
            f"Watchlist limit reached ({MAX_ACTIVE_REGIONS} cities). "
            "Use 'Quick One-Off City Lookup' to check any city live."
        )
    else:
        with st.form("add_city_form", clear_on_submit=True):
            new_city = st.text_input("Add city to watchlist", placeholder="e.g., Mumbai, Bengaluru, Jaipur")
            india_scope = st.checkbox("Restrict search to India", value=True)
            add_submitted = st.form_submit_button("Add & Fetch Live Data", use_container_width=True)

    if add_submitted and new_city.strip():
        with st.spinner(f"Adding {new_city.strip()} & pulling live API data..."):
            try:
                ok, msg = add_city_to_watchlist(new_city.strip(), india_only=india_scope, is_admin=is_admin)
                st.cache_data.clear()
                if ok:
                    st.success(msg)
                    st.rerun()
                else:
                    st.error(msg)
            except Exception as exc:
                st.error(f"Failed to add city: {exc}")

    st.divider()
    st.subheader("Active & Paused Regions")
    if regions_df.empty:
        st.info("No regions in watchlist.")
    else:
        for reg in regions_df.itertuples(index=False):
            status_badge = "🟢" if reg.is_active else "⏸️"
            if is_admin:
                c_name, c_toggle, c_del = st.columns([3, 1.3, 1])
                c_name.markdown(f"{status_badge} **{reg.region_name}**")

                btn_label = "Pause" if reg.is_active else "Resume"
                if c_toggle.button(btn_label, key=f"tog_{reg.region_id}", use_container_width=True):
                    toggle_region_active(int(reg.region_id), not bool(reg.is_active))
                    st.cache_data.clear()
                    st.rerun()

                if reg.region_name != "Delhi-NCR":
                    if c_del.button("🗑️", key=f"del_{reg.region_id}", help="Delete region & its station data"):
                        delete_region(int(reg.region_id))
                        st.cache_data.clear()
                        st.rerun()
            else:
                state_text = "Active" if reg.is_active else "Paused"
                st.markdown(f"{status_badge} **{reg.region_name}** · _{state_text}_")

# --- Main Header & Region Switcher ---
col_title, col_reg_sel, col_refresh = st.columns([3.5, 1.8, 1])
with col_title:
    st.title("Live Air Quality & Hotspot Intelligence")
    st.caption("Multi-Region PostgreSQL + PostGIS Platform (OpenAQ v3 · Open-Meteo · NASA FIRMS)")

region_options = ["All Watched Regions"] + regions_df["region_name"].tolist()
with col_reg_sel:
    selected_region = st.selectbox("View Region", region_options, index=0)

with col_refresh:
    st.write("")
    st.write("")
    if st.button("Refresh View", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

# --- Load Latest Readings & Recent Forecasts (<= 3h old) ---
latest_df = run_query_5m(
    """
    SELECT
        s.station_id,
        s.region_id,
        COALESCE(r.region_name, 'Unassigned') AS region_name,
        s.station_name,
        s.city,
        s.latitude,
        s.longitude,
        f.run_at,
        lr.recorded_at AS reading_time,
        lr.pm25 AS current_pm25,
        lr.cpcb_aqi AS current_aqi,
        f.predicted_pm25_24h,
        f.predicted_aqi_24h,
        f.cluster_id,
        COALESCE(f.is_hotspot, FALSE) AS is_hotspot,
        f.upwind_fire_score,
        f.estimated_source_dir
    FROM stations s
    LEFT JOIN monitored_regions r ON s.region_id = r.region_id
    LEFT JOIN LATERAL (
        SELECT
            run_at,
            predicted_pm25_24h,
            predicted_aqi_24h,
            cluster_id,
            is_hotspot,
            upwind_fire_score,
            estimated_source_dir
        FROM forecasts_and_hotspots f
        WHERE f.station_id = s.station_id
          AND f.run_at >= NOW() - INTERVAL '3 hours'
        ORDER BY run_at DESC
        LIMIT 1
    ) f ON TRUE
    LEFT JOIN LATERAL (
        SELECT recorded_at, pm25, cpcb_aqi
        FROM air_quality_readings a
        WHERE a.station_id = s.station_id
        ORDER BY recorded_at DESC
        LIMIT 1
    ) lr ON TRUE
    WHERE s.is_active = TRUE
    ORDER BY s.station_id;
    """
)

fires_df = run_query_5m(
    """
    SELECT detected_at, latitude, longitude, frp, confidence, satellite
    FROM fire_detections
    WHERE detected_at >= NOW() - INTERVAL '24 hours'
    ORDER BY frp DESC NULLS LAST;
    """
)

health_df = run_query_1m(
    """
    SELECT DISTINCT ON (source)
        source,
        status,
        rows_upserted,
        error_message,
        finished_at
    FROM pipeline_runs
    ORDER BY source, finished_at DESC;
    """
)

# Filter stations & fires to selected region
if selected_region != "All Watched Regions":
    view_df = latest_df[latest_df["region_name"] == selected_region].copy() if not latest_df.empty else latest_df.copy()
    if not view_df.empty:
        clat = float(view_df["latitude"].mean())
        clon = float(view_df["longitude"].mean())
        fires_view = fires_df[
            fires_df["latitude"].between(clat - 4.0, clat + 4.0)
            & fires_df["longitude"].between(clon - 4.0, clon + 4.0)
            ]
    else:
        fires_view = fires_df.iloc[0:0]
else:
    view_df = latest_df.copy()
    fires_view = fires_df

tab1, tab2, tab3, tab4 = st.tabs(
    [
        "Live Hotspots & 24h Forecast",
        "Station & Weather Trends",
        "Quick One-Off City Lookup",
        "Pipeline Health",
    ]
)

# ==============================================================================
# TAB 1: Live Hotspots & 24h Forecast
# ==============================================================================
with tab1:
    if view_df.empty:
        st.warning(
            f"No active station readings available for '{selected_region}' right now. "
            "Try another region or add a city with active OpenAQ v3 monitors in the sidebar."
        )
    else:
        now_utc = pd.Timestamp.now(tz="UTC")
        reading_ts = pd.to_datetime(view_df["reading_time"], utc=True)
        view_df["age_hours"] = (now_utc - reading_ts).dt.total_seconds() / 3600.0
        view_df["is_fresh"] = view_df["age_hours"].notna() & (view_df["age_hours"] <= 6.0)

        view_df = view_df.sort_values(
            by=["is_fresh", "current_aqi"], ascending=[False, False], na_position="last"
        )
        view_df["Category"] = view_df["current_aqi"].apply(aqi_category)
        view_df["current_pm25_aqi"] = view_df["current_pm25"].apply(
            lambda x: compute_sub_index("pm25", float(x)) if pd.notna(x) else None
        )
        view_df["24h Change"] = view_df["predicted_aqi_24h"] - view_df["current_pm25_aqi"]
        view_df["Last Reading"] = view_df["age_hours"].apply(
            lambda h: "N/A"
            if pd.isna(h)
            else (f"{int(h * 60)}m ago" if h < 1 else (f"{h:.1f}h ago" if h <= 6 else f"{h:.1f}h ago (stale)"))
        )

        fresh_df = view_df[view_df["is_fresh"]].copy()
        st.caption(f"{len(fresh_df)} of {len(view_df)} stations reported in the last 6 h")

        m1, m2, m3, m4 = st.columns(4)
        if fresh_df.empty:
            m1.metric("Peak Instantaneous AQI", "No station reported in the last 6 h", selected_region)
            m2.metric("Active Hotspots", f"0 / {len(view_df)} stations", "Requires readings ≤ 6h old")
            m3.metric("Mean PM2.5 AQI → 24h Forecast", "N/A", "No fresh readings")
        else:
            worst_row = fresh_df.iloc[0]
            hotspot_count = int(fresh_df["is_hotspot"].sum())
            curr_pm25_aqi_mean = fresh_df["current_pm25_aqi"].mean()
            pred_aqi_mean = fresh_df["predicted_aqi_24h"].mean()

            peak_val = (
                f"{int(worst_row['current_aqi'])} ({aqi_category(worst_row['current_aqi'])})"
                if pd.notna(worst_row["current_aqi"])
                else "N/A"
            )
            if pd.notna(curr_pm25_aqi_mean) and pd.notna(pred_aqi_mean):
                avg_curr = round(curr_pm25_aqi_mean)
                avg_pred = round(pred_aqi_mean)
                forecast_val = f"{avg_curr} → {avg_pred}"
                forecast_delta = f"{avg_pred - avg_curr:+d} PM2.5 AQI pts"
            elif pd.notna(curr_pm25_aqi_mean):
                forecast_val = f"{round(curr_pm25_aqi_mean)} → Pending"
                forecast_delta = "Forecast pending"
            else:
                forecast_val = "N/A"
                forecast_delta = "Forecast pending"

            m1.metric(
                "Peak Instantaneous AQI",
                peak_val,
                f"{worst_row['station_name']} ({worst_row['region_name']})",
                delta_color="inverse",
            )
            m2.metric(
                "Active Hotspots",
                f"{hotspot_count} / {len(fresh_df)} fresh stations",
                "Per-Region Top Cluster (AQI ≥ 150) or ≥ 300",
            )
            m3.metric(
                "Mean PM2.5 AQI → 24h Forecast",
                forecast_val,
                forecast_delta,
                delta_color="inverse",
            )

        m4.metric(
            "Regional Fires (Last 24h)",
            f"{len(fires_view)} detections",
            "VIIRS 375m Upwind Zones",
        )
        st.caption(
            "Note: Instantaneous AQI reflects the maximum CPCB sub-index from the latest hourly readings; "
            "24h forecasts predict PM2.5 (µg/m³) converted to its CPCB PM2.5 sub-index. Stale stations (> 6h) "
            "are greyed out on the map and excluded from hotspot clustering and forecasts."
        )

        if len(fresh_df) == 1:
            st.info(
                f"Only 1 fresh monitor reported in '{selected_region}' in the last 6 hours, "
                "so multi-station hotspot clustering is skipped."
            )

        st.subheader(f"Spatial Hotspot & Upwind Fire Map — {selected_region}")
        show_fires = st.checkbox("Overlay NASA FIRMS active fire detections (orange dots)", value=True)

        map_stations = view_df.copy()

        def station_marker_color(r: pd.Series) -> list[int]:
            if not r["is_fresh"]:
                return [148, 163, 184, 150]  # Grey for stale stations (> 6h)
            if r["is_hotspot"]:
                return [220, 38, 38, 210]  # Red for active hotspots
            return [37, 99, 235, 190]  # Blue for fresh non-hotspot stations

        map_stations["color"] = map_stations.apply(station_marker_color, axis=1)
        map_stations["radius"] = map_stations["current_aqi"].fillna(100).clip(80, 450) * 4
        map_stations["tooltip_aqi"] = map_stations.apply(
            lambda r: f"{int(r['current_aqi'])} ({r['Last Reading']})" if pd.notna(r["current_aqi"]) else "N/A",
            axis=1,
        )
        map_stations["tooltip_source"] = map_stations["estimated_source_dir"].fillna("Forecast pending / stale")

        layers = [
            pdk.Layer(
                "ScatterplotLayer",
                data=map_stations,
                get_position="[longitude, latitude]",
                get_fill_color="color",
                get_radius="radius",
                pickable=True,
            )
        ]

        if show_fires and not fires_view.empty:
            map_fires = fires_view.copy()
            map_fires["station_name"] = "NASA FIRMS Fire (" + map_fires["satellite"].fillna("VIIRS") + ")"
            map_fires["tooltip_aqi"] = map_fires["frp"].round(1).fillna(0).astype(str) + " MW"
            map_fires["tooltip_source"] = "FRP (MW): " + map_fires["frp"].fillna(0).astype(str)
            layers.append(
                pdk.Layer(
                    "ScatterplotLayer",
                    data=map_fires,
                    get_position="[longitude, latitude]",
                    get_fill_color=[249, 115, 22, 180],
                    get_radius=2500,
                    pickable=True,
                )
            )

        center_lat = float(view_df["latitude"].mean())
        center_lon = float(view_df["longitude"].mean())
        if selected_region == "All Watched Regions" and view_df["region_name"].nunique() > 1:
            zoom_level = 4.8
        else:
            zoom_level = 8.6 if not show_fires else 6.5

        view_state = pdk.ViewState(
            latitude=center_lat,
            longitude=center_lon,
            zoom=zoom_level,
            pitch=0,
        )

        st.pydeck_chart(
            pdk.Deck(
                layers=layers,
                initial_view_state=view_state,
                tooltip={
                    "text": "{station_name}\nInst. AQI / FRP: {tooltip_aqi}\nSource: {tooltip_source}"
                },
            )
        )

        st.subheader("Station Rankings & 24-Hour Predictions")
        only_hotspots = st.checkbox("Show only flagged hotspot stations", value=False)
        table_df = view_df[view_df["is_hotspot"] & view_df["is_fresh"]] if only_hotspots else view_df

        display_cols = {
            "region_name": "Region",
            "station_name": "Station",
            "Last Reading": "Last Reading",
            "current_pm25": "PM2.5 (µg/m³)",
            "current_aqi": "Instantaneous AQI",
            "Category": "Category",
            "predicted_aqi_24h": "24h Forecast AQI (PM2.5-based)",
            "24h Change": "24h PM2.5 AQI Delta",
            "upwind_fire_score": "Upwind Fire Score",
            "estimated_source_dir": "Dominant Wind & Source",
        }
        st.dataframe(
            table_df[list(display_cols.keys())].rename(columns=display_cols),
            use_container_width=True,
            hide_index=True,
        )

# ==============================================================================
# TAB 2: Station & Weather Trends
# ==============================================================================
with tab2:
    if view_df.empty:
        st.info("No station data available for the selected region.")
    else:
        station_names = view_df["station_name"].tolist()
        selected_name = st.selectbox("Select a Monitoring Station", station_names)
        selected_id = view_df.loc[view_df["station_name"] == selected_name, "station_id"].iloc[0]

        aq_hist = run_query_5m(
            """
            SELECT recorded_at, pm25, pm10, no2, cpcb_aqi
            FROM air_quality_readings
            WHERE station_id = :sid
              AND recorded_at >= NOW() - INTERVAL '7 days'
            ORDER BY recorded_at ASC;
            """,
            params={"sid": selected_id},
        )

        weather_hist = run_query_5m(
            """
            SELECT recorded_at, temp_c, wind_speed_ms, wind_direction_deg, boundary_layer_height_m
            FROM weather_observations
            WHERE station_id = :sid
              AND recorded_at >= NOW() - INTERVAL '24 hours'
              AND recorded_at <= NOW() + INTERVAL '24 hours'
            ORDER BY recorded_at ASC;
            """,
            params={"sid": selected_id},
        )

        c1, c2 = st.columns(2)
        with c1:
            st.markdown("**Recorded Pollutant Concentrations (µg/m³ — Last 7 Days)**")
            if aq_hist.empty:
                st.info("No historical readings stored for this station yet.")
            else:
                st.line_chart(aq_hist.set_index("recorded_at")[["pm25", "pm10", "no2"]])

        with c2:
            st.markdown("**Boundary Layer Height (m) — Past 24h & Next 24h**")
            if weather_hist.empty:
                st.info("No weather observations stored for this station yet.")
            else:
                st.line_chart(weather_hist.set_index("recorded_at")[["boundary_layer_height_m"]])

        if not weather_hist.empty:
            st.markdown("**Wind Speed (m/s) & Temperature (°C)**")
            st.line_chart(weather_hist.set_index("recorded_at")[["wind_speed_ms", "temp_c"]])

# ==============================================================================
# TAB 3: Quick One-Off City Lookup (Does Not Save to Watchlist)
# ==============================================================================
with tab3:
    st.subheader("One-Off Live Check for Any City")
    st.write(
        "Check live OpenAQ v3 monitors and weather for any city without adding it to your "
        "persistent PostgreSQL watchlist."
    )

    col_in, col_scope, col_btn = st.columns([3.5, 1.3, 1.2])
    with col_in:
        city_query = st.text_input("Enter city name", value="Jaipur")
    with col_scope:
        st.write("")
        st.write("")
        one_off_india = st.checkbox("India only", value=True, key="one_off_india")
    with col_btn:
        st.write("")
        st.write("")
        search_clicked = st.button("Check Live AQI", use_container_width=True)

    if search_clicked and city_query.strip():
        with st.spinner(f"Fetching live stations and weather near {city_query.strip()}..."):
            try:
                city_meta, city_stations_df = lookup_city_one_off(city_query.strip(), india_only=one_off_india)
                if not city_meta:
                    st.error(f"Could not find '{city_query}'.")
                else:
                    w = city_meta.get("weather") or {}
                    st.success(
                        f"**{city_meta['name']}, {city_meta.get('country', '')}** "
                        f"({city_meta['latitude']:.2f}°, {city_meta['longitude']:.2f}°) — "
                        f"Temp: **{w.get('temperature_2m', 'N/A')}°C**, "
                        f"Humidity: **{w.get('relative_humidity_2m', 'N/A')}%**, "
                        f"Wind: **{w.get('wind_speed_10m', 'N/A')} m/s** at **{w.get('wind_direction_10m', 'N/A')}°**"
                    )
                    if city_stations_df.empty:
                        st.info("No active OpenAQ v3 monitors reported within 25 km in the last 48 hours.")
                    else:
                        st.dataframe(city_stations_df, use_container_width=True, hide_index=True)
            except Exception as err:
                st.error(f"Live lookup failed: {err}")

# ==============================================================================
# TAB 4: Pipeline Health & Watchlist Summary
# ==============================================================================
with tab4:
    st.subheader("Automated Ingestion & Analysis Audit Log")
    if health_df.empty:
        st.info("No pipeline runs logged yet.")
    else:
        st.dataframe(health_df, use_container_width=True, hide_index=True)

    st.subheader("Configured Watchlist Regions in PostgreSQL")
    st.dataframe(regions_df, use_container_width=True, hide_index=True)