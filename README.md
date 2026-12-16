# Multi-Region Live Air Quality & Hotspot Intelligence

An automated, multi-region air quality ingestion, spatial hotspot clustering, and 24-hour PM2.5/AQI forecasting platform built on **PostgreSQL + PostGIS**, **OpenAQ v3**, **Open-Meteo**, **NASA FIRMS (VIIRS)**, and **Streamlit**.

**Live Dashboard:** [multi-region-air-quality.streamlit.app](https://multi-region-air-quality-jsaczytndtmbojrqtvyrty.streamlit.app)

---

## Architecture & Data Flow

```text
┌──────────────────────┐   ┌──────────────────────┐   ┌──────────────────────┐
│     OpenAQ v3 API    │   │   Open-Meteo API     │   │  NASA FIRMS (VIIRS)  │
│  Hourly Pollutants   │   │  Wind, BLH, Precip   │   │ 375m Active Fires    │
└──────────┬───────────┘   └──────────┬───────────┘   └──────────┬───────────┘
           │                          │                          │
           └──────────────────────────┼──────────────────────────┘
                                      ▼
                     ┌─────────────────────────────────┐
                     │   Python ETL & Spatial Engine   │
                     │  (GitHub Actions + On-Demand)   │
                     └────────────────┬────────────────┘
                                      │
                                      ▼
                     ┌─────────────────────────────────┐
                     │   Neon PostgreSQL + PostGIS     │
                     │  • monitored_regions            │
                     │  • stations & air_quality_...   │
                     │  • weather_observations         │
                     │  • fire_detections (GEOGRAPHY)  │
                     │  • forecasts_and_hotspots       │
                     │  • pipeline_runs (audit log)    │
                     └────────────────┬────────────────┘
                                      │
                                      ▼
                     ┌─────────────────────────────────┐
                     │       Streamlit Dashboard       │
                     │  • Live Hotspots & Fire Map     │
                     │  • Station & Weather Trends     │
                     │  • One-Off Global City Lookup   │
                     │  • Pipeline Health & Audit Log  │
                     └─────────────────────────────────┘
```

### How the Dashboard & Pipeline Interact
* **Scheduled Full-Watchlist Runs:** `.github/workflows/pipeline.yml` runs hourly (`cron: 0 * * * *`, subject to standard GitHub Actions queue latency) and supports manual `workflow_dispatch` triggers with `concurrency` protection so runs do not overlap.
* **On-Demand Single-Region Ingestion:** `app/dashboard.py` reads from Neon PostgreSQL with TTL-cached queries (`60s` for audit/watchlist tables, `300s` for maps/charts) and imports the `src/` pipeline modules directly. When a visitor adds a new city to the watchlist (up to 10 active regions), the app geocodes the city, fetches its OpenAQ v3 stations, and runs weather, FIRMS, and spatial analysis scoped strictly to `--region-id` so additions complete in seconds without reprocessing existing regions.
* **Access Controls:** Anyone can explore watched regions, run unlimited one-off global city checks without writing to the database, or add new cities up to the active watchlist cap. Pausing or deleting regions requires `ADMIN_PASSWORD`.

---

## Methodology & Known Limitations

### 1. Ingestion Lookback vs. 6-Hour Freshness Cutoff
* **Backfilling Delayed Feeds:** State pollution control boards frequently publish to OpenAQ v3 several hours late. `01_fetch_openaq.py` uses a rolling lookback window with idempotent `INSERT ... ON CONFLICT DO UPDATE` upserts to backfill late readings without duplicates.
* **Strict 6-Hour Cutoff for Analysis & Scoring:** To prevent stale readings (18–36+ hours old) from distorting current conditions or 24-hour forecast benchmarks, `04_run_analysis.py` only clusters and forecasts stations whose latest reading is **$\le 6$ hours old** (`NOW() - INTERVAL '6 hours'`). Each forecast stores its exact source timestamp in `base_reading_at`, and `05_evaluate_forecast.py` only scores pairs where `run_at - base_reading_at <= 6 hours`. Older stations still appear on the dashboard via `LEFT JOIN LATERAL` with an explicit age label (`stale`) and `Forecast pending`.

### 2. Upwind Fire Attribution (PostGIS + VIIRS)
* `03_fetch_firms.py` queries NASA FIRMS Near Real-Time VIIRS feeds (`VIIRS_NOAA20_NRT`, `VIIRS_NOAA21_NRT`) across a dynamic `±4.0°` (~400 km) bounding box around each active region.
* Using PostGIS `ST_DWithin` (400 km radius) and `ST_Azimuth`, `04_run_analysis.py` computes a wind-aligned **Upwind Fire Score** for each station by summing $\frac{\text{FRP} \times \cos(\Delta\theta)}{\max(\text{distance\_km}, 5.0)}$ over all fires within a **$\pm 60^\circ$ upwind cone** of the station's current wind vector. If wind direction is unavailable, `upwind_fire_score` is stored as `NULL` rather than `0`.

### 3. Per-Region K-Means Hotspot Detection
* Within each active region, `assign_region_clusters()` standardizes the latest multi-pollutant vector (`PM2.5`, `PM10`, `NO2`, `SO2`, `CO`, `O3`) using `StandardScaler` and partitions stations into $k = \min(3, n_{\text{stations}})$ clusters via `KMeans`.
* Clusters are ranked from cleanest (`0`) to most polluted (`k - 1`) by mean CPCB AQI. Stations in the highest-pollution cluster with `AQI >= 150`—or any station with `AQI >= 300`—are flagged as active hotspots. Regions with only 1 active station skip multi-station clustering.

### 4. Physics-Guided 24-Hour PM2.5 & AQI Forecast
* **No Synthetic Weather Fallbacks:** If current or `+24h` wind speed or boundary-layer height (BLH) is missing from Open-Meteo, the forecast is skipped (`NULL`) rather than defaulting to constant values (which would otherwise simulate a persistence forecast).
* **Unit-Consistent Formulation:** Predicted 24-hour $\text{PM}_{2.5}$ ($\mu\text{g/m}^3$) is computed from boundary-layer ventilation ratio ($\text{wind\_speed} \times \text{BLH}$), upwind fire loading, and 24-hour cumulative precipitation washout:
  $$\widehat{\text{PM}}_{2.5}(t + 24\text{h}) = \max\Big(\big(\text{PM}_{2.5}(t) \cdot \text{clip}\big((V_t / V_{t+24})^{0.35}, 0.72, 1.32\big) + 0.35 \cdot \min(\text{FireScore}, 80)\big) \cdot R_{24}, \; 5.0\Big)$$
  where $R_{24} = 0.85$ when forecast 24-hour precipitation is $\ge 1.0\text{ mm}$ and $1.0$ otherwise. Predicted 24-hour AQI is then derived directly from $\widehat{\text{PM}}_{2.5}(t + 24\text{h})$ via CPCB breakpoints (`compute_sub_index("pm25", ...)`).
* **Scope & Limitations:** Dashboard AQI values represent **instantaneous hourly CPCB sub-indices** (the maximum sub-index across available pollutants at that hour), whereas official CPCB daily bulletins use 24-hour or 8-hour rolling averages. The dispersion formula is a deterministic physical heuristic designed as a transparent baseline prior to supervised ML retraining.

---

## Forecast Evaluation (`05_evaluate_forecast.py`)

Every hourly forecast logged in `forecasts_and_hotspots` is automatically validated 24 hours later against actual OpenAQ v3 observations (`t + 24h ± 1h`) and compared against two persistence baselines:
1. **Same as now (`t`):** Assumes tomorrow's AQI equals today's reading.
2. **Same hour yesterday (`t - 24h`):** Assumes tomorrow's AQI matches the same diurnal hour 24 hours earlier.

Run validation manually:
```bash
python src/05_evaluate_forecast.py
```

*(Populate the table below after running the pipeline for 24–72+ hours with fresh `base_reading_at` records:)*

| Model / Baseline | Paired Samples ($n$) | MAE (AQI) | RMSE (AQI) |
| :--- | :---: | :---: | :---: |
| **Physics Dispersion Formula** | — | — | — |
| **Baseline 1: Same as now ($t$)** | — | — | — |
| **Baseline 2: Same hour yesterday ($t - 24\text{h}$)** | — | — | — |

---

## Repository Structure

```text
multi-region-air-quality/
├── .github/workflows/
│   └── pipeline.yml            # Hourly scheduled ETL + manual workflow_dispatch
├── app/
│   └── dashboard.py            # Streamlit multi-region intelligence & one-off lookup app
├── db/
│   └── schema.sql              # PostgreSQL + PostGIS tables, indexes, and constraints
├── src/
│   ├── db.py                   # SQLAlchemy engine (pool_pre_ping) & pipeline_runs logger
│   ├── utils.py                # Shared CPCB AQI breakpoints & sub-index calculations
│   ├── 01_fetch_openaq.py      # OpenAQ v3 station & pollutant ingestion (--region-id)
│   ├── 02_fetch_weather.py     # Batched Open-Meteo wind, BLH & precip fetch (--region-id)
│   ├── 03_fetch_firms.py       # NASA FIRMS VIIRS 375m active fire ingestion (--region-id)
│   ├── 04_run_analysis.py      # Upwind cone scoring, K-Means clustering & 24h forecast
│   └── 05_evaluate_forecast.py # +24h MAE/RMSE validation vs. persistence baselines
├── tests/                      # Unit tests for CPCB AQI math and upwind-cone geometry
├── Dockerfile                  # Containerized runtime for pipeline & dashboard
└── requirements.txt
```

---

## Local Setup & Usage

1. **Clone the repository and install dependencies:**
   ```bash
   git clone [https://github.com/Teeyansh/multi-region-air-quality.git](https://github.com/Teeyansh/multi-region-air-quality.git)
   cd multi-region-air-quality
   python -m venv .venv
   source .venv/bin/activate        # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```

2. **Configure environment variables:**
   Create a `.env` file in the project root:
   ```env
   DATABASE_URL=postgresql+psycopg2://user:password@host/dbname?sslmode=require
   OPENAQ_API_KEY=your_openaq_v3_key
   FIRMS_MAP_KEY=your_nasa_firms_key
   ADMIN_PASSWORD=your_dashboard_admin_password
   ```

3. **Initialize PostgreSQL + PostGIS schema:**
   ```bash
   psql "$DATABASE_URL" -f db/schema.sql
   ```

4. **Run the pipeline (all active regions or a single `--region-id`):**
   ```bash
   python src/01_fetch_openaq.py
   python src/02_fetch_weather.py
   python src/03_fetch_firms.py
   python src/04_run_analysis.py
   ```

5. **Launch the Streamlit dashboard & run tests:**
   ```bash
   streamlit run app/dashboard.py
   pytest
   ```