# Multi-Region Live Air Quality & Hotspot Intelligence

An automated geospatial data-engineering and forecasting platform that continuously ingests live air-quality readings across **multiple monitored cities and regions**, joins them with batched weather forecasts and near real-time satellite fire detections in **PostgreSQL + PostGIS**, attributes upwind smoke transport using spatial SQL, classifies per-region multi-pollutant **hotspots**, forecasts **24-hour PM2.5 and CPCB AQI**, and serves everything through a decoupled **Streamlit + PyDeck dashboard**.

Pre-configured with **Delhi-NCR** (`bbox` mode) as the primary benchmark region, the system allows adding, pausing, or switching between any city in India or worldwide directly from the dashboard sidebar.

> **Dashboard:** `streamlit run app/dashboard.py` &nbsp;|&nbsp;
> **Background Worker:** `python src/scheduler.py --run-now`

---

## Architecture & Data Flow

The platform decouples background ingestion from the web interface using a shared **PostgreSQL + PostGIS** database so UI interactions never trigger duplicate API calls:

```mermaid
flowchart LR
    R[(monitored_regions)] --> A[01_fetch_openaq.py: OpenAQ v3]
    R --> C[03_fetch_firms.py: NASA FIRMS VIIRS]
    A --> D[(PostgreSQL + PostGIS)]
    B[02_fetch_weather.py: Open-Meteo] --> D
    C --> D
    D --> E[04_run_analysis.py: PostGIS Upwind Cone + Per-Region KMeans + 24h AQI]
    E --> D
    D --> F[Streamlit + PyDeck Dashboard]
    G[APScheduler Worker] -. triggers .-> A
    G -. triggers .-> B
    G -. triggers .-> C
    G -. chains .-> E
```

---

## Pipeline & System Components

| Component | File | Responsibility |
| :--- | :--- | :--- |
| **Database Schema** | `db/schema.sql` | Enables PostGIS and creates 8 relational/geospatial tables (`monitored_regions`, `stations`, `air_quality_readings`, `weather_observations`, `fire_detections`, `satellite_metrics`, `forecasts_and_hotspots`, `pipeline_runs`) with GiST spatial indexes and `UNIQUE` upsert constraints |
| **DB & Audit Helper** | `src/db.py` | Manages the SQLAlchemy connection pool and logs job status, row counts, timestamps, and error traces into `pipeline_runs` |
| **1. Ground Air Quality** | `src/01_fetch_openaq.py` | Loops over active rows in `monitored_regions` (`bbox` or 25 km `radius`), skips inactive OpenAQ v3 sensors (>48h), normalizes CO units (`µg/m³` to `mg/m³`), and computes official **CPCB AQI** sub-indices |
| **2. Meteorology** | `src/02_fetch_weather.py` | Fetches batched hourly temperature, humidity, 10 m wind speed/direction, planetary boundary layer height, and precipitation (past 24h + next 48h) from **Open-Meteo** |
| **3. Active Fires** | `src/03_fetch_firms.py` | Dynamically computes a $\pm 4.0^\circ$ (~400 km) upwind bounding box around active stations in each watched region and pulls **NASA FIRMS VIIRS 375 m** detections (`SNPP`, `NOAA-20`, `NOAA-21`) |
| **4. Spatial Analysis & Forecast** | `src/04_run_analysis.py` | Runs PostGIS spatial joins (`ST_DWithin`, `ST_Distance`, `ST_Azimuth`) for $\pm 60^\circ$ upwind fire scoring, per-region 6-pollutant `KMeans` clustering, and 24-hour ventilation-adjusted `PM2.5` & CPCB AQI forecasting |
| **Scheduler Worker** | `src/scheduler.py` | Runs `BackgroundScheduler` with clean `Ctrl+C` shutdown to refresh weather (every 3h), fires (every 3h), and OpenAQ + chained analysis (every 1h) idempotently |
| **Live Dashboard** | `app/dashboard.py` | 4-tab Streamlit + PyDeck app with a live sidebar watchlist manager, region switcher, spatial hotspot map, station trends, one-off city lookup, and pipeline health logs |

---

## Key Capabilities & Upgrades Over v1 (`main`)

