import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

from common.events import VehicleEvent
from cv.detector import CounterConfig, MinuteCoverage, TrackCounter
from cv.run import _flush
from data.backup import snapshot
from data.db import clear_db, connect, fetch_minute_totals, fetch_rich_counts, init_db, insert_events, upsert_counts
from data.forecast import save_due_forecast


class RichEventTests(unittest.TestCase):
    def test_bicycle_is_stored_as_bicycle(self) -> None:
        event = VehicleEvent(timestamp=120, vehicle_type="bicycle")
        self.assertEqual(event.vehicle_type, "bicycle")
        self.assertEqual(event.minute, 2)

    def test_rich_counts_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "traffic.db"
            conn = connect(path)
            try:
                insert_events(conn, [VehicleEvent(
                    timestamp=120,
                    vehicle_type="truck",
                    track_id=7,
                    confidence=0.8,
                    direction="inbound",
                )])
                upsert_counts(conn, [(120, 1, 2, 3, 4, 5)])
                self.assertEqual(
                    fetch_rich_counts(conn),
                    [(120, 1, 2, 3, 4, 5)],
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT vehicle_type, track_id, confidence, direction "
                        "FROM traffic_events"
                    ).fetchone(),
                    ("truck", 7, 0.8, "inbound"),
                )
            finally:
                conn.close()

    def test_cv_flush_writes_six_rich_count_columns(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "traffic.db"
            conn = connect(path)
            try:
                written = _flush(conn, [
                    VehicleEvent(timestamp=120, vehicle_type="bicycle"),
                    VehicleEvent(timestamp=125, vehicle_type="car", camera="cam2"),
                ])
                self.assertEqual(written, 2)
                self.assertEqual(fetch_rich_counts(conn), [(120, 0, 0, 0, 0, 1)])
                self.assertEqual(fetch_rich_counts(conn, camera="cam2"), [(120, 1, 0, 0, 0, 0)])
            finally:
                conn.close()

    def test_completed_coverage_checks_start_middle_and_end(self) -> None:
        coverage = MinuteCoverage(stall_s=20)
        for timestamp in (
            1, 20, 40, 59,          # Covered
            81, 100, 119,          # Late start
            121, 142, 160, 179,    # Stall between frames
            181, 200, 219,         # Stalled at the end
            301, 320, 340, 359,    # Still in progress when first checked
        ):
            coverage.record(timestamp)
        self.assertEqual(coverage.take_completed(359), [0])
        self.assertEqual(coverage.take_completed(360), [300])
        self.assertEqual(coverage.take_completed(360), [])

    def test_cv_flush_writes_quiet_minutes_for_live_forecasts(self) -> None:
        coverage = MinuteCoverage(stall_s=20)
        cutoff = 3600
        start = cutoff - 45 * 60
        with closing(sqlite3.connect(":memory:")) as conn:
            init_db(conn)
            for timestamp in range(start, cutoff - 60, 10):
                coverage.record(timestamp)
            _flush(conn, [], camera="cam2", covered_minutes=coverage.take_completed(cutoff - 60))
            self.assertFalse(save_due_forecast(conn, "cam2", cutoff))

            for timestamp in range(cutoff - 60, cutoff, 10):
                coverage.record(timestamp)
            covered = coverage.take_completed(cutoff)
            _flush(conn, [], camera="cam2", covered_minutes=covered)
            self.assertTrue(save_due_forecast(conn, "cam2", cutoff))
            self.assertEqual(fetch_minute_totals(conn, start, cutoff, camera="cam2"),
                             dict.fromkeys(range(start, cutoff, 60), 0))
            self.assertEqual(fetch_rich_counts(conn), [])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM traffic_events").fetchone(), (0,))

            _flush(conn, [VehicleEvent(cutoff - 1, "car", camera="cam2")])
            _flush(conn, [], camera="cam2", covered_minutes=covered)
            self.assertEqual(fetch_minute_totals(conn, cutoff - 60, cutoff, camera="cam2"),
                             {cutoff - 60: 1})

    def test_workers_write_to_the_same_minute_concurrently(self) -> None:
        ready = Barrier(2, timeout=5)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "traffic-multicam.db"

            def write(camera, event_count):
                with closing(connect(path)) as conn:
                    ready.wait()
                    for _ in range(event_count):
                        _flush(conn, [VehicleEvent(120, "car", camera=camera)])

            with ThreadPoolExecutor(max_workers=2) as workers:
                first = workers.submit(write, "cam1", 10)
                second = workers.submit(write, "cam2", 15)
                first.result()
                second.result()

            with closing(connect(path)) as conn:
                self.assertEqual(fetch_rich_counts(conn), [(120, 10, 0, 0, 0, 0)])
                self.assertEqual(fetch_rich_counts(conn, camera="cam2"), [(120, 15, 0, 0, 0, 0)])
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM traffic_events").fetchone(), (25,))

    def test_legacy_counts_are_preserved_if_opened_by_mistake(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "traffic.db"
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("CREATE TABLE traffic_counts (timestamp INTEGER PRIMARY KEY, car_count, bus_count)")
                conn.execute("INSERT INTO traffic_counts VALUES (120, 2, 3)")
            with self.assertRaisesRegex(sqlite3.DatabaseError, "Use a fresh --db path"):
                connect(path)
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute("SELECT * FROM traffic_counts").fetchall(), [(120, 2, 3)])

    def test_cv_flush_rolls_back_events_if_count_write_fails(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            conn = connect(Path(folder) / "traffic.db")
            try:
                conn.execute("""
                    CREATE TRIGGER fail_counts BEFORE INSERT ON traffic_counts
                    BEGIN SELECT RAISE(ABORT, 'cannot write counts'); END
                """)
                with self.assertRaises(sqlite3.IntegrityError):
                    _flush(conn, [VehicleEvent(timestamp=120, vehicle_type="car")])
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM traffic_events").fetchone(), (0,))
                self.assertEqual(fetch_rich_counts(conn), [])
            finally:
                conn.close()

    def test_snapshot_restores_counts_and_refuses_existing_destination(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            source, backup, restored = (Path(folder) / name for name in ("traffic.db", "backup.db", "restored.db"))
            conn = connect(source)
            try:
                _flush(conn, [VehicleEvent(timestamp=120, vehicle_type="car")])
                counts = snapshot(source, backup)
                self.assertEqual(counts, {"traffic_events": 1, "traffic_counts": 1, "traffic_forecasts": 0})
                self.assertEqual(snapshot(backup, restored), counts)
                _flush(conn, [VehicleEvent(timestamp=120, vehicle_type="bus")])
                with self.assertRaises(FileExistsError):
                    snapshot(source, restored)
            finally:
                conn.close()
            conn = connect(restored)
            try:
                self.assertEqual(fetch_rich_counts(conn), [(120, 1, 0, 0, 0, 0)])
            finally:
                conn.close()

    def test_clear_db_removes_events_and_counts(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            conn = connect(Path(folder) / "traffic.db")
            try:
                insert_events(conn, [VehicleEvent(timestamp=120, vehicle_type="car")])
                upsert_counts(conn, [(120, 1, 0, 0, 0, 0)])
                clear_db(conn)
                self.assertEqual(fetch_rich_counts(conn), [])
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM traffic_events").fetchone()[0], 0)
            finally:
                conn.close()

    def test_tracked_vehicle_registers_after_hits_without_movement(self) -> None:
        counter = TrackCounter(CounterConfig(min_hits=3, min_move=0))
        det = lambda y: [(7, "car", 0.9, 50, y)]
        self.assertEqual(counter.update(1, det(10), 100, 100), [])
        self.assertEqual(counter.update(2, det(10), 100, 100), [])
        self.assertEqual(counter.update(3, det(10), 100, 100), [(7, "car", 0.9, None)])
        self.assertEqual(counter.update(4, det(10), 100, 100), [])

    def test_dashboard_exposes_rich_counts(self) -> None:
        from dashboard.app import app, dashboard_data
        from starlette.requests import Request

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "traffic.db"
            with closing(connect(path)) as conn:
                upsert_counts(conn, [(1, 4, 1, 0, 0, 2)])
            app.state.db_path = path
            request = Request(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/dashboard/data",
                    "app": app,
                }
            )
            bucket = dashboard_data(request)["buckets"][0]

        self.assertEqual(bucket["car"], 4)
        self.assertEqual(bucket["bicycle"], 2)


if __name__ == "__main__":
    unittest.main()
