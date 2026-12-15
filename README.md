# Multi-Region Live Air Quality & Hotspot Intelligence

An automated geospatial data-engineering and forecasting platform that continuously ingests live air-quality readings across **multiple monitored cities and regions**, joins them with batched weather forecasts and near real-time satellite fire detections in **PostgreSQL + PostGIS**, attributes upwind smoke transport using spatial SQL, classifies per-region multi-pollutant **hotspots**, forecasts **24-hour PM2.5 and Instantaneous CPCB AQI**, and serves everything through a decoupled **Streamlit + PyDeck dashboard**.

Pre-configured with **Delhi-NCR** (`bbox` mode) as the primary benchmark region, the system allows adding, pausing, or switching between any city in India or worldwide directly from the dashboard sidebar.

> **Dashboard:** `streamlit run app/dashboard.py` &nbsp;|&nbsp;
> **Background Worker:** `python src/scheduler.py --run-now` &nbsp;|&nbsp;
> **Forecast Evaluation:** `python src/05_evaluate_forecast.py`

---

## Architecture & Data Flow

```mermaid
flowchart LR
    R[(monitored_regions)] --> A[01_fetch_openaq.py: OpenAQ v3]
    R --> C[03_fetch_firms.py: NASA FIRMS VIIRS]
    A --> D[(PostgreSQL + PostGIS)]
    B[02_fetch_weather.py: Open-Meteo] --> D
    C --> D
    D --> E[04_run_analysis.py: PostGIS Upwind Cone + Per-Region KMeans + 24h AQI]
    E --> D
    E --> V[05_evaluate_forecast.py: MAE vs Persistence Baselines]
    D --> F[Streamlit + PyDeck Dashboard]
    G[APScheduler Worker] -. triggers .-> A
    G -. triggers .-> B
    G -. triggers .-> C
    G -. chains .-> E
```

---

## Methodology & Known Limitations

### 1. Instantaneous CPCB AQI vs. Official Daily Bulletin AQI
* Official CPCB daily AQI bulletins compute **24-hour rolling averages** for `PM2.5`, `PM10`, `NO₂`, and `SO₂` and **8-hour rolling averages** for `CO` and `O₃`.
* Because newly added cities in the watchlist do not yet have 24 hours of stored history, this pipeline computes **Instantaneous CPCB AQI** (the maximum piecewise-linear CPCB sub-index across the latest hourly pollutant readings) so live spikes appear immediately. Both the dashboard and logs label this metric as **Instantaneous AQI** to distinguish it from 24-hour bulletin averages.

### 2. Forecast Validation Protocol (`src/05_evaluate_forecast.py`)
* Replacing v1's offline XGBoost model with a physics-based atmospheric ventilation heuristic (`wind_speed × boundary_layer_height` + upwind fire transport + precipitation washout) enables immediate 24-hour predictions for newly added cities without waiting weeks to accumulate training history.
* Every hourly forecast is logged to `forecasts_and_hotspots` and scored by `src/05_evaluate_forecast.py` against actual station readings 24 hours later (`±1h` window) using **MAE** and **RMSE** across two benchmarks:
   * **Baseline 1 — "Same as now" (24h persistence):** $\hat{y}_{t+24} = y_t$
   * **Baseline 2 — "Same hour yesterday" (diurnal persistence):** $\hat{y}_{t+24} = y_{t-24}$
* When the physics heuristic underperforms either persistence baseline on a region (such as stable winter inversion regimes where persistence is strong), the evaluation report flags that region for supervised **XGBoost retraining** once 30+ days of hourly snapshots accumulate.

### 3. Upwind Fire Attribution Heuristics
* `03_fetch_firms.py` queries NASA FIRMS VIIRS 375 m detections within a $\pm 4.0^\circ$ (~400 km) box around each active region, and `04_run_analysis.py` weights fires within a $\pm 60^\circ$ upwind cone by $\text{FRP} \times \cos(\theta) / d_{\text{km}}$.
* These cone and decay weights are physical transport assumptions validated empirically via `evaluate_fire_attribution()` in `src/05_evaluate_forecast.py`, which compares observed `PM2.5` distributions on high-fire-score hours ($\ge 10$) against zero-fire hours—particularly during the October–November crop-residue burning window.

