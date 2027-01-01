"""Offline tests of the real route/helper without app startup or .env access."""

import ast
import io
import uuid
from pathlib import Path
from typing import Optional
import unittest
from unittest.mock import Mock, patch

import httpx
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.testclient import TestClient
from PIL import Image


def load_prediction_code():
    # Startup loads credentials, connects clients, and loads/downloads AI weights.
    # Compile only the unchanged production function bodies to avoid those effects.
    path = Path(__file__).resolve().parents[1] / "backend/app/main.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    functions = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name in ("verify_turnstile", "predict", "guest_scans_used", "save_scan")
    ]
    namespace = {
        "app": FastAPI(), "File": File, "Form": Form, "Header": Header,
        "HTTPException": HTTPException, "UploadFile": UploadFile,
        "Optional": Optional, "httpx": httpx, "io": io, "Image": Image,
        "CLOUDFLARE_SECRET_KEY": "offline-test-secret",
        "MAX_UPLOAD_BYTES": 10 * 1024 * 1024,
        "MAX_IMAGE_PIXELS": 25_000_000,
        "VALID_SCAN_SOURCES": ("Camera", "Upload"),
        "resolve_user_id": Mock(return_value="test-user"),
        "supabase": Mock(),
        "uuid": uuid,
        "FORMATS": {
            "JPEG": (".jpg", "image/jpeg"),
            "PNG": (".png", "image/png"),
            "WEBP": (".webp", "image/webp"),
        },
    }
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


class TurnstileTests(unittest.TestCase):
    def setUp(self):
        self.code = load_prediction_code()
        self.client = TestClient(self.code["app"])

    def submit(self, token=None):
        data = {} if token is None else {"cf_turnstile_response": token}
        return self.client.post(
            "/api/predict", data=data,
            files={"file": ("test.jpg", b"not-an-image", "image/jpeg")},
        )

    def cloudflare_response(self, payload, status=200):
        return httpx.Response(
            status, json=payload,
            request=httpx.Request("POST", "https://challenges.cloudflare.com/turnstile/v0/siteverify"),
        )

    def test_missing_token_is_rejected_before_user_or_image_processing(self):
        with patch.object(httpx, "post") as post:
            response = self.submit()
        self.assertEqual(response.status_code, 403)
        self.code["resolve_user_id"].assert_not_called()
        post.assert_not_called()

    def test_blank_token_is_rejected_without_cloudflare_request(self):
        with patch.object(httpx, "post") as post:
            response = self.submit("   ")
        self.assertEqual(response.status_code, 403)
        post.assert_not_called()

    def test_invalid_expired_and_reused_tokens_are_rejected(self):
        for error in ("invalid-input-response", "timeout-or-duplicate"):
            with self.subTest(error=error):
                with patch.object(httpx, "post", return_value=self.cloudflare_response(
                    {"success": False, "error-codes": [error]}
                )):
                    response = self.submit("rejected-token")
                self.assertEqual(response.status_code, 403)
        self.code["resolve_user_id"].assert_not_called()

    def test_valid_token_reaches_existing_image_validation(self):
        with patch.object(httpx, "post", return_value=self.cloudflare_response(
            {"success": True}
        )) as post:
            response = self.submit("fresh-token")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "status": "error", "message": "Invalid image file uploaded."
        })
        self.assertEqual(post.call_args.kwargs["data"], {
            "secret": "offline-test-secret", "response": "fresh-token",
        })

    def test_oversized_dimensions_are_rejected_before_decoding(self):
        image = Mock(size=(5001, 5000), format="JPEG")
        image.load.side_effect = RuntimeError("decode must not run for oversized images")
        with patch.object(Image, "open", return_value=image), patch.object(
            httpx, "post", return_value=self.cloudflare_response({"success": True})
        ):
            response = self.submit("fresh-token")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "error")
        self.assertIn("25 megapixels", response.json()["message"])
        image.load.assert_not_called()

    def test_missing_secret_fails_closed(self):
        self.code["CLOUDFLARE_SECRET_KEY"] = None
        with patch.object(httpx, "post") as post:
            response = self.submit("fresh-token")
        self.assertEqual(response.status_code, 403)
        post.assert_not_called()

    def test_cloudflare_timeout_fails_closed(self):
        with patch.object(httpx, "post", side_effect=httpx.TimeoutException("offline timeout")):
            response = self.submit("fresh-token")
        self.assertEqual(response.status_code, 403)

    def test_non_boolean_success_is_not_accepted(self):
        with patch.object(httpx, "post", return_value=self.cloudflare_response(
            {"success": "false"}
        )):
            self.assertIs(self.code["verify_turnstile"]("token"), False)

    def test_http_error_is_not_accepted_even_with_success_payload(self):
        with patch.object(httpx, "post", return_value=self.cloudflare_response(
            {"success": True}, status=503
        )):
            self.assertIs(self.code["verify_turnstile"]("token"), False)

    def test_malformed_response_fails_closed(self):
        with patch.object(httpx, "post", return_value=self.cloudflare_response([])):
            self.assertIs(self.code["verify_turnstile"]("token"), False)


