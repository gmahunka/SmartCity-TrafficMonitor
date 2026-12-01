import json
import sqlite3
import time
from collections.abc import Iterable, Sequence
from pathlib import Path

from common.events import DEFAULT_CAMERA

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "traffic-multicam.db"
RICH_TYPES = ("car", "bus", "truck", "motorcycle", "bicycle")
_COUNT_COLUMNS = {
    "car": "car_count",
    "bus": "bus_count",
    "truck": "truck_count",
    "motorcycle": "motorcycle_count",
    "bicycle": "bicycle_count",
}

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS traffic_counts (
    camera TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    car_count INTEGER NOT NULL DEFAULT 0,
    bus_count INTEGER NOT NULL DEFAULT 0,
    truck_count INTEGER NOT NULL DEFAULT 0,
    motorcycle_count INTEGER NOT NULL DEFAULT 0,
    bicycle_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (camera, timestamp)
)
"""
_CREATE_EVENTS = """
CREATE TABLE IF NOT EXISTS traffic_events (
    id INTEGER PRIMARY KEY,
    timestamp INTEGER NOT NULL,
    vehicle_type TEXT NOT NULL,
    camera TEXT NOT NULL,
    track_id INTEGER,
    confidence REAL,
    direction TEXT
)
"""
_CREATE_FORECASTS = """
CREATE TABLE IF NOT EXISTS traffic_forecasts (
    camera TEXT NOT NULL,
    cutoff INTEGER NOT NULL,
    predicted_count REAL NOT NULL,
    horizon_buckets INTEGER NOT NULL DEFAULT 3,
    predicted_buckets TEXT,
    model TEXT,
    PRIMARY KEY (camera, cutoff)
)
"""


def connect(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    try:
        _ensure_schema(conn)
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)


def _ensure_schema(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(traffic_counts)")}
    if columns and "camera" not in columns:
        raise sqlite3.DatabaseError(
            "Legacy traffic counts have no camera ID. Use a fresh --db path for multi-camera collection."
        )
    conn.execute(_CREATE_TABLE)
    conn.execute(_CREATE_EVENTS)
    conn.execute("CREATE INDEX IF NOT EXISTS traffic_events_by_camera ON traffic_events (camera)")
    conn.execute(_CREATE_FORECASTS)
    _ensure_columns(conn, "traffic_forecasts", {
        "horizon_buckets": "INTEGER NOT NULL DEFAULT 3",
        "predicted_buckets": "TEXT",
        "model": "TEXT",
    })
    conn.commit()


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    for column, declaration in columns.items():
        if column in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
        except sqlite3.OperationalError:
            # Another worker may have added this column after the schema check.
            if column not in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}:
                raise


def init_db(conn: sqlite3.Connection) -> None:
    _ensure_schema(conn)


def clear_db(conn: sqlite3.Connection, *, camera: str | None = None) -> tuple[int, int]:
    where, params = ("", ()) if camera is None else (" WHERE camera = ?", (camera,))
    with conn:
        events = conn.execute("DELETE FROM traffic_events" + where, params).rowcount
        buckets = conn.execute("DELETE FROM traffic_counts" + where, params).rowcount
        conn.execute("DELETE FROM traffic_forecasts" + where, params)
    return events, buckets


def fetch_minute_totals(
    conn: sqlite3.Connection, start: int, end: int, *, camera: str = DEFAULT_CAMERA,
) -> dict[int, int]:
    return dict(conn.execute(
        "SELECT timestamp, car_count + bus_count + truck_count + motorcycle_count + bicycle_count"
        " FROM traffic_counts WHERE camera = ? AND timestamp >= ? AND timestamp < ? AND timestamp % 60 = 0",
        (camera, start, end),
    ))


def insert_forecast(
    conn: sqlite3.Connection, camera: str, cutoff: int, predicted_counts: Sequence[float], model: str,
) -> None:
    conn.execute(
        "INSERT INTO traffic_forecasts (camera, cutoff, predicted_count, horizon_buckets, predicted_buckets, model)"
        " VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(camera, cutoff) DO NOTHING",
        (camera, cutoff, predicted_counts[0], len(predicted_counts), json.dumps(predicted_counts), model),
    )


def fetch_forecasts(
    conn: sqlite3.Connection, camera: str, start: int, end: int,
) -> list[tuple[int, list[float], str]]:
    rows = conn.execute(
        "SELECT cutoff, predicted_count, horizon_buckets, predicted_buckets, model FROM traffic_forecasts"
        " WHERE camera = ? AND cutoff >= ? AND cutoff < ? ORDER BY cutoff",
        (camera, start, end),
    )
    return [
        (cutoff, [count] * horizon, "average") if encoded is None
        else (cutoff, json.loads(encoded), model or "ridge_ar")
        for cutoff, count, horizon, encoded, model in rows
    ]


def fetch_forecast_ranges(conn: sqlite3.Connection, camera: str) -> list[tuple[int, int]]:
    return conn.execute(
        "SELECT cutoff, horizon_buckets FROM traffic_forecasts WHERE camera = ?", (camera,),
    ).fetchall()


def insert_counts(
    conn: sqlite3.Connection,
    rows: Iterable[Sequence[int]],
    *,
    camera: str = DEFAULT_CAMERA,
) -> None:
    conn.executemany(
        "INSERT INTO traffic_counts "
        "(camera, timestamp, car_count, bus_count, truck_count, motorcycle_count, bicycle_count)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        ((camera, *_to_rich_row(row)) for row in rows),
    )
    conn.commit()


def insert_events(conn: sqlite3.Connection, events: Iterable, *, commit: bool = True) -> None:
    conn.executemany(
        "INSERT INTO traffic_events "
        "(timestamp, vehicle_type, camera, track_id, confidence, direction)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            (
                event.timestamp,
                event.vehicle_type,
                event.camera,
                event.track_id,
                event.confidence,
                event.direction,
            )
            for event in events
        ),
    )
    if commit:
        conn.commit()


def upsert_counts(
    conn: sqlite3.Connection,
    rows: Iterable[Sequence[int]],
    *,
    camera: str = DEFAULT_CAMERA,
    commit: bool = True,
) -> None:
    conn.executemany(
        "INSERT INTO traffic_counts "
        "(camera, timestamp, car_count, bus_count, truck_count, motorcycle_count, bicycle_count)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(camera, timestamp) DO UPDATE SET"
        " car_count = car_count + excluded.car_count,"
        " bus_count = bus_count + excluded.bus_count,"
        " truck_count = truck_count + excluded.truck_count,"
        " motorcycle_count = motorcycle_count + excluded.motorcycle_count,"
        " bicycle_count = bicycle_count + excluded.bicycle_count",
        ((camera, *_to_rich_row(row)) for row in rows),
    )
    if commit:
        conn.commit()


def fetch_counts(
    conn: sqlite3.Connection, *, camera: str = DEFAULT_CAMERA,
) -> list[tuple[int, int, int, int, int, int]]:
    return conn.execute(
        "SELECT timestamp, car_count, bus_count, truck_count, motorcycle_count, bicycle_count"
        " FROM traffic_counts WHERE camera = ? ORDER BY timestamp",
        (camera,),
    ).fetchall()


def fetch_rich_counts(
    conn: sqlite3.Connection, *, camera: str = DEFAULT_CAMERA,
) -> list[tuple[int, int, int, int, int, int]]:
    _ensure_schema(conn)
    return fetch_counts(conn, camera=camera)


def fetch_completed_counts(
    conn: sqlite3.Connection,
    current_timestamp: int | None = None,
    *,
    camera: str = DEFAULT_CAMERA,
) -> list[tuple[int, int, int, int, int, int]]:
    """Return minute buckets that ended before the current minute."""
    now = int(time.time()) if current_timestamp is None else current_timestamp
    current_minute = now - now % 60
    return conn.execute(
        "SELECT timestamp, car_count, bus_count, truck_count, motorcycle_count, bicycle_count"
        " FROM traffic_counts WHERE camera = ? AND timestamp < ? ORDER BY timestamp",
        (camera, current_minute),
    ).fetchall()


def fetch_completed_rich_counts(
    conn: sqlite3.Connection,
    current_timestamp: int | None = None,
    *,
    camera: str = DEFAULT_CAMERA,
) -> list[tuple[int, int, int, int, int, int]]:
    _ensure_schema(conn)
    return fetch_completed_counts(conn, current_timestamp, camera=camera)


def fetch_buckets(
    conn: sqlite3.Connection,
    timestamps: Sequence[int],
    *,
    camera: str = DEFAULT_CAMERA,
) -> list[tuple[int, int, int, int, int, int]]:
    if not timestamps:
        return []
    _ensure_schema(conn)
    placeholders = ",".join("?" * len(timestamps))
    return conn.execute(
        "SELECT timestamp, car_count, bus_count, truck_count, motorcycle_count, "
        "bicycle_count"
        f" FROM traffic_counts WHERE camera = ? AND timestamp IN ({placeholders})"
        " ORDER BY timestamp",
        (camera, *timestamps),
    ).fetchall()


def _to_rich_row(row: Sequence[int]) -> tuple[int, int, int, int, int, int]:
    values = tuple(row)
    if len(values) == 6:
        return values
    raise ValueError("count rows must contain 6 rich values")