### 4. Chemical Regime Clustering (`KMeans`) vs. Spatial Hotspots
* Within each region, `KMeans` clusters stations in **6-dimensional standardized pollutant space** (`PM2.5`, `PM10`, `NO₂`, `SO₂`, `CO`, `O₃`), not geographic `(lat, lon)` coordinates. Flagged hotspots (`top cluster AND Instantaneous AQI >= 150`, or unconditionally `>= 300`) therefore represent **chemical/severity outlier regimes** rather than contiguous spatial clusters.
* Adding **Getis-Ord $G_i^*$** spatial autocorrelation over PostGIS inverse-distance weights is planned on the roadmap to distinguish spatially clustered pollution plumes from isolated roadside monitors.

---

## Quick Start (One-Command PostGIS via Docker)

### 1. Prerequisites
* **Docker Desktop** (or Docker Engine with Compose) and **Python 3.10+**
* Free API keys for **OpenAQ v3** ([explore.openaq.org](https://explore.openaq.org)) and **NASA FIRMS** ([firms.modaps.eosdis.nasa.gov/api/map_key/](https://firms.modaps.eosdis.nasa.gov/api/map_key/))

### 2. Clone, Start PostGIS & Install Dependencies
```bash
git clone [https://github.com/Teeyansh/multi-region-air-quality.git](https://github.com/Teeyansh/multi-region-air-quality.git)
cd multi-region-air-quality
cp .env.example .env
# Edit .env and add your OPENAQ_API_KEY and FIRMS_MAP_KEY

docker compose up -d
python -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt
```
`docker compose up -d` starts PostgreSQL 16 + PostGIS (`air_quality_db` on port `5432`) and automatically executes `db/schema.sql` on first boot. Both the pipeline scripts and Streamlit dashboard read credentials solely from `.env`.

### 3. Run the Worker, Dashboard & Tests
```bash
# Terminal 1: Run full ingestion + analysis immediately, then stay active on schedule
python src/scheduler.py --run-now

# Terminal 2: Launch the live Streamlit + PyDeck dashboard
streamlit run app/dashboard.py

# Run unit tests (CPCB breakpoints + upwind cone geometry)
pytest -v

# Evaluate 24h forecast MAE against persistence baselines & check fire attribution
python src/05_evaluate_forecast.py
```

---

## Cloud Deployment (Neon / Supabase + Streamlit Community Cloud)

1. **Managed PostGIS Database:** Create a free PostgreSQL project on **Neon** or **Supabase**, enable the spatial extension (`CREATE EXTENSION IF NOT EXISTS postgis;`), and run `db/schema.sql` in its SQL editor.
2. **Scheduled Ingestion:** Configure `.github/workflows/pipeline.yml` with `DATABASE_URL`, `OPENAQ_API_KEY`, and `FIRMS_MAP_KEY` as repository secrets to execute `01` → `04` hourly.
3. **Hosted Dashboard:** Deploy `app/dashboard.py` on **Streamlit Community Cloud** and set `DATABASE_URL` in the app's Secrets panel.

---

## Repository Layout

```text
multi-region-air-quality/
├── app/
│   └── dashboard.py              # 4-tab Streamlit + PyDeck dashboard & watchlist manager
├── db/
│   └── schema.sql                # PostGIS extension, 8 tables, constraints, and spatial indexes
├── src/
│   ├── db.py                     # SQLAlchemy engine (.env / st.secrets) & pipeline_runs logger
│   ├── 01_fetch_openaq.py        # Multi-region OpenAQ v3 ingestion & Instantaneous CPCB AQI
│   ├── 02_fetch_weather.py       # 3-hourly batched Open-Meteo weather & forecast ingestion
│   ├── 03_fetch_firms.py         # Dynamic upwind-box NASA FIRMS VIIRS 375m fire ingestion
│   ├── 04_run_analysis.py        # PostGIS upwind fire scoring, per-region KMeans & 24h forecast
│   ├── 05_evaluate_forecast.py   # 24h forecast MAE vs. persistence baselines & fire-score check
│   ├── scheduler.py              # Standalone BackgroundScheduler worker (--run-now supported)
│   └── utils.py                  # Shared helper utilities
├── tests/
│   ├── conftest.py
│   ├── test_aqi_and_upwind.py    # Unit tests for CPCB breakpoints & ±60° upwind cone math
│   └── test_utils.py
├── .env.example                  # Single environment variable template
├── .gitignore
├── docker-compose.yml            # One-command PostgreSQL 16 + PostGIS setup
├── LICENSE
├── README.md
└── requirements.txt              # Consolidated Python dependencies
```

## License

MIT — see [LICENSE](LICENSE).