* **Dynamic Multi-Region Watchlist:** Migrated from a hardcoded Delhi-NCR CSV snapshot to a database-backed `monitored_regions` watchlist. Adding a city in the Streamlit sidebar geocodes it, saves it to PostgreSQL, ingests its live stations/weather/fires immediately, and enrolls it in hourly background tracking.
* **Idempotent PostgreSQL + PostGIS Storage:** Uses rolling lookback windows and `ON CONFLICT ... DO UPDATE` upserts so delayed CPCB sensor reports backfill cleanly without duplicates.
* **Official CPCB AQI Breakpoints:** Computes piecewise-linear CPCB sub-indices across `PM2.5`, `PM10`, `NO₂`, `SO₂`, `CO`, and `O₃`, accurately capturing both fine-particulate smog episodes and coarse-dust (`PM10`) spikes in arid cities.
* **Per-Region Chemical Clustering & Hybrid Hotspot Rules:** Runs standardized 6-pollutant `KMeans` clustering independently inside each region (ranked by `cpcb_aqi`) so high-AQI cities do not mask local spikes in cleaner cities. Stations are flagged as hotspots if they belong to a region's top severity cluster with `CPCB AQI >= 150`, or unconditionally whenever `CPCB AQI >= 300`.
* **Wind-Aligned Upwind Fire Attribution:** Uses PostGIS spatial cones (`400 km` radius, $\pm 60^\circ$ upwind bearing) weighting satellite Fire Radiative Power (`FRP`) by wind alignment ($\cos\theta$) and inverse distance.
* **24-Hour Atmospheric Ventilation Forecasting:** Extends predictions from v1's 15-minute horizon to 24 hours ahead using planetary boundary layer height, wind dispersion, precipitation washout, and upwind smoke transport.

---

## Dashboard Features (`app/dashboard.py`)

* **Sidebar Watchlist Manager & Region Switcher:** Add new cities (with optional India-only geocoding filter), pause or resume hourly tracking per region, delete regions cleanly, and switch the dashboard view between `All Watched Regions` or any individual city.
* **Tab 1 — Live Hotspots & 24h Forecast:** Displays regional peak AQI, active hotspot counts, mean 24-hour AQI delta, an auto-centering PyDeck map overlaying monitoring stations with regional NASA FIRMS fires, and a filterable station ranking table.
* **Tab 2 — Station & Weather Trends:** Plots hourly `PM2.5`, `PM10`, and `NO₂` concentrations alongside planetary boundary layer height, wind speed, and temperature for any selected monitor.
* **Tab 3 — Quick One-Off City Lookup:** Geocodes any city and queries live nearby OpenAQ v3 stations (within 25 km) plus current weather on demand without adding it to the persistent watchlist.
* **Tab 4 — Pipeline Health:** Displays the latest execution status, upserted row counts, and timestamps from `pipeline_runs` alongside the active `monitored_regions` configuration table.

---

## Quick Start

