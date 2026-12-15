import importlib
import sys
import time
from datetime import datetime, timezone

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

# Import numbered pipeline modules cleanly
fetch_openaq = importlib.import_module("01_fetch_openaq").fetch_and_store_openaq
fetch_weather = importlib.import_module("02_fetch_weather").fetch_and_store_weather
fetch_firms = importlib.import_module("03_fetch_firms").fetch_and_store_firms
run_analysis = importlib.import_module("04_run_analysis").run_spatial_and_forecast_analysis


def now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def job_weather() -> None:
    print(f"[{now_str()}] Running scheduled Open-Meteo weather job...")
    try:
        fetch_weather()
    except Exception as exc:
        print(f"[{now_str()}] Weather job error: {exc}")


def job_firms() -> None:
    print(f"[{now_str()}] Running scheduled NASA FIRMS fire job...")
    try:
        fetch_firms()
    except Exception as exc:
        print(f"[{now_str()}] FIRMS job error: {exc}")


def job_hourly_aq_and_analysis() -> None:
    print(f"[{now_str()}] Running hourly OpenAQ ingestion + chained analysis...")
    try:
        fetch_openaq()
        run_analysis()
    except Exception as exc:
        print(f"[{now_str()}] Hourly AQ/Analysis job error: {exc}")


def run_full_cycle_now() -> None:
    """Run all 4 pipeline stages once immediately in dependency order."""
    print(f"[{now_str()}] Starting immediate full pipeline cycle...")
    job_weather()
    job_firms()
    job_hourly_aq_and_analysis()
    print(f"[{now_str()}] Immediate full cycle finished.")


def start_scheduler() -> None:
    if "--run-now" in sys.argv:
        run_full_cycle_now()

    scheduler = BackgroundScheduler(timezone="UTC")

    # Weather every 3 hours at minute 02
    scheduler.add_job(
        job_weather,
        trigger=CronTrigger(hour="*/3", minute=2),
        id="weather_3h",
        max_instances=1,
        coalesce=True,
    )

    # NASA FIRMS fires every 3 hours at minute 10
    scheduler.add_job(
        job_firms,
        trigger=CronTrigger(hour="*/3", minute=10),
        id="firms_3h",
        max_instances=1,
        coalesce=True,
    )

    # OpenAQ + chained Hotspot/Forecast analysis every hour at minute 05
    scheduler.add_job(
        job_hourly_aq_and_analysis,
        trigger=CronTrigger(minute=5),
        id="openaq_analysis_1h",
        max_instances=1,
        coalesce=True,
    )

    print(f"[{now_str()}] Background pipeline scheduler started. Press Ctrl+C to stop.")
    now_utc = datetime.now(timezone.utc)
    for job in scheduler.get_jobs():
        next_run = job.trigger.get_next_fire_time(None, now_utc)
        print(f"  - {job.id}: next run at {next_run}")

    scheduler.start()
    try:
        while True:
            time.sleep(1)
    except (KeyboardInterrupt, SystemExit):
        print(f"\n[{now_str()}] Stopping scheduler...")
        scheduler.shutdown(wait=False)
        print(f"[{now_str()}] Scheduler stopped cleanly.")

if __name__ == "__main__":
    start_scheduler()