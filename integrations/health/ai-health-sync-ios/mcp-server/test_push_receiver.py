import base64
import copy
import json
import os
import ssl
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from http.client import HTTPSConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cache_security import read_file
from push_receiver import MAX_BODY, Receiver, UploadServer, credentials, endpoint, initialize_env


class PushReceiverTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.directory = Path(self.temp.name).resolve()
        self.env = {
            "HEALTHSYNC_CACHE_CONSENT": "yes", "HEALTHSYNC_OWNER_ID": "synthetic-push-user",
            "HEALTHSYNC_ALLOWED_TYPES": "steps,heartRate", "HEALTHSYNC_DATA_DIR": str(self.directory),
            "HEALTHSYNC_ENCRYPTION_KEY": base64.b64encode(os.urandom(32)).decode(),
        } | credentials("127.0.0.1", 8765)
        self.patch = patch.dict(os.environ, self.env)
        self.patch.start()
        self.receiver = Receiver(directory=self.directory)
        now = datetime.now(timezone.utc)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        self.snapshot = {"version": 1, "deviceID": self.receiver.device_id, "day": start.date().isoformat(),
            "type": "steps", "rangeStart": start.isoformat(), "rangeEnd": (start+timedelta(days=1)).isoformat(),
            "exportedAt": now.isoformat(), "samples": [{"id": str(uuid.uuid4()), "type": "steps",
                "value": 1234, "unit": "count", "startDate": now.isoformat(), "endDate": now.isoformat(),
                "sourceName": "synthetic-source"}]}

    def tearDown(self):
        self.patch.stop()
        self.temp.cleanup()

    def test_auth_scope_and_expiration(self):
        self.assertFalse(self.receiver.authorized("Bearer wrong"))
        self.assertTrue(self.receiver.authorized("Bearer " + self.receiver.token))
        self.receiver.expires = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.assertFalse(self.receiver.authorized("Bearer " + self.receiver.token))

    def test_cache_encrypted_and_deduplicated(self):
        self.snapshot["samples"].append(copy.deepcopy(self.snapshot["samples"][0]))
        result = self.receiver.store(self.snapshot)
        self.assertEqual(result["samplesStored"], 1)
        path = self.directory / f'{self.snapshot["day"]}-steps.json'
        self.assertNotIn(b"synthetic-source", path.read_bytes())
        self.assertEqual(read_file(path)["mode"], "phone-push")

    def test_invalid_snapshot_preserves_existing_data(self):
        self.receiver.store(self.snapshot)
        path = self.directory / f'{self.snapshot["day"]}-steps.json'
        original = path.read_bytes()
        mutations = [
            {"deviceID": str(uuid.uuid4())}, {"type": "weight"}, {"day": "../../secret"},
            {"exportedAt": (datetime.now(timezone.utc)-timedelta(days=1)).isoformat()},
            {"samples": []}, {"owner": "other"},
        ]
        for mutation in mutations:
            with self.assertRaises((ValueError, PermissionError)):
                self.receiver.store(self.snapshot | mutation)
        self.assertEqual(path.read_bytes(), original)

    def test_sample_validation(self):
        for mutation in ({"value": float("nan")}, {"unit": "kg"}, {"type": "heartRate"},
                         {"id": "not-uuid"}, {"startDate": "2020-01-01T00:00:00Z"},
                         {"metadata": {"unsafe": 5}}):
            obj = copy.deepcopy(self.snapshot)
            obj["samples"][0].update(mutation)
            with self.assertRaises(ValueError):
                self.receiver.validate(obj)

    def test_old_snapshot_not_overwrite_new(self):
        self.receiver.store(self.snapshot)
        obj = copy.deepcopy(self.snapshot)
        obj["exportedAt"] = (datetime.now(timezone.utc)-timedelta(seconds=60)).isoformat()
        with self.assertRaises(ValueError):
            self.receiver.store(obj)

    def test_env_init_preserves_secrets_and_refuses_rotation(self):
        path = self.directory / ".env"
        prefix = "TOKENLINK_hy4_flash_API_KEY=synthetic-key\nHEALTH_ENCRYPTION_KEY=synthetic-preserve\n"
        path.write_text(prefix)
        initialize_env(path, "192.168.1.100", 8765)
        self.assertTrue(path.read_text().startswith(prefix))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            initialize_env(path, "192.168.1.100", 8765)

    def test_endpoint_restricts_literal_hosts(self):
        for host in ("0.0.0.0", "example.com", "192.168.0.0/16", "192.168.001.1", "8.8.8.8", "::1"):
            with self.assertRaises(ValueError):
                endpoint(host, 8765)

    def test_https_end_to_end_loopback_only(self):
        self.receiver.port = 0
        server = UploadServer(self.receiver)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            context = ssl.create_default_context(cadata=self.receiver.cert.decode())
            def send(path, headers, body=None, method="POST"):
                connection = HTTPSConnection("127.0.0.1", server.server_port, context=context, timeout=5)
                connection.request(method, path, body=body, headers=headers)
                response = connection.getresponse()
                status, payload = response.status, response.read()
                connection.close()
                return status, json.loads(payload)
            auth = {"Authorization": "Bearer " + self.receiver.token, "Content-Type": "application/json"}
            body = json.dumps(self.snapshot).encode()
            self.assertEqual(send("/api/v1/upload", {}, body)[0], 401)
            status, result = send("/api/v1/upload", auth, body)
            self.assertEqual(status, 200)
            self.assertEqual(result["samplesStored"], 1)
            self.assertEqual(send("/api/v1/upload", auth, method="GET")[0], 405)
            self.assertEqual(send("/wrong", auth, body)[0], 404)
            invalid = auth | {"Content-Length": str(MAX_BODY+1)}
            self.assertEqual(send("/api/v1/upload", invalid, b"{}")[0], 413)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
