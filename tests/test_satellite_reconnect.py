from __future__ import annotations

import io
import socket
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from threading import Event
from unittest import mock

from dagrunner.database import StateDatabase
from dagrunner.satellite.agent import (
    HEARTBEAT_FAILURE_LIMIT,
    SatelliteAgent,
    SatelliteAgentConfig,
)
from dagrunner.satellite.crypto import ALIAS_HEADER
from dagrunner.satellite.master import SatelliteManager, create_satellite_master_app
from dagrunner.satellite.protocol import PATH_HEARTBEAT, SatelliteConfig


class SatelliteReconnectTests(unittest.TestCase):
    def _make_agent(self, root: Path, *, heartbeat_interval: float = 0.01) -> SatelliteAgent:
        config = SatelliteAgentConfig(
            alias="sat-recon",
            master_url="https://127.0.0.1:7120",
            token="secret-token",
            cert=str(root / "cert.pem"),
            key=str(root / "key.pem"),
            log_dir=str(root / "logs"),
            heartbeat_interval=heartbeat_interval,
        )
        return SatelliteAgent(config)

    def test_read_sse_breaks_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            agent = self._make_agent(Path(tmp))
            response = mock.MagicMock()
            response.readline.side_effect = socket.timeout("timed out")

            err = io.StringIO()
            with redirect_stderr(err):
                events = list(agent._read_sse(response))

            self.assertEqual(events, [])
            self.assertEqual(response.readline.call_count, 1)
            self.assertIn("read timed out", err.getvalue())

    def test_heartbeat_loop_closes_connection_when_stream_inactive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            agent = self._make_agent(Path(tmp), heartbeat_interval=0.01)
            stop_event = Event()
            fake_sock = mock.MagicMock()
            fake_conn = mock.MagicMock()
            fake_conn.sock = fake_sock
            fake_client = mock.MagicMock()
            fake_client.request.return_value = {"ok": False, "stream_active": False}

            err = io.StringIO()
            with (
                mock.patch.object(agent, "_master_client", return_value=fake_client),
                redirect_stderr(err),
            ):
                agent._heartbeat_loop(stop_event, fake_conn)

            fake_sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
            fake_conn.close.assert_called_once()
            self.assertIn("no active stream", err.getvalue())

    def test_heartbeat_loop_closes_connection_after_consecutive_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            agent = self._make_agent(Path(tmp), heartbeat_interval=0.01)
            stop_event = Event()
            fake_sock = mock.MagicMock()
            fake_conn = mock.MagicMock()
            fake_conn.sock = fake_sock
            fake_client = mock.MagicMock()
            fake_client.request.side_effect = OSError("network unreachable")

            err = io.StringIO()
            with (
                mock.patch.object(agent, "_master_client", return_value=fake_client),
                redirect_stderr(err),
            ):
                agent._heartbeat_loop(stop_event, fake_conn)

            self.assertEqual(fake_client.request.call_count, HEARTBEAT_FAILURE_LIMIT)
            fake_sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
            fake_conn.close.assert_called_once()
            self.assertIn("closing SSE stream to reconnect", err.getvalue())

    def test_master_heartbeat_reports_stream_active_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDatabase(Path(tmp) / "scheduler.db")
            db.upsert_satellite(
                SatelliteConfig(
                    alias="sat-01",
                    name="sat-01",
                    mode="reverse",
                    url="",
                    token="secret-token",
                )
            )
            manager = SatelliteManager(db)
            token = manager.session_store.create("sat-01")
            app = create_satellite_master_app(manager)
            client = app.test_client()
            headers = {
                ALIAS_HEADER: "sat-01",
                "Authorization": f"Bearer {token}",
            }

            # No active SSE stream -> master tells satellite stream_active=False.
            resp = client.post(PATH_HEARTBEAT, headers=headers, json={})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json(), {"ok": False, "stream_active": False})

            # Register stream -> master confirms stream_active=True.
            state = manager._register_stream("sat-01")
            resp2 = client.post(PATH_HEARTBEAT, headers=headers, json={})
            self.assertEqual(resp2.status_code, 200)
            self.assertEqual(resp2.get_json(), {"ok": True, "stream_active": True})

            # Drop stream -> returns stream_active=False again.
            manager._drop_stream("sat-01", state)
            resp3 = client.post(PATH_HEARTBEAT, headers=headers, json={})
            self.assertEqual(resp3.status_code, 200)
            self.assertEqual(resp3.get_json(), {"ok": False, "stream_active": False})


if __name__ == "__main__":
    unittest.main()
