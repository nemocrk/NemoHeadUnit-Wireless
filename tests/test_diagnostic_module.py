import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from aiohttp import web
from backend.modules.diagnostic.synthetic_media import generate_pcm_tone, calculate_audio_rms, generate_synthetic_h264_frame
from backend.modules.diagnostic.main import DiagnosticModule


class TestDiagnosticModule(unittest.IsolatedAsyncioTestCase):
    def test_synthetic_pcm_generation(self):
        pcm = generate_pcm_tone(freq_hz=1000.0, duration_ms=50, sample_rate=48000, channels=2)
        self.assertGreater(len(pcm), 0)
        rms_db, peak_db = calculate_audio_rms(pcm, channels=2)
        self.assertLess(rms_db, 0.0)
        self.assertGreater(rms_db, -60.0)

    def test_synthetic_h264_frame(self):
        nal = generate_synthetic_h264_frame(width=1280, height=720, is_idr=True)
        self.assertGreater(len(nal), 4)
        self.assertTrue(nal.startswith(b"\x00\x00\x00\x01") or nal.startswith(b"\x00\x00\x01"))

    async def test_diagnostic_module_lifecycle(self):
        with patch("shared.base_module.BusClient"):
            module = DiagnosticModule()
            self.assertEqual(module.name, "diagnostic")
            self.assertEqual(module.priority, 5)
            self.assertEqual(module.path_prefix, "/api/diagnostic")

            cfg = module.get_default_config()
            self.assertTrue(cfg["boot_diag_enabled"])
            self.assertEqual(cfg["boot_modal_timeout_sec"], 20)
            self.assertTrue(cfg["boot_diag_use_privileged_helper"])

            schema = module.get_schema()
            self.assertIn("boot_diag_enabled", schema)
            self.assertIn("boot_modal_timeout_sec", schema)
            self.assertIn("boot_diag_use_privileged_helper", schema)

    async def test_boot_report_dismiss_and_export_routes(self):
        import io
        import json
        import pathlib
        import tempfile
        import zipfile
        from aiohttp.test_utils import make_mocked_request

        with tempfile.TemporaryDirectory() as tmp, \
             patch("shared.base_module.BusClient"), \
             patch("modules.diagnostic.boot.sentinel.get_user_config_dir", return_value=pathlib.Path(tmp)), \
             patch("backend.modules.diagnostic.boot.sentinel.get_user_config_dir", return_value=pathlib.Path(tmp)):
            module = DiagnosticModule()
            module.publish = MagicMock()
            fake_ev = {
                "platform": "linux",
                "boot_id": "boot-abc123",
                "previous_boot_id": "boot-prev",
                "collected_at": "2026-12-30T16:00:00Z",
                "privileged_helper_used": False,
                "os_clean_shutdown": False,
                "dmi_bios": {},
                "power_snapshot": {},
                "sources": [],
            }
            with patch("backend.modules.diagnostic.main.collect_evidence", return_value=fake_ev):
                await module._execute_boot_scan()

            module.publish.assert_any_call(
                "diagnostic.boot_report_ready",
                unittest.mock.ANY,
            )

            resp = await module._handle_get_boot_report(make_mocked_request("GET", "/boot/report"))
            body = json.loads(resp.body)
            self.assertTrue(body["ready"])
            self.assertTrue(body["should_alert"])
            self.assertFalse(body["dismissed"])
            inc = body["incident_id"]

            dreq = make_mocked_request("POST", "/boot/dismiss")
            dreq.json = AsyncMock(return_value={"incident_id": inc})
            dresp = await module._handle_post_boot_dismiss(dreq)
            self.assertEqual(dresp.status, 200)
            module.publish.assert_any_call("diagnostic.boot_report_dismissed", {"incident_id": inc})

            resp2 = await module._handle_get_boot_report(make_mocked_request("GET", "/boot/report"))
            self.assertTrue(json.loads(resp2.body)["dismissed"])

            zresp = await module._handle_get_boot_export_zip(make_mocked_request("GET", "/boot/export.zip"))
            self.assertEqual(zresp.status, 200)
            self.assertEqual(zresp.content_type, "application/zip")
            self.assertIn("attachment; filename=\"nemo-boot-diag-", zresp.headers.get("Content-Disposition", ""))
            with zipfile.ZipFile(io.BytesIO(zresp.body)) as zf:
                self.assertIn("summary.txt", zf.namelist())
                self.assertIn("report.json", zf.namelist())

    async def test_boot_rescan_not_ready_and_error_paths(self):
        import json
        import pathlib
        import tempfile
        from aiohttp.test_utils import make_mocked_request

        with tempfile.TemporaryDirectory() as tmp, \
             patch("shared.base_module.BusClient"), \
             patch("modules.diagnostic.boot.sentinel.get_user_config_dir", return_value=pathlib.Path(tmp)), \
             patch("backend.modules.diagnostic.boot.sentinel.get_user_config_dir", return_value=pathlib.Path(tmp)):
            module = DiagnosticModule()

            # Before scan completes: /boot/report ready=False, /boot/export.zip -> 409
            r_pending = await module._handle_get_boot_report(make_mocked_request("GET", "/boot/report"))
            self.assertFalse(json.loads(r_pending.body)["ready"])
            self.assertEqual(json.loads(r_pending.body)["timeout_sec"], 20)

            z_pending = await module._handle_get_boot_export_zip(make_mocked_request("GET", "/boot/export.zip"))
            self.assertEqual(z_pending.status, 409)

            # Invalid dismiss requests -> 400
            bad_json_req = make_mocked_request("POST", "/boot/dismiss")
            bad_json_req.json = AsyncMock(side_effect=ValueError("bad json"))
            self.assertEqual((await module._handle_post_boot_dismiss(bad_json_req)).status, 400)

            missing_id_req = make_mocked_request("POST", "/boot/dismiss")
            missing_id_req.json = AsyncMock(return_value={"incident_id": "   "})
            self.assertEqual((await module._handle_post_boot_dismiss(missing_id_req)).status, 400)

            # /boot/rescan starts task (202), returns 409 while active
            gate = asyncio.Event()

            def _slow_collect(use_helper=True):
                return {
                    "platform": "linux",
                    "boot_id": "boot-rescan",
                    "previous_boot_id": "boot-prev",
                    "collected_at": "2026-12-30T16:00:00Z",
                    "privileged_helper_used": False,
                    "os_clean_shutdown": True,
                    "dmi_bios": {},
                    "power_snapshot": {},
                    "sources": [],
                }

            async def _blocked_to_thread(fn, *args, **kwargs):
                await gate.wait()
                return fn(*args, **kwargs)

            with patch("backend.modules.diagnostic.main.collect_evidence", side_effect=_slow_collect), \
                 patch("backend.modules.diagnostic.main.asyncio.to_thread", side_effect=_blocked_to_thread):
                res1 = await module._handle_post_boot_rescan(make_mocked_request("POST", "/boot/rescan"))
                self.assertEqual(res1.status, 202)
                self.assertEqual(json.loads(res1.body)["status"], "started")

                res2 = await module._handle_post_boot_rescan(make_mocked_request("POST", "/boot/rescan"))
                self.assertEqual(res2.status, 409)
                self.assertEqual(json.loads(res2.body)["status"], "busy")

                gate.set()
                await module._boot_scan_task

    async def test_boot_ws_broadcasts_and_teardown_cancellation(self):
        import json
        import pathlib
        import tempfile
        from aiohttp.test_utils import make_mocked_request

        with tempfile.TemporaryDirectory() as tmp, \
             patch("shared.base_module.BusClient"), \
             patch("modules.diagnostic.boot.sentinel.get_user_config_dir", return_value=pathlib.Path(tmp)), \
             patch("backend.modules.diagnostic.boot.sentinel.get_user_config_dir", return_value=pathlib.Path(tmp)):
            module = DiagnosticModule()
            module.publish = MagicMock()
            mock_ws = AsyncMock()
            module.ws_clients.add(mock_ws)

            fake_ev = {
                "platform": "linux",
                "boot_id": "boot-ws",
                "previous_boot_id": None,
                "collected_at": "2026-12-30T16:00:00Z",
                "privileged_helper_used": False,
                "os_clean_shutdown": False,
                "dmi_bios": {},
                "power_snapshot": {},
                "sources": [],
            }
            with patch("backend.modules.diagnostic.main.collect_evidence", return_value=fake_ev):
                await module._execute_boot_scan()

            ws_msgs = [json.loads(call.args[0]) for call in mock_ws.send_str.call_args_list]
            self.assertTrue(any(m.get("type") == "boot_report_ready" and m.get("ready") is True for m in ws_msgs))

            # Verify dismiss broadcasts boot_report_dismissed over WS
            mock_ws.send_str.reset_mock()
            dreq = make_mocked_request("POST", "/boot/dismiss")
            dreq.json = AsyncMock(return_value={"incident_id": module._boot_report["incident_id"]})
            await module._handle_post_boot_dismiss(dreq)
            dismiss_msgs = [json.loads(call.args[0]) for call in mock_ws.send_str.call_args_list]
            self.assertTrue(any(
                m.get("type") == "boot_report_dismissed"
                and m.get("incident_id") == module._boot_report["incident_id"]
                for m in dismiss_msgs
            ))

            # Verify _handle_ws initial_status includes boot_report
            fake_ws = MagicMock()
            fake_ws.prepare = AsyncMock()
            fake_ws.send_str = AsyncMock()
            fake_ws.__aiter__ = lambda self_ws: self_ws
            fake_ws.__anext__ = AsyncMock(side_effect=StopAsyncIteration)
            with patch("backend.modules.diagnostic.main.web.WebSocketResponse", return_value=fake_ws):
                await module._handle_ws(make_mocked_request("GET", "/ws"))
            init_msg = json.loads(fake_ws.send_str.call_args.args[0])
            self.assertEqual(init_msg["type"], "initial_status")
            self.assertTrue(init_msg["boot_report"]["ready"])
            self.assertTrue(init_msg["boot_report"]["dismissed"])

            # Verify setup() schedules scan task and teardown() cancels it
            module2 = DiagnosticModule()
            module2.config["boot_diag_enabled"] = False
            await module2.setup()
            self.assertIsNone(module2._boot_scan_task)

            mock_scan_task = MagicMock()
            mock_scan_task.done.return_value = False
            module2._boot_scan_task = mock_scan_task
            await module2.teardown()
            mock_scan_task.cancel.assert_called_once()

    async def test_rescan_dedupes_history_key_and_export_snapshots_report(self):
        import json
        import pathlib
        import tempfile
        from aiohttp.test_utils import make_mocked_request
        from backend.modules.diagnostic.boot.sentinel import record_boot_summary

        with tempfile.TemporaryDirectory() as tmp, \
             patch("shared.base_module.BusClient"), \
             patch("modules.diagnostic.boot.sentinel.get_user_config_dir", return_value=pathlib.Path(tmp)), \
             patch("backend.modules.diagnostic.boot.sentinel.get_user_config_dir", return_value=pathlib.Path(tmp)):
            # Seed history with 1 existing unclean entry for boot-prev + 1 for boot-older
            record_boot_summary("boot-older", False, True, "unclean_os", config_dir=pathlib.Path(tmp))
            record_boot_summary("boot-prev", False, True, "unclean_os", config_dir=pathlib.Path(tmp))

            module = DiagnosticModule()
            module.publish = MagicMock()
            fake_ev = {
                "platform": "linux",
                "boot_id": "boot-cur",
                "previous_boot_id": "boot-prev",
                "collected_at": "2026-12-30T16:00:00Z",
                "privileged_helper_used": False,
                "os_clean_shutdown": False,
                "dmi_bios": {},
                "power_snapshot": {},
                "sources": [],
            }
            with patch("backend.modules.diagnostic.main.collect_evidence", return_value=fake_ev):
                await module._execute_boot_scan()

            rule_ids = {f["rule_id"] for f in module._boot_report["findings"]}
            self.assertNotIn("repeated_unclean_boots", rule_ids)

            # Mutate _boot_report mid-export; filename and ZIP must both reflect snapshotted report
            orig_report = module._boot_report
            module._boot_report = dict(orig_report, boot_id="snap-1111")
            module._boot_evidence = dict(fake_ev, boot_id="snap-1111")
            captured_reports = []

            def _fake_zip(rep, ev, st):
                captured_reports.append(rep["boot_id"])
                return b"PK\x03\x04zip"

            async def _swap_to_thread(fn, *args, **kwargs):
                if getattr(fn, "__name__", "") == "load_state":
                    module._boot_report = dict(orig_report, boot_id="new-9999")
                return fn(*args, **kwargs)

            with patch("backend.modules.diagnostic.main.build_diagnostic_zip", side_effect=_fake_zip), \
                 patch("backend.modules.diagnostic.main.asyncio.to_thread", side_effect=_swap_to_thread):
                zresp = await module._handle_get_boot_export_zip(make_mocked_request("GET", "/boot/export.zip"))

            self.assertEqual(captured_reports, ["snap-1111"])
            self.assertIn("nemo-boot-diag-snap-111-", zresp.headers.get("Content-Disposition", ""))


if __name__ == "__main__":
    unittest.main()
