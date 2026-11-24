"""Offline synthetic tests; no device, clipboard, Keychain or network access."""
import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import usb_autosync as usb
from cache_security import read_file


class USBTests(unittest.TestCase):
    def test_endpoint_requires_pull_mode_exact_whitelist_and_private_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            directory = home / ".healthsync"
            directory.mkdir(mode=0o700)
            path = directory / "config.json"
            host = "[fe80::1%25en9]"
            path.write_text(json.dumps({"host": host, "port": 1234}))
            path.chmod(0o600)
            env = {"HEALTHSYNC_DELIVERY_MODE": "pull", "HEALTHSYNC_PAIRED_HOST": host}
            with patch.object(Path, "home", return_value=home), patch.dict(os.environ, env):
                self.assertEqual(usb.paired_endpoint()[1:], ("fe80::1", "en9"))
                for key, value in [("HEALTHSYNC_DELIVERY_MODE", "push"),
                                   ("HEALTHSYNC_PAIRED_HOST", "[fe80::2%25en9]")]:
                    with patch.dict(os.environ, {key: value}), self.assertRaises(usb.USBError):
                        usb.paired_endpoint()
                path.chmod(0o644)
                with self.assertRaises(usb.USBError):
                    usb.paired_endpoint()
                path.chmod(0o600)
                target = directory / "other.json"
                path.rename(target)
                path.symlink_to(target)
                with self.assertRaises(usb.USBError):
                    usb.paired_endpoint()

    def test_only_phone_usb_ncm_interfaces(self):
        tree = {"IORegistryEntryChildren": [
            {"IOObjectClass": "IOUSBHostDevice", "IORegistryEntryName": "iPhone",
             "IORegistryEntryChildren": [{"IOObjectClass": "AppleUSBNCMData",
                "IORegistryEntryChildren": [{"BSD Name": "en9"}]}]},
            {"IOObjectClass": "IOUSBHostDevice", "IORegistryEntryName": "OtherDevice",
             "IORegistryEntryChildren": [{"IOObjectClass": "AppleUSBNCMData",
                "IORegistryEntryChildren": [{"BSD Name": "en7"}]}]},
            {"BSD Name": "en0"},
        ]}
        self.assertEqual(usb.usb_interfaces(tree), {"en9"})
        self.assertEqual(usb.usb_interfaces([tree]), {"en9"})

    def test_discovery_only_exact_interface_and_address(self):
        browse = "20:00:00 Add 2 33 local. _healthsync._tcp. MyPhone\n20:00:00 Add 2 14 local. _healthsync._tcp. WiFi"
        self.assertEqual(usb.browse_names(browse, 33), ["MyPhone"])
        self.assertEqual(usb.resolved_service("can be reached at phone.local.:56423 (interface 33)", 33),
                         ("phone.local.", 56423))
        self.assertIsNone(usb.resolved_service("can be reached at phone.local.:56423 (interface 14)", 33))
        good = "20:00:00 Add 2 33 phone.local. fe80::1%en9 120"
        self.assertTrue(usb.addresses_match(good, "fe80::1", 33, "en9"))
        for bad in [good.replace(" 33 ", " 14 "), good.replace("fe80::1", "fe80::2"),
                    good.replace("%en9", "%en0")]:
            self.assertFalse(usb.addresses_match(bad, "fe80::1", 33, "en9"))

    def test_port_discovery_never_uses_wifi(self):
        outputs = ["20:00:00 Add 2 33 local. _healthsync._tcp. Phone",
                   "can be reached at phone.local.:1234 (interface 33)",
                   "20:00:00 Add 2 33 phone.local. fe80::1%en9 120"]
        with patch.object(usb.socket, "if_nametoindex", return_value=33), \
             patch.object(usb, "dns_query", side_effect=outputs) as query:
            self.assertEqual(usb.discover_port("fe80::1", "en9"), 1234)
            self.assertTrue(all(call.args[0][:2] == ["-i", "en9"] for call in query.call_args_list))

    def test_401_requires_pairing_not_automatic_new_token(self):
        result = SimpleNamespace(returncode=1, stderr="Request failed with HTTP 401", stdout="secret")
        with patch.object(usb.subprocess, "run", return_value=result) as run:
            with self.assertRaisesRegex(usb.USBError, "pairing_required"):
                usb.reconnect(Path("synthetic-cli"), 1234)
            self.assertEqual(run.call_args.args[0], ["synthetic-cli", "reconnect-port", "--port", "1234"])

    def test_reconnect_does_not_forward_response_body(self):
        result = SimpleNamespace(returncode=1, stderr="PRIVATE-RESPONSE", stdout="PRIVATE-SAMPLE")
        with patch.object(usb.subprocess, "run", return_value=result), \
             self.assertRaisesRegex(usb.USBError, "^connection_failed$"):
            usb.reconnect(Path("synthetic-cli"), 1234)

    def test_no_usb_does_not_connect_or_sync(self):
        with patch.object(usb, "require_access"), patch.object(usb, "cipher"), \
             patch.object(usb, "check_setup"), \
             patch.object(usb, "paired_endpoint", return_value=({}, "fe80::1", "en9")), \
             patch.object(usb, "connected_usb_interfaces", return_value={"en0"}), \
             patch.object(usb, "discover_port") as discover, patch.object(usb, "sync") as sync:
            result = usb.cycle(Path("synthetic-cli"), ["steps"], Path("unused"))
            self.assertEqual(result["status"], "waiting_usb")
            discover.assert_not_called()
            sync.assert_not_called()

    def test_phone_not_sharing_does_not_sync(self):
        with patch.object(usb, "require_access"), patch.object(usb, "cipher"), \
             patch.object(usb, "check_setup"), \
             patch.object(usb, "paired_endpoint", return_value=({}, "fe80::1", "en9")), \
             patch.object(usb, "connected_usb_interfaces", return_value={"en9"}), \
             patch.object(usb, "discover_port", return_value=None), patch.object(usb, "sync") as sync:
            self.assertEqual(usb.cycle(Path("cli"), ["steps"], Path("unused"))["status"], "waiting_phone")
            sync.assert_not_called()

    def test_unplug_after_discovery_does_not_authenticate(self):
        with patch.object(usb, "require_access"), patch.object(usb, "cipher"), \
             patch.object(usb, "check_setup"), \
             patch.object(usb, "paired_endpoint", return_value=({}, "fe80::1", "en9")), \
             patch.object(usb, "connected_usb_interfaces", side_effect=[{"en9"}, set()]), \
             patch.object(usb, "discover_port", return_value=1234), \
             patch.object(usb, "reconnect") as reconnect, patch.object(usb, "sync") as sync:
            self.assertEqual(usb.cycle(Path("cli"), ["steps"], Path("unused"))["status"], "waiting_usb")
            reconnect.assert_not_called()
            sync.assert_not_called()

    def test_state_is_encrypted_and_contains_no_sample_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp).resolve()
            env = {"HEALTHSYNC_OWNER_ID": "synthetic-owner", "HEALTHSYNC_CACHE_CONSENT": "yes",
                   "HEALTHSYNC_ALLOWED_TYPES": "steps",
                   "HEALTHSYNC_ENCRYPTION_KEY": base64.b64encode(os.urandom(32)).decode()}
            with patch.dict(os.environ, env), patch.object(usb, "data_dir", return_value=directory), \
                 patch.object(usb, "cycle", return_value={"status": "ok", "samplesWritten": 17}):
                state = usb.run_once(["steps"])
                path = directory / usb.STATUS_FILE
                self.assertEqual(read_file(path)["samplesWritten"], 17)
                self.assertNotIn(b"samplesWritten", path.read_bytes())
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(state["metrics"], ["steps"])
                with self.assertRaises(usb.USBError):
                    usb.run_once(["heartRate"])

    def test_success_syncs_only_selected_metrics(self):
        with patch.object(usb, "require_access"), patch.object(usb, "cipher"), \
             patch.object(usb, "check_setup"), \
             patch.object(usb, "paired_endpoint", return_value=({}, "fe80::1", "en9")), \
             patch.object(usb, "connected_usb_interfaces", return_value={"en9"}), \
             patch.object(usb, "discover_port", return_value=1234), \
             patch.object(usb, "reconnect") as reconnect, \
             patch.object(usb, "sync", return_value={"filesWritten": 1, "samplesWritten": 17,
                                                    "completedAt": "synthetic-time"}) as sync:
            state = usb.cycle(Path("cli"), ["steps"], Path("unused"))
            self.assertEqual(state["status"], "ok")
            reconnect.assert_called_once_with(Path("cli"), 1234)
            self.assertEqual(sync.call_args.kwargs["types"], ["steps"])
            self.assertEqual(sync.call_args.kwargs["days"], 1)


    def test_sleep_uses_two_days_and_steps_uses_today(self):
        result = {"filesWritten": 2, "samplesWritten": 4}
        with patch.object(usb, "require_access"), patch.object(usb, "cipher"), \
             patch.object(usb, "check_setup"), \
             patch.object(usb, "paired_endpoint", return_value=({}, "fe80::1", "en9")), \
             patch.object(usb, "connected_usb_interfaces", return_value={"en9"}), \
             patch.object(usb, "discover_port", return_value=1234), \
             patch.object(usb, "reconnect"), patch.object(usb, "sync", return_value=result) as sync:
            state = usb.cycle(Path("cli"), ["sleepAnalysis", "steps"], Path("unused"))
            self.assertEqual(state["status"], "ok")
            self.assertEqual([(call.kwargs["types"], call.kwargs["days"]) for call in sync.call_args_list],
                             [(["sleepAnalysis"], 2), (["steps"], 1)])

    def test_one_disabled_metric_does_not_block_others(self):
        results = [{"filesWritten": 1, "samplesWritten": 4}, usb.SyncError("synthetic private error"),
                   {"filesWritten": 1, "samplesWritten": 0}]
        with patch.object(usb, "require_access"), patch.object(usb, "cipher"), \
             patch.object(usb, "check_setup"), \
             patch.object(usb, "paired_endpoint", return_value=({}, "fe80::1", "en9")), \
             patch.object(usb, "connected_usb_interfaces", return_value={"en9"}), \
             patch.object(usb, "discover_port", return_value=1234), \
             patch.object(usb, "reconnect"), patch.object(usb, "sync", side_effect=results) as sync:
            state = usb.cycle(Path("cli"), ["steps", "heartRate", "weight"], Path("unused"))
            self.assertEqual(state["status"], "partial")
            self.assertEqual(state["samplesWritten"], 4)
            self.assertEqual(state["filesWritten"], 2)
            self.assertEqual(state["perMetric"]["heartRate"]["status"], "sync_failed")
            self.assertEqual(state["perMetric"]["steps"]["status"], "ok")
            self.assertEqual(state["perMetric"]["weight"]["samplesWritten"], 0)
            self.assertNotIn("private", str(state))
            self.assertEqual([call.kwargs["types"] for call in sync.call_args_list],
                             [["steps"], ["heartRate"], ["weight"]])


if __name__ == "__main__":
    unittest.main()