class GuestQuotaTests(unittest.TestCase):
    def test_database_failure_does_not_reset_guest_scan_count(self):
        code = load_prediction_code()
        code["supabase"].table.return_value.select.return_value.eq.return_value.execute.side_effect = RuntimeError(
            "database unavailable"
        )
        with self.assertRaises(HTTPException) as caught:
            code["guest_scans_used"]("guest_test")
        self.assertEqual(caught.exception.status_code, 503)


class ScanSaveTests(unittest.TestCase):
    def setUp(self):
        self.code = load_prediction_code()
        self.supabase = self.code["supabase"]

    def save(self):
        return self.code["save_scan"](
            "test-user", None, "Upload",
            [{"breed": "Beagle", "confidence": 0.8}],
            b"image-bytes",
        )

    def test_successful_scan_still_saves_photo_and_breed_result(self):
        self.supabase.storage.from_.return_value.upload.return_value.path = "test-user/photo.jpg"
        scan = Mock()
        scan.insert.return_value.execute.return_value.data = [{"scan_id": "scan-1"}]
        breed = Mock()
        breed.select.return_value.in_.return_value.execute.return_value.data = [
            {"breed_name": "Beagle", "breed_id": "breed-1"}
        ]
        results = Mock()
        self.supabase.table.side_effect = lambda name: {
            "scan": scan, "breed": breed, "scan_result": results
        }[name]
        self.save()
        self.assertEqual(scan.insert.call_args.args[0]["image_path"], "test-user/photo.jpg")
        self.assertEqual(results.insert.call_args.args[0], [
            {"scan_id": "scan-1", "breed_id": "breed-1", "confidence_score": 80.0, "rank": 1}
        ])

    def test_failed_upload_does_not_report_a_saved_scan(self):
        self.supabase.storage.from_.return_value.upload.side_effect = RuntimeError("storage unavailable")
        with self.assertRaises(HTTPException) as caught:
            self.save()
        self.assertEqual(caught.exception.status_code, 503)
        self.supabase.table.assert_not_called()

    def test_missing_scan_row_does_not_report_a_saved_scan(self):
        self.supabase.storage.from_.return_value.upload.return_value.path = "test-user/photo.jpg"
        self.supabase.table.return_value.insert.return_value.execute.return_value.data = []
        with self.assertRaises(HTTPException) as caught:
            self.save()
        self.assertEqual(caught.exception.status_code, 503)

    def test_failed_scan_results_do_not_report_a_saved_scan(self):
        self.supabase.storage.from_.return_value.upload.return_value.path = "test-user/photo.jpg"
        scan = Mock()
        scan.insert.return_value.execute.return_value.data = [{"scan_id": "scan-1"}]
        breed = Mock()
        breed.select.return_value.in_.return_value.execute.return_value.data = [
            {"breed_name": "Beagle", "breed_id": "breed-1"}
        ]
        results = Mock()
        results.insert.return_value.execute.side_effect = RuntimeError("results unavailable")
        self.supabase.table.side_effect = lambda name: {
            "scan": scan, "breed": breed, "scan_result": results
        }[name]
        with self.assertRaises(HTTPException) as caught:
            self.save()
        self.assertEqual(caught.exception.status_code, 503)


