"""Synthetic-data tests only. Never reads real health data, credentials or network."""
import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import healthsync_server as mcp
import local_sync as local
from cache_security import CacheError, read_file


class LocalSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name).resolve()
        self.old_dir = mcp.DATA_DIR
        mcp.DATA_DIR = self.directory
        self.environment = patch.dict(os.environ, {
            "HEALTHSYNC_CACHE_CONSENT": "yes", "HEALTHSYNC_OWNER_ID": "synthetic-owner",
            "HEALTHSYNC_ENCRYPTION_KEY": base64.b64encode(os.urandom(32)).decode(),
            "HEALTHSYNC_ALLOWED_TYPES": "steps,heartRate,sleepAnalysis",
        })
        self.environment.start()

    def tearDown(self):
        mcp.DATA_DIR = self.old_dir
        self.environment.stop()
        self.tmp.cleanup()

    def sample(self, identifier="one", metric="steps", value=20):
        return {"id": identifier, "type": metric, "value": value, "unit": "count",
                "startDate": "2026-01-01T08:00:00Z", "endDate": "2026-01-01T08:01:00Z"}

    def page(self, samples, more=False):
        return {"status": "ok", "hasMore": more, "samples": samples}

    def test_numeric_local_addresses_only(self):
        for host in ("192.168.1.2", "10.1.2.3", "172.31.0.1", "169.254.1.2", "[fe80::1%25en0]", "127.0.0.1"):
            local.validate_host(host)
        for host in ("8.8.8.8", "10.attacker.example", "192.168.1.2.evil", "172.32.1.1", "example.com", "192.168.999.1", "::ffff:8.8.8.8"):
            with self.assertRaises(local.SyncError):
                local.validate_host(host)

    def test_paginated_complete_file_and_permissions(self):
        first, second = self.sample(), self.sample("two", value=30)
        with patch.object(local, "check_setup"), patch.object(local, "read_page", side_effect=[self.page([first], True), self.page([first, second])]) as read:
            result = local.sync(1, ["steps"], directory=self.directory)
        self.assertEqual(result["samplesWritten"], 2)
        self.assertEqual(read.call_args_list[1].args[4], 1)
        obj = read_file(next(self.directory.glob("????-??-??-steps.json")))
        self.assertEqual(len(obj["samples"]), 2)
        self.assertEqual(next(self.directory.glob("????-??-??-steps.json")).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)

    def test_repeat_sync_replaces_not_appends(self):
        with patch.object(local, "check_setup"), patch.object(local, "read_page", return_value=self.page([self.sample()])):
            local.sync(1, ["steps"], directory=self.directory)
            local.sync(1, ["steps"], directory=self.directory)
        self.assertEqual(len(mcp.collect_samples(mcp.load_files())), 1)

    def test_failure_preserves_previous_complete_cache(self):
        with patch.object(local, "check_setup"), patch.object(local, "read_page", return_value=self.page([self.sample()])):
            local.sync(1, ["steps"], directory=self.directory)
        with patch.object(local, "check_setup"), patch.object(local, "read_page", side_effect=[self.page([self.sample("two")], True), local.SyncError("offline")]):
            with self.assertRaises(local.SyncError):
                local.sync(1, ["steps"], directory=self.directory)
        self.assertEqual(mcp.collect_samples(mcp.load_files())[0]["id"], "one")
        self.assertEqual(mcp.sync_status()["status"], "failed")

    def test_ambiguous_empty_result_does_not_erase_known_data(self):
        with patch.object(local, "check_setup"), patch.object(local, "read_page", return_value=self.page([self.sample()])):
            local.sync(1, ["steps"], directory=self.directory)
        with patch.object(local, "check_setup"), patch.object(local, "read_page", return_value=self.page([])):
            with self.assertRaises(local.SyncError):
                local.sync(1, ["steps"], directory=self.directory)
        self.assertEqual(len(mcp.collect_samples(mcp.load_files())), 1)
        self.assertEqual(mcp.sync_status()["status"], "failed")

    def test_empty_page_cannot_loop_forever(self):
        with patch.object(local, "check_setup"), patch.object(local, "read_page", return_value=self.page([], True)):
            with self.assertRaises(local.SyncError):
                local.sync(1, ["steps"], directory=self.directory)
        self.assertEqual(mcp.load_files(), [])

    def test_missing_pagination_rejected(self):
        fake = type("Result", (), {"returncode": 0, "stdout": '{"status":"ok","samples":[]}'})()
        with patch.object(local.subprocess, "run", return_value=fake):
            with self.assertRaises(local.SyncError):
                local.read_page(Path("unused"), "start", "end", "steps", 0, time.monotonic() + 10)

    def test_malformed_page_rejected(self):
        for value in (float("nan"), True, "bad"):
            fake = type("Result", (), {"returncode": 0, "stdout": json.dumps(self.page([self.sample(value=value)]))})()
            with patch.object(local.subprocess, "run", return_value=fake):
                with self.assertRaises(local.SyncError):
                    local.read_page(Path("unused"), "start", "end", "steps", 0, time.monotonic() + 10)

    def test_query_dates_and_limits(self):
        for args in ({"limit": -1}, {"limit": True}, {"start": "bad"}, {"start": "2026-01-02", "end": "2026-01-01"}):
            response = mcp.handle_request({"id": 1, "method": "tools/call", "params": {"name": "get_health_data", "arguments": args}})
            self.assertTrue(response["result"]["isError"])

    def test_sleep_category_not_summed_and_mixed_units_not_merged(self):
        rows = [self.sample("sleep", "sleepAnalysis", 3), self.sample("step1"), dict(self.sample("step2"), unit="other")]
        with patch.object(mcp, "load_files", return_value=[{"type": "test", "samples": rows}]):
            result = json.loads(mcp.tool_health_data_summary({}))["types"]
        self.assertNotIn("average", result["sleepAnalysis"])
        self.assertNotIn("rawSampleSum", result["steps"])

    def test_stdio_protocol(self):
        response = mcp.handle_request({"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(response["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(len(mcp.handle_request({"id": 2, "method": "tools/list"})["result"]["tools"]), 4)
        self.assertIsNone(mcp.handle_request({"method": "notifications/initialized"}))
        self.assertEqual(mcp.handle_request([])["error"]["code"], -32600)

    def test_no_data_is_not_fabricated(self):
        result = json.loads(mcp.tool_list_available_data({}))
        self.assertEqual(result["totalSamples"], 0)
        self.assertEqual(result["sync"]["status"], "not_synced")

    def test_explicit_clear_cache_and_no_automatic_delete(self):
        path = self.directory / "2026-01-01-steps.json"
        local.atomic_json(path, {"samples": [self.sample()]})
        with self.assertRaises(local.SyncError):
            local.clear_cache(self.directory)
        self.assertTrue(path.exists())
        result = local.clear_cache(self.directory, confirmed=True)
        self.assertEqual(result["clearedFiles"], 1)
        self.assertFalse(path.exists())

    def test_cache_encryption_and_owner_binding(self):
        path = self.directory / "test.json"
        local.atomic_json(path, {"sensitive": "synthetic-private-value"})
        self.assertNotIn(b"synthetic-private-value", path.read_bytes())
        self.assertEqual(read_file(path)["sensitive"], "synthetic-private-value")
        with patch.dict(os.environ, {"HEALTHSYNC_OWNER_ID": "other"}):
            with self.assertRaises(CacheError):
                read_file(path)
        with patch.dict(os.environ, {"HEALTHSYNC_ENCRYPTION_KEY": base64.b64encode(os.urandom(32)).decode()}):
            with self.assertRaises(CacheError):
                read_file(path)

    def test_plaintext_not_auto_loaded_or_overwritten(self):
        path = self.directory / "test.json"
        original = '{"samples":[]}'
        path.write_text(original)
        with self.assertRaises(CacheError):
            local.atomic_json(path, {"samples": []})
        self.assertEqual(path.read_text(), original)

    def test_authorization_and_query_window(self):
        with patch.dict(os.environ, {"HEALTHSYNC_CACHE_CONSENT": "no"}):
            with self.assertRaises(CacheError):
                mcp.load_files()
        with self.assertRaises(ValueError):
            mcp.load_files(types=["weight"])
        with self.assertRaises(ValueError):
            mcp.load_files("2020-01-01", "2020-03-01")

    def test_network_exact_endpoint_authorization(self):
        fake_config = '{"host":"10.1.2.3","port":8443}'
        with patch.object(Path, "is_file", return_value=True), patch.object(local.os, "access", return_value=True), patch.object(Path, "read_text", return_value=fake_config):
            with patch.dict(os.environ, {"HEALTHSYNC_ALLOW_PHONE_SYNC": "no", "HEALTHSYNC_PAIRED_HOST": "10.1.2.3"}):
                with self.assertRaises(local.SyncError):
                    local.check_setup(Path("synthetic-cli"))
            with patch.dict(os.environ, {"HEALTHSYNC_ALLOW_PHONE_SYNC": "yes", "HEALTHSYNC_PAIRED_HOST": "10.1.2.4"}):
                with self.assertRaises(local.SyncError):
                    local.check_setup(Path("synthetic-cli"))
            with patch.dict(os.environ, {"HEALTHSYNC_ALLOW_PHONE_SYNC": "yes", "HEALTHSYNC_PAIRED_HOST": "10.1.2.3"}):
                local.check_setup(Path("synthetic-cli"))


if __name__ == "__main__":
    unittest.main()
