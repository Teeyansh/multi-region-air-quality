-- Enable PostGIS spatial extension
CREATE EXTENSION IF NOT EXISTS postgis;

-- 1. Monitoring Stations (Delhi-NCR)
CREATE TABLE IF NOT EXISTS stations (
    station_id TEXT PRIMARY KEY,
    station_name TEXT NOT NULL,
    city TEXT,
    latitude DOUBLE PRECISION NOT NULL,
    longitude DOUBLE PRECISION NOT NULL,
    geom GEOGRAPHY(Point, 4326),
    is_active BOOLEAN DEFAULT TRUE
);

CREATE INDEX IF NOT EXISTS idx_stations_geom ON stations USING GIST (geom);

-- 2. Hourly Air Quality Readings (OpenAQ v3)
CREATE TABLE IF NOT EXISTS air_quality_readings (
    id BIGSERIAL PRIMARY KEY,
    station_id TEXT REFERENCES stations(station_id),
    recorded_at TIMESTAMPTZ NOT NULL,
    pm25 DOUBLE PRECISION,
    pm10 DOUBLE PRECISION,
    no2 DOUBLE PRECISION,
    so2 DOUBLE PRECISION,
    co DOUBLE PRECISION,
    o3 DOUBLE PRECISION,
    cpcb_aqi INTEGER,
    UNIQUE (station_id, recorded_at)
);

CREATE INDEX IF NOT EXISTS idx_aq_recorded_at ON air_quality_readings (recorded_at DESC);

-- 3. Weather Observations & Forecasts (Open-Meteo)
CREATE TABLE IF NOT EXISTS weather_observations (
    id BIGSERIAL PRIMARY KEY,
    station_id TEXT REFERENCES stations(station_id),
    recorded_at TIMESTAMPTZ NOT NULL,
    temp_c DOUBLE PRECISION,
    humidity_pct DOUBLE PRECISION,
    wind_speed_ms DOUBLE PRECISION,
    wind_direction_deg DOUBLE PRECISION,
    boundary_layer_height_m DOUBLE PRECISION,
    precipitation_mm DOUBLE PRECISION,
    UNIQUE (station_id, recorded_at)
);

CREATE INDEX IF NOT EXISTS idx_weather_recorded_at ON weather_observations (recorded_at DESC);

-- 4. Active Fire Detections (NASA FIRMS VIIRS)
CREATE TABLE IF NOT EXISTS fire_detections (
    id BIGSERIAL PRIMARY KEY,
    detected_at TIMESTAMPTZ NOT NULL,
    latitude DOUBLE PRECISION NOT NULL,
    longitude DOUBLE PRECISION NOT NULL,
    frp DOUBLE PRECISION,
    confidence TEXT,
    satellite TEXT,
    geom GEOGRAPHY(Point, 4326),
    UNIQUE (latitude, longitude, detected_at, satellite)
);

CREATE INDEX IF NOT EXISTS idx_fires_geom ON fire_detections USING GIST (geom);
CREATE INDEX IF NOT EXISTS idx_fires_detected_at ON fire_detections (detected_at DESC);

-- 5. Daily Satellite Metrics (Sentinel-5P)
CREATE TABLE IF NOT EXISTS satellite_metrics (
    id BIGSERIAL PRIMARY KEY,
    metric_date DATE NOT NULL UNIQUE,
    no2_column DOUBLE PRECISION,
    co_column DOUBLE PRECISION,
    so2_column DOUBLE PRECISION,
    aerosol_index DOUBLE PRECISION,
    is_composite_fallback BOOLEAN DEFAULT FALSE
);

-- 6. Model Forecasts & Hotspot Results
CREATE TABLE IF NOT EXISTS forecasts_and_hotspots (
    id BIGSERIAL PRIMARY KEY,
    station_id TEXT REFERENCES stations(station_id),
    run_at TIMESTAMPTZ NOT NULL,
    current_pm25 DOUBLE PRECISION,
    current_aqi INTEGER,
    predicted_pm25_24h DOUBLE PRECISION,
    predicted_aqi_24h INTEGER,
    cluster_id INTEGER,
    is_hotspot BOOLEAN DEFAULT FALSE,
    upwind_fire_score DOUBLE PRECISION DEFAULT 0,
    estimated_source_dir TEXT,
    UNIQUE (station_id, run_at)
);

CREATE INDEX IF NOT EXISTS idx_forecasts_run_at ON forecasts_and_hotspots (run_at DESC);

ALTER TABLE forecasts_and_hotspots
ADD COLUMN IF NOT EXISTS base_reading_at TIMESTAMPTZ;


-- 7. Pipeline Health & Execution Logs
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id BIGSERIAL PRIMARY KEY,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    rows_upserted INTEGER DEFAULT 0,
    error_message TEXT,
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ NOT NULL
);

-- 8. Create Watched Regions / Cities Table
CREATE TABLE IF NOT EXISTS monitored_regions (
    region_id SERIAL PRIMARY KEY,
    region_name TEXT NOT NULL UNIQUE,
    query_mode TEXT NOT NULL CHECK (query_mode IN ('bbox', 'radius')),
    bbox TEXT,                  -- format: "min_lon,min_lat,max_lon,max_lat"
    center_lat DOUBLE PRECISION,
    center_lon DOUBLE PRECISION,
    radius_m INTEGER DEFAULT 25000,
    is_active BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

-- 9. Link stations to a monitored region
ALTER TABLE stations
    ADD COLUMN IF NOT EXISTS region_id INTEGER REFERENCES monitored_regions(region_id);

CREATE INDEX IF NOT EXISTS idx_stations_region_id ON stations (region_id);