class ImageFormatAllowlistTests(unittest.TestCase):
    def setUp(self):
        self.code = load_prediction_code()
        self.client = TestClient(self.code["app"])

    def make_image_bytes(self, fmt):
        buf = io.BytesIO()
        Image.new("RGB", (4, 4), color=(120, 100, 80)).save(buf, format=fmt)
        return buf.getvalue()

    def submit_bytes(self, content, filename="test.img", content_type="application/octet-stream"):
        with patch.object(httpx, "post", return_value=httpx.Response(
            200, json={"success": True},
            request=httpx.Request("POST", "https://challenges.cloudflare.com/turnstile/v0/siteverify"),
        )):
            return self.client.post(
                "/api/predict",
                data={"cf_turnstile_response": "fresh-token"},
                files={"file": (filename, content, content_type)},
            )

    def test_unsupported_formats_are_rejected_before_decoding(self):
        for fmt in ("GIF", "BMP", "TIFF", None):
            with self.subTest(format=fmt):
                image = Mock(size=(100, 100), format=fmt)
                image.load.side_effect = RuntimeError("decode must not run for unsupported formats")
                with patch.object(Image, "open", return_value=image):
                    response = self.submit_bytes(b"fake-bytes", filename="fake.jpg", content_type="image/jpeg")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {
                    "status": "error",
                    "message": "Unsupported image format. Please upload a JPEG, PNG, or WebP image.",
                })
                image.load.assert_not_called()

    def test_real_gif_disguised_as_jpeg_is_rejected(self):
        gif_bytes = self.make_image_bytes("GIF")
        response = self.submit_bytes(gif_bytes, filename="cat.jpg", content_type="image/jpeg")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "status": "error",
            "message": "Unsupported image format. Please upload a JPEG, PNG, or WebP image.",
        })

    def test_allowed_formats_reach_decode_step(self):
        for fmt in ("JPEG", "PNG", "WEBP"):
            with self.subTest(format=fmt):
                image_bytes = self.make_image_bytes(fmt)
                loaded = []
                real_open = Image.open

                def spy_open(*args, **kwargs):
                    img = real_open(*args, **kwargs)
                    real_load = img.load

                    def spy_load():
                        loaded.append(img.format)
                        return real_load()

                    img.load = spy_load
                    return img

                class StopAfterDecode(RuntimeError):
                    pass

                self.code["ImageOps"] = Mock(exif_transpose=Mock(side_effect=StopAfterDecode))
                self.code["val_transform"] = Mock(side_effect=StopAfterDecode)
                with patch.object(Image, "open", side_effect=spy_open):
                    with self.assertRaises(StopAfterDecode):
                        self.submit_bytes(image_bytes)
                self.assertEqual(loaded, [fmt])

    def test_save_scan_rejects_unsupported_format_without_uploading(self):
        with self.assertRaises(HTTPException) as caught:
            self.code["save_scan"](
                "test-user", None, "Upload",
                [{"breed": "Beagle", "confidence": 0.8}],
                b"gif-bytes",
                image_format="GIF",
            )
        self.assertEqual(caught.exception.status_code, 503)
        self.code["supabase"].storage.from_.assert_not_called()

    def test_save_scan_uses_verified_extension_and_content_type(self):
        expected = {
            "JPEG": (".jpg", "image/jpeg"),
            "PNG": (".png", "image/png"),
            "WEBP": (".webp", "image/webp"),
        }
        for fmt, (ext, content_type) in expected.items():
            with self.subTest(format=fmt):
                supabase = self.code["supabase"]
                supabase.storage.from_.return_value.upload.reset_mock()
                supabase.storage.from_.return_value.upload.return_value.path = f"test-user/photo{ext}"
                scan = Mock()
                scan.insert.return_value.execute.return_value.data = [{"scan_id": "scan-1"}]
                breed = Mock()
                breed.select.return_value.in_.return_value.execute.return_value.data = [
                    {"breed_name": "Beagle", "breed_id": "breed-1"}
                ]
                results = Mock()
                supabase.table.side_effect = lambda name: {
                    "scan": scan, "breed": breed, "scan_result": results
                }[name]

                self.code["save_scan"](
                    "test-user", None, "Upload",
                    [{"breed": "Beagle", "confidence": 0.8}],
                    b"image-bytes",
                    image_format=fmt,
                )
                upload_call = supabase.storage.from_.return_value.upload.call_args
                self.assertTrue(upload_call.args[0].endswith(ext))
                self.assertEqual(upload_call.kwargs["file_options"]["content-type"], content_type)


if __name__ == "__main__":
    unittest.main()
