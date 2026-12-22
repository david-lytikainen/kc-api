from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, unquote, urlparse

from botocore.credentials import RefreshableCredentials

from app import routes


class StorageTests(unittest.TestCase):
    @patch.object(routes, "S3_BUCKET", "kc-test")
    @patch.object(routes, "AWS_REGION", "us-east-1")
    def test_worker_reuses_client_and_sdk_rotates_temporary_credentials(self):
        now = datetime.now(timezone.utc)
        expiry = now + timedelta(hours=1)
        refresh = Mock(return_value=dict(access_key="second", secret_key="fixture", token="new", expiry_time=(expiry + timedelta(hours=1)).isoformat()))
        credentials = RefreshableCredentials("first", "fixture", "old", expiry, refresh, "fixture", time_fetcher=lambda: now)
        key = "gallery/Art #1+2.avif"
        with patch("botocore.session.Session.get_credentials", return_value=credentials), routes.s3_lifespan():
            original = routes.get_s3_client()
            with ThreadPoolExecutor(max_workers=4) as pool:
                self.assertTrue(all(client is original for client in pool.map(lambda _: routes.get_s3_client(), range(20))))
            for access_key, token in (("first", "old"), ("second", "new")):
                parsed = urlparse(routes.build_presigned_s3_url(key))
                self.assertEqual(parsed.scheme, "https")
                self.assertEqual(unquote(parsed.path), "/" + key)
                params = parse_qs(parsed.query)
                self.assertIn(f"{access_key}/", params["X-Amz-Credential"][0])
                self.assertEqual(params["X-Amz-Security-Token"], [token])
                self.assertEqual(params["X-Amz-Expires"], ["3600"])
                self.assertTrue(params["X-Amz-Signature"])
                now = expiry
            refresh.assert_called_once()
            with patch.object(routes, "getpid", return_value=-1):
                child = routes.get_s3_client()
                self.assertIsNot(child, original)
                child.close()
        self.assertEqual(routes._worker_s3_client.cache_info().currsize, 0)

    def test_unsigned_fallback_only_uses_supplied_gallery_url(self):
        with patch.object(routes, "AWS_REGION", "test"), patch.object(routes, "S3_BUCKET", "test"), patch.object(routes, "get_s3_client", side_effect=TimeoutError):
            with self.assertLogs(routes.logger, "WARNING"):
                self.assertEqual(routes.build_presigned_s3_url("commissions/private"), "")
                self.assertEqual(routes.build_presigned_s3_url("gallery/legacy", "https://example.com/original"), "https://example.com/original")
