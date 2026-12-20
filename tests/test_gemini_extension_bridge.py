import threading
import time
import unittest
import json
import http.client
from unittest.mock import Mock, patch

from services.gemini_extension_bridge import (
    GeminiCommand,
    GeminiExtensionBridge,
    GeminiResult,
    GeminiResultStatus,
    GeminiBridgeHTTPServer,
    classify_gemini_failure,
    GeminiFailure,
)


class GeminiExtensionBridgeTests(unittest.TestCase):
    def test_foreground_failure_keeps_stage_and_api_cause_in_log(self):
        bridge = GeminiExtensionBridge()
        server = GeminiBridgeHTTPServer(bridge, port=0)
        server.start()
        try:
            with patch("services.gemini_extension_bridge.logger.log") as log:
                conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=2)
                conn.request("POST", "/v1/event", json.dumps({
                    "type": "FOREGROUND_FAILED", "rid": "focus-test", "tabId": 7,
                    "error": "gemini_foreground_unavailable", "stage": "activate_tab",
                    "detail": "Tabs cannot be edited right now",
                    "tabActive": True, "windowFocused": False,
                    "documentFocused": False, "visibilityState": "hidden", "activationAttempts": 2,
                    "focusPhase": "before_submit", "pendingApi": "windows.update:focus",
                    "focusTrace": "12ms:window:none | 50ms:activation:1:ack",
                }), {"Content-Type": "application/json"})
                response = conn.getresponse()
                response.read()
                conn.close()
                self.assertEqual(response.status, 200)
                messages = [call.args[0] for call in log.call_args_list]
                diagnostic = next(message for message in messages if "FOREGROUND_FAILED" in message)
                self.assertIn('"stage": "activate_tab"', diagnostic)
                self.assertIn("Tabs cannot be edited", diagnostic)
                self.assertIn('"windowFocused": false', diagnostic)
                self.assertIn('"activationAttempts": 2', diagnostic)
                self.assertIn('"focusPhase": "before_submit"', diagnostic)
                self.assertIn('"pendingApi": "windows.update:focus"', diagnostic)
                self.assertIn("12ms:window:none", diagnostic)
        finally:
            server.stop()

    def test_diagnostic_tab_target_is_optional_and_validated(self):
        from dataclasses import replace
        command = GeminiCommand.create("diagnostic", 1, "test")
        self.assertNotIn("targetTabId", command.to_json())
        self.assertEqual(replace(command, target_tab_id=123).to_json()["targetTabId"], 123)
        for invalid in (True, 0, -1, "123", 2**53):
            with self.assertRaises(ValueError):
                replace(command, target_tab_id=invalid).to_json()

    def test_live_status_tracks_heartbeat_without_starting_work(self):
        from unittest.mock import MagicMock
        from ui.main_window import MainWindow
        from services.gemini_extension_bridge import GeminiPreflight
        window = MagicMock()
        window._ui_notifications_closed = False
        for state, text in (("ready", "연결됨"), ("auth_required", "로그인"), ("heartbeat_stale", "끊김")):
            window.gemini_extension_bridge.preflight.return_value = GeminiPreflight(state == "ready", state)
            MainWindow._refresh_gemini_status(window)
            self.assertIn(text, window.gemini_live_label.configure.call_args.kwargs["text"])
        window.gemini_web_enabled_var.get.return_value = False
        MainWindow._refresh_gemini_status(window)
        self.assertEqual(window.gemini_extension_bridge.preflight.call_count, 3)
        window.gemini_extension_bridge.publish.assert_not_called()
        window.gemini_bridge_server.start.assert_not_called()

    def test_preflight_never_starts_server_while_reading_status(self):
        bridge = GeminiExtensionBridge()
        bridge.bridge_server_started = False
        bridge.server = Mock()
        self.assertFalse(bridge.preflight().ready)
        bridge.server.start.assert_not_called()

    def test_send_diagnostics_preserve_focus_fields_in_python_log(self):
        bridge = GeminiExtensionBridge()
        server = GeminiBridgeHTTPServer(bridge, port=0)
        server.start()
        try:
            with patch("services.gemini_extension_bridge.logger.log") as log:
                conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=2)
                conn.request("POST", "/v1/event", json.dumps({
                    "type": "SEND_COMMIT_UNKNOWN", "rid": "focus-test",
                    "visibilityState": "hidden", "documentFocused": False,
                }), {"Content-Type": "application/json"})
                response = conn.getresponse()
                response.read()
                conn.close()
                self.assertEqual(response.status, 200)
                messages = [call.args[0] for call in log.call_args_list]
                diag = next(message for message in messages if "SEND_COMMIT_UNKNOWN" in message)
                self.assertIn('"visibilityState": "hidden"', diag)
                self.assertIn('"documentFocused": false', diag)
        finally:
            server.stop()

    def test_preflight_requires_fresh_ready_heartbeat(self):
        bridge = GeminiExtensionBridge(expected_extension_version="13.2.3", expected_build_id="13.2.3-r3")
        self.assertFalse(bridge.preflight().ready)
        self.assertEqual(bridge.preflight().status, "heartbeat_never_received")
        bridge.record_heartbeat("ready", "Gemini", "https://gemini.google.com/app", "13.2.3", "13.2.3-r3", 3, 2)
        self.assertTrue(bridge.preflight().ready)
        self.assertEqual(bridge.preflight().status, "ready")

    def test_gem_conn_001_server_unavailable(self):
        bridge = GeminiExtensionBridge()
        bridge.bridge_server_started = False
        bridge.bridge_server_error = "Address already in use"
        pf = bridge.preflight()
        self.assertFalse(pf.ready)
        self.assertEqual(pf.status, "bridge_port_in_use")

    def test_gem_conn_002_heartbeat_never_received(self):
        bridge = GeminiExtensionBridge()
        pf = bridge.preflight()
        self.assertFalse(pf.ready)
        self.assertEqual(pf.status, "heartbeat_never_received")

    def test_gem_conn_003_heartbeat_stale(self):
        bridge = GeminiExtensionBridge()
        bridge.record_heartbeat("ready", "Gemini", "https://gemini.google.com/app", "13.2.3", "13.2.3-r3", 3, 2)
        bridge._heartbeat_at = time.time() - 50.0
        pf = bridge.preflight()
        self.assertFalse(pf.ready)
        self.assertEqual(pf.status, "heartbeat_stale")

    def test_gem_conn_004_extension_version_mismatch(self):
        bridge = GeminiExtensionBridge(expected_extension_version="13.2.3")
        bridge.record_heartbeat("ready", "Gemini", "https://gemini.google.com/app", "13.2.0", "13.2.3-r3", 3, 2)
        pf = bridge.preflight()
        self.assertFalse(pf.ready)
        self.assertEqual(pf.status, "extension_version_mismatch")

    def test_gem_conn_005_extension_identity_mismatch(self):
        bridge = GeminiExtensionBridge(expected_extension_version="13.2.3", expected_build_id="13.2.3-r3")
        bridge.record_heartbeat("ready", "Gemini", "https://gemini.google.com/app", "13.2.3", "wrong-build", 3, 2)
        pf = bridge.preflight()
        self.assertFalse(pf.ready)
        self.assertEqual(pf.status, "extension_identity_mismatch")

    def test_gem_conn_006_auth_required(self):
        bridge = GeminiExtensionBridge(expected_extension_version="13.2.3", expected_build_id="13.2.3-r3")
        bridge.record_heartbeat("auth_required", "Gemini", "https://gemini.google.com/app", "13.2.3", "13.2.3-r3", 3, 2)
        pf = bridge.preflight()
        self.assertFalse(pf.ready)
        self.assertEqual(pf.status, "auth_required")

    def test_gem_conn_007_dom_unsupported(self):
        bridge = GeminiExtensionBridge(expected_extension_version="13.2.3", expected_build_id="13.2.3-r3")
        bridge.record_heartbeat("dom_unsupported", "Gemini", "https://gemini.google.com/app", "13.2.3", "13.2.3-r3", 3, 2)
        pf = bridge.preflight()
        self.assertFalse(pf.ready)
        self.assertEqual(pf.status, "dom_unsupported")

    def test_gem_conn_008_await_ready_grace_success(self):
        bridge = GeminiExtensionBridge(expected_extension_version="13.2.3", expected_build_id="13.2.3-r3")

        def delayed_heartbeat():
            time.sleep(0.2)
            bridge.record_heartbeat("ready", "Gemini", "https://gemini.google.com/app", "13.2.3", "13.2.3-r3", 3, 2)

        threading.Thread(target=delayed_heartbeat, daemon=True).start()
        pf = bridge.await_ready(timeout=1.0)
        self.assertTrue(pf.ready)
        self.assertEqual(pf.status, "ready")

    def test_claimed_and_completed_command_is_not_replayed(self):
        bridge = GeminiExtensionBridge()
        command = GeminiCommand.create("post:claim", 1, "prompt")
        bridge.publish(command)
        self.assertTrue(bridge.claim_command(command.request_id, "tab-a"))
        self.assertFalse(bridge.claim_command(command.request_id, "tab-b"))
        self.assertIsNone(bridge.current_command())
        bridge.submit_result(GeminiResult(command.request_id, command.post_key, command.navigation_version, GeminiResultStatus.COMPLETED, "ok"))
        self.assertIsNone(bridge.current_command())

    def test_stale_result_cannot_complete_new_request(self):
        bridge = GeminiExtensionBridge()
        command = GeminiCommand.create("post:1", 3, "prompt")
        bridge.publish(command)
        bridge.claim_command(command.request_id, "test_claimant")
        bridge.submit_result(GeminiResult("old", "post:0", 2, GeminiResultStatus.COMPLETED, "wrong"))
        self.assertIsNone(bridge.wait_for_result(command, timeout=0.02))
        bridge.submit_result(GeminiResult(command.request_id, command.post_key, 2, GeminiResultStatus.COMPLETED, "wrong nav"))
        self.assertIsNone(bridge.wait_for_result(command, timeout=0.02))
        bridge.submit_result(GeminiResult(command.request_id, command.post_key, 3, GeminiResultStatus.COMPLETED, "right"))
        result = bridge.wait_for_result(command, timeout=0.1)
        self.assertEqual(result.text, "right")

    def test_failure_result_is_returned_without_local_fallback(self):
        bridge = GeminiExtensionBridge()
        command = GeminiCommand.create("post:2", 1, "prompt")
        bridge.publish(command)
        bridge.submit_result(GeminiResult(command.request_id, command.post_key, 1, GeminiResultStatus.AUTH_REQUIRED, "", "login"))
        result = bridge.wait_for_result(command, timeout=0.1)
        self.assertEqual(result.status, GeminiResultStatus.AUTH_REQUIRED)

    def test_http_server_is_loopback_without_extra_pairing_step(self):
        bridge = GeminiExtensionBridge()
        server = GeminiBridgeHTTPServer(bridge, port=0)
        server.start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=1)
            connection.request("GET", "/v1/status")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            payload = json.loads(response.read().decode("utf-8"))
            connection.close()
            self.assertFalse(payload["ready"])
            self.assertEqual(payload["status"], "heartbeat_never_received")
        finally:
            server.stop()

    def test_http_server_cors_headers_and_options_204(self):
        bridge = GeminiExtensionBridge()
        server = GeminiBridgeHTTPServer(bridge, port=0)
        server.start()
        try:
            # 1. OPTIONS preflight
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=1)
            conn.request("OPTIONS", "/v1/status")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 204)
            self.assertEqual(resp.getheader("Access-Control-Allow-Origin"), "*")
            self.assertIn("OPTIONS", resp.getheader("Access-Control-Allow-Methods", ""))
            conn.close()

            # 2. GET headers
            conn2 = http.client.HTTPConnection("127.0.0.1", server.port, timeout=1)
            conn2.request("GET", "/v1/status")
            resp2 = conn2.getresponse()
            self.assertEqual(resp2.status, 200)
            self.assertIn("no-store", resp2.getheader("Cache-Control", ""))
            self.assertEqual(resp2.getheader("Access-Control-Allow-Origin"), "*")
            conn2.close()
        finally:
            server.stop()


    def test_bridge_port_conflict_identifies_existing_nfa_and_recovers_after_release(self):
        owner_bridge = GeminiExtensionBridge()
        owner_server = GeminiBridgeHTTPServer(owner_bridge, port=0)
        owner_server.start()
        contender_bridge = GeminiExtensionBridge()
        contender_server = GeminiBridgeHTTPServer(contender_bridge, port=owner_server.port)
        try:
            with self.assertRaises(OSError):
                contender_server.start(bind_attempts=1, bind_retry_delay=0)
            self.assertFalse(contender_bridge.bridge_server_started)
            self.assertIn("existing_nfa_bridge", contender_bridge.bridge_server_error)

            diag = contender_server.diagnose_port_conflict()
            self.assertEqual(diag["kind"], "existing_nfa_bridge")
            self.assertEqual(diag["existing"].get("bridgeSessionId"), owner_bridge.bridge_session_id)

            owner_server.stop()
            contender_server.start(bind_attempts=5, bind_retry_delay=0.05)
            self.assertTrue(contender_bridge.bridge_server_started)

            conn = http.client.HTTPConnection("127.0.0.1", contender_server.port, timeout=1)
            conn.request("GET", "/v1/status")
            resp = conn.getresponse()
            payload = json.loads(resp.read().decode("utf-8"))
            conn.close()
            self.assertEqual(resp.status, 200)
            self.assertEqual(payload.get("bridgeSessionId"), contender_bridge.bridge_session_id)
        finally:
            owner_server.stop()
            contender_server.stop()

    def test_classify_gemini_failure_pre_dispatch(self):
        for code in ["send_not_ready", "prompt_exact_readback_failed", "prompt_editor_changed_before_send", "fresh_chat_not_verified", "bridge_not_started"]:
            failure = classify_gemini_failure("failed", code, dispatch_attempted=False, click_count=0)
            self.assertEqual(failure.phase, "PRE_DISPATCH", f"Failed for {code}")
            self.assertTrue(failure.retry_safe, f"Should be retry_safe for {code}")
            self.assertEqual(failure.click_count, 0, f"Click count should be 0 for {code}")

        dom_fail = classify_gemini_failure("dom_unsupported", "")
        self.assertEqual(dom_fail.phase, "UNKNOWN")
        self.assertFalse(dom_fail.retry_safe)
        self.assertIsNone(dom_fail.click_count)

    def test_classify_gemini_failure_dispatched(self):
        for code in ["send_dispatch_unconfirmed", "send_commit_unknown"]:
            failure = classify_gemini_failure("failed", code, dispatch_attempted=True, click_count=1)
            self.assertEqual(failure.phase, "DISPATCHED", f"Failed for {code}")
            self.assertFalse(failure.retry_safe, f"Should NOT be retry_safe for {code}")
            self.assertEqual(failure.click_count, 1, f"Click count should be 1 for {code}")

    def test_classify_gemini_failure_committed(self):
        for code in ["send_state_lost", "post_dispatch_uncommitted_suspected"]:
            failure = classify_gemini_failure("failed", code, dispatch_attempted=True, click_count=1, ui_committed=True)
            self.assertEqual(failure.phase, "UI_COMMITTED", f"Failed for {code}")
            self.assertFalse(failure.retry_safe, f"Should NOT be retry_safe for {code}")
            self.assertEqual(failure.click_count, 1, f"Click count should be 1 for {code}")

    def test_classify_gemini_failure_response(self):
        for code in ["response_turn_not_found", "response_stalled", "response_stream_no_text", "timeout"]:
            failure = classify_gemini_failure("timeout", code)
            self.assertEqual(failure.phase, "UNKNOWN", f"Failed for {code}")
            self.assertFalse(failure.retry_safe, f"Should NOT be retry_safe for {code}")
            self.assertIsNone(failure.click_count)

    def test_failure_names_do_not_prove_no_dispatch(self):
        for status in ("failed", "ready", "dom_unsupported"):
            self.assertFalse(classify_gemini_failure(status, "send_not_ready").retry_safe)
            self.assertFalse(classify_gemini_failure(status, "send_not_ready", dispatch_attempted=True, click_count=1).retry_safe)


if __name__ == "__main__":
    unittest.main()
