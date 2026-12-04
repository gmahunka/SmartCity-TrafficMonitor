import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from data.db import connect, fetch_completed_counts, init_db, upsert_counts


class CompletedCountsTests(unittest.TestCase):
    def test_excludes_current_minute(self) -> None:
        with closing(sqlite3.connect(":memory:")) as conn:
            init_db(conn)
            upsert_counts(conn, [(540, 1, 0, 0, 0, 0), (600, 2, 0, 0, 0, 0), (660, 3, 0, 0, 0, 0)])
            self.assertEqual(
                fetch_completed_counts(conn, current_timestamp=619),
                [(540, 1, 0, 0, 0, 0)],
            )


class DashboardPageTests(unittest.TestCase):
    def test_dashboard_page_contains_graph_and_polling(self) -> None:
        from dashboard.app import PAGE

        self.assertIn("<canvas", PAGE)
        self.assertIn("STREAM_URL", PAGE)
        self.assertIn('/dashboard/data?${cameraQuery}', PAGE)
        self.assertIn('/dashboard/clear?${cameraQuery}', PAGE)
        self.assertIn("setInterval(refresh, 60000)", PAGE)

    def test_data_response_uses_database_rows(self) -> None:
        from dashboard.app import app, dashboard_data
        from starlette.requests import Request

        winter = int(datetime(2024, 1, 1, 7, tzinfo=timezone.utc).timestamp())
        summer = int(datetime(2024, 7, 1, 7, tzinfo=timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / "traffic.db"
            with closing(connect(db_path)) as conn:
                upsert_counts(conn, [(winter, 4, 1, 0, 0, 2), (summer, 0, 0, 0, 0, 1)])

            request = Request(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/dashboard/data",
                    "app": app,
                }
            )
            with patch.object(app.state, "db_path", db_path):
                response = dashboard_data(request)

        self.assertEqual(response["buckets"][0]["car"], 4)
        self.assertEqual(response["buckets"][0]["bicycle"], 2)
        self.assertEqual([bucket["timestamp"] for bucket in response["buckets"]], [winter, summer])
        self.assertEqual(
            [bucket["date"] for bucket in response["buckets"]],
            ["2023-12-31 23:00:00", "2024-07-01 00:00:00"],
        )

    def test_clear_endpoint_removes_events_and_buckets(self) -> None:
        from common.events import VehicleEvent
        from dashboard.app import app, dashboard_clear
        from data.db import connect, insert_events, upsert_counts
        from starlette.requests import Request

        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / "traffic.db"
            conn = connect(db_path)
            insert_events(conn, [VehicleEvent(timestamp=60, vehicle_type="car")])
            upsert_counts(conn, [(60, 1, 0, 0, 0, 0)])
            conn.close()
            app.state.db_path = db_path
            request = Request({
                "type": "http",
                "method": "POST",
                "path": "/dashboard/clear",
                "app": app,
            })

            response = dashboard_clear(request)
            remaining = connect(db_path)
            try:
                self.assertEqual(response, {
                    "status": "ok",
                    "deleted_events": 1,
                    "deleted_buckets": 1,
                })
                self.assertEqual(remaining.execute("SELECT COUNT(*) FROM traffic_events").fetchone()[0], 0)
                self.assertEqual(remaining.execute("SELECT COUNT(*) FROM traffic_counts").fetchone()[0], 0)
            finally:
                remaining.close()

    def test_clear_can_be_disabled_for_deployment(self) -> None:
        from fastapi import HTTPException, Request

        from dashboard.app import app, dashboard, dashboard_clear

        allow_clear = app.state.allow_clear
        app.state.allow_clear = False
        try:
            self.assertNotIn('id="clear-db"', dashboard())
            request = Request({"type": "http", "app": app})
            with self.assertRaises(HTTPException) as error:
                dashboard_clear(request)
            self.assertEqual(error.exception.status_code, 403)
        finally:
            app.state.allow_clear = allow_clear


class DashboardCameraTests(unittest.IsolatedAsyncioTestCase):
    async def test_camera_selection_scopes_stream_counts_forecasts_and_clear(self) -> None:
        from datetime import date

        import httpx
        from common.events import VehicleEvent
        from dashboard.app import app
        from data.db import insert_events, insert_forecast
        from data.forecast import day_bounds

        day = date(2024, 1, 1)
        start, _ = day_bounds(day, app.state.time_zone)
        cameras = {"cam1": "http://cv:8002/stream", "cam2": "http://cv-cam2:8002/stream"}

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"--test\r\nframe\r\n"

        def upstream(request):
            if request.url.host == "cv":
                raise httpx.ConnectError("camera stopped", request=request)
            self.assertEqual(str(request.url), cameras["cam2"])
            return httpx.Response(200, headers={"Content-Type": "multipart/x-mixed-replace; boundary=test"},
                                  stream=Stream())

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "traffic.db"
            with closing(connect(path)) as conn:
                for camera, count in (("cam1", 3), ("cam2", 8)):
                    upsert_counts(conn, [(start + offset, count, 0, 0, 0, 0)
                                         for offset in range(0, 300, 60)], camera=camera)
                    insert_events(conn, [VehicleEvent(start, "car", camera=camera)])
                    insert_forecast(conn, camera, start, [count], "ridge_ar")
                conn.commit()

            async with (
                httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as relay,
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
            ):
                with (
                    patch.object(app.state, "db_path", path),
                    patch.object(app.state, "camera_streams", cameras),
                    patch.object(app.state, "stream_client", relay, create=True),
                ):
                    page = await client.get("/dashboard?camera=cam2")
                    self.assertIn('value="cam2" selected', page.text)
                    self.assertIn('src="/dashboard/stream/cam2"', page.text)
                    for camera, count in (("cam1", 3), ("cam2", 8)):
                        data = await client.get("/dashboard/data", params={"camera": camera} if camera == "cam2" else {})
                        self.assertEqual(data.json()["buckets"][0]["car"], count)
                        response = await client.get("/dashboard/forecast", params={
                            "camera": camera, "date": day.isoformat(), "model": "ridge_ar",
                        })
                        self.assertEqual(response.json()["actual"], [{"timestamp": start, "count": count * 5}])
                        self.assertEqual(response.json()["latest"]["points"][0]["count"], count)
                    self.assertEqual((await client.get("/dashboard/stream/cam1")).status_code, 503)
                    response = await client.get("/dashboard/stream/cam2")
                    self.assertEqual(response.headers["content-type"], "multipart/x-mixed-replace; boundary=test")
                    self.assertEqual(response.content, b"--test\r\nframe\r\n")
                    self.assertEqual((await client.get("/dashboard/stream/unknown")).status_code, 404)
                    self.assertEqual((await client.get("/dashboard/data?camera=unknown")).status_code, 404)
                    cleared = await client.post("/dashboard/clear?camera=cam2")
                    self.assertEqual(cleared.json(), {"status": "ok", "deleted_events": 1, "deleted_buckets": 5})
                    self.assertEqual((await client.get("/dashboard/data?camera=cam2")).json()["buckets"], [])

            with closing(connect(path)) as conn:
                for table in ("traffic_events", "traffic_counts", "traffic_forecasts"):
                    self.assertEqual(conn.execute(f"SELECT DISTINCT camera FROM {table}").fetchall(), [("cam1",)])


class StreamDisconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_closes_upstream_when_viewer_disconnects(self):
        import httpx
        from starlette.requests import ClientDisconnect

        from dashboard.app import CameraStream

        class Stream(httpx.AsyncByteStream):
            closed = False

            async def __aiter__(self):
                yield b"frame"

            async def aclose(self):
                self.closed = True

        async def send(message):
            if message["type"] == "http.response.body":
                raise OSError("viewer disconnected")

        stream = Stream()
        response = CameraStream(httpx.Response(200, stream=stream), "multipart/x-mixed-replace; boundary=test")
        with self.assertRaises(ClientDisconnect):
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, None, send)
        self.assertTrue(stream.closed)


if __name__ == "__main__":
    unittest.main()
