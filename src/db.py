import os
from datetime import datetime, timezone
from dotenv import load_dotenv
from sqlalchemy import create_engine, text

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise ValueError("DATABASE_URL is missing. Check your .env file.")

engine = create_engine(DATABASE_URL, pool_pre_ping=True)


def log_pipeline_run(
        source: str,
        status: str,
        rows_upserted: int,
        started_at: datetime,
        error_message: str | None = None,
) -> None:
    """Record pipeline execution status in the pipeline_runs audit table."""
    finished_at = datetime.now(timezone.utc)
    query = text("""
        INSERT INTO pipeline_runs (
            source, status, rows_upserted, error_message, started_at, finished_at
        )
        VALUES (:source, :status, :rows_upserted, :error_message, :started_at, :finished_at)
    """)
    with engine.begin() as conn:
        conn.execute(
            query,
            {
                "source": source,
                "status": status,
                "rows_upserted": rows_upserted,
                "error_message": error_message,
                "started_at": started_at,
                "finished_at": finished_at,
            },
        )


if __name__ == "__main__":
    with engine.connect() as conn:
        result = conn.execute(
            text("""
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                ORDER BY table_name;
            """)
        )
        tables = [row[0] for row in result]
    print("Connected to delhi_aqi! Tables found:", tables)