### 1. Prerequisites
* **Python 3.10+**
* **PostgreSQL 16+** with the **PostGIS** spatial extension enabled (via Application Stack Builder on Windows)
* Free API keys for **OpenAQ v3** ([explore.openaq.org](https://explore.openaq.org)) and **NASA FIRMS** ([firms.modaps.eosdis.nasa.gov/api/map_key/](https://firms.modaps.eosdis.nasa.gov/api/map_key/))
* *(Open-Meteo requires no API key.)*

### 2. Clone & Install Dependencies
```bash
git clone [https://github.com/Teeyansh/multi-region-air-quality.git]( https://github.com/Teeyansh/multi-region-air-quality.git)
cd multi-region-air-quality
python -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt -r requirements-pipeline.txt
pip install sqlalchemy psycopg2-binary apscheduler python-dotenv requests pydeck scikit-learn
```

### 3. Initialize PostgreSQL + PostGIS
1. Create a PostgreSQL database named `delhi_aqi` in pgAdmin 4 or `psql`.
2. Execute `db/schema.sql` against `delhi_aqi` to enable PostGIS, create all 8 tables and spatial indexes, and seed **Delhi-NCR** as the default monitored region.

### 4. Configure Local Credentials
1. Copy `.env.example` to `.env` and fill in your local credentials:
   ```env
   DATABASE_URL=postgresql+psycopg2://postgres:YOUR_POSTGRES_PASSWORD@localhost:5432/delhi_aqi
   OPENAQ_API_KEY=your_openaq_v3_api_key
   FIRMS_MAP_KEY=your_nasa_firms_map_key
   ```
2. Create `.streamlit/secrets.toml` for Streamlit's SQL connection:
   ```toml
   [connections.postgresql]
   dialect = "postgresql"
   driver = "psycopg2"
   host = "localhost"
   port = "5432"
   database = "delhi_aqi"
   username = "postgres"
   password = "YOUR_POSTGRES_PASSWORD"
   ```

### 5. Run the Pipeline & Dashboard
Open two terminals inside your activated virtual environment:

**Terminal 1 — Automated Background Worker**
```bash
# Run a full ingestion + analysis cycle immediately, then stay active on schedule:
python src/scheduler.py --run-now
```

| Job ID | Schedule (UTC) | Action |
| :--- | :--- | :--- |
| `weather_3h` | Every 3 hours (`:02`) | Fetches Open-Meteo past 24h + next 48h weather for all active stations |
| `firms_3h` | Every 3 hours (`:10`) | Fetches NASA FIRMS VIIRS 375 m active fires across all dynamic regional upwind boxes |
| `openaq_analysis_1h` | Every hour (`:05`) | Fetches OpenAQ v3 readings across all active `monitored_regions` and chains `04_run_analysis.py` |

**Terminal 2 — Live Streamlit Dashboard**
```bash
streamlit run app/dashboard.py
```
Open `http://localhost:8501` in your browser.

---

## Repository Layout

```text
air_quality_hotspot_detection/
├── .streamlit/
│   └── secrets.toml          # Local Streamlit PostgreSQL credentials (gitignored)
├── app/
│   └── dashboard.py          # 4-tab Streamlit + PyDeck dashboard & watchlist manager
├── db/
│   └── schema.sql            # PostGIS extension, 8 tables, constraints, and spatial indexes
├── src/
│   ├── db.py                 # SQLAlchemy engine and pipeline_runs audit logger
│   ├── 01_fetch_openaq.py    # Multi-region OpenAQ v3 ingestion and CPCB AQI calculation
│   ├── 02_fetch_weather.py   # 3-hourly batched Open-Meteo weather & forecast ingestion
│   ├── 03_fetch_firms.py     # Dynamic upwind-box NASA FIRMS VIIRS 375m fire ingestion
│   ├── 04_run_analysis.py    # PostGIS upwind fire scoring, per-region KMeans & 24h forecast
│   ├── scheduler.py          # Standalone BackgroundScheduler worker (--run-now supported)
│   └── utils.py              # Shared helper utilities
├── tests/
│   ├── conftest.py
│   └── test_utils.py
├── .env.example              # Environment variable template
├── .gitignore
├── LICENSE
├── README.md
├── requirements.txt
└── requirements-pipeline.txt
```

---

## Limitations & Future Roadmap

* **Supervised ML Retraining on Accumulated History:** `04_run_analysis.py` uses a physics-informed dispersion and upwind-fire transport model so 24-hour forecasts operate immediately for newly added cities without waiting weeks to accumulate training history. Once 30+ days of continuous hourly snapshots accumulate in PostgreSQL, add a weekly retraining job that trains an XGBoost/LightGBM regressor per region and promotes the model only when its validation RMSE beats the current baseline.
* **Sentinel-5P Satellite Gas Columns:** The `satellite_metrics` table is provisioned in `db/schema.sql` for daily TROPOMI column densities (`NO₂`, `CO`, `SO₂`, UV Aerosol Index) via Google Earth Engine with multi-day cloud-mask composite fallbacks.
* **API Rate-Limit Guardrails:** OpenAQ v3 free-tier keys allow 60 requests/minute, so keeping the active watchlist to ~3–5 regions (~100–200 stations) ensures every hourly ingestion cycle completes well within rate limits.
* **Cloud Deployment:** Currently configured for local PostgreSQL + background worker execution; migrating the database to managed PostgreSQL (Neon or Supabase) with an external scheduler trigger enables continuous cloud hosting.

---

## Data Sources & Attribution

* **Ground Air Quality:** [OpenAQ v3](https://openaq.org), aggregating government (CPCB/DPCC/HSPCB/RSPCB/MPCB/UPPCB) and reference monitoring stations.
* **Meteorology & Forecasts:** [Open-Meteo](https://open-meteo.com) hourly weather and planetary boundary layer forecast API (CC BY 4.0).
* **Active Fire Detections:** [NASA FIRMS](https://firms.modaps.eosdis.nasa.gov/) VIIRS 375 m Near Real-Time active fire products (`SNPP`, `NOAA-20`, `NOAA-21`).

## License

MIT — see [LICENSE](LICENSE).