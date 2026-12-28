"""Loopback S3 transport regressions; no credentials or real bucket access."""
from __future__ import annotations

import base64
from collections import Counter
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.parse
from xml.etree import ElementTree as ET


SPEC = importlib.util.spec_from_file_location("r2_client", Path(__file__).parents[1] / "r2_client.py")
r2 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(r2)
MIB = 1024 * 1024
DATA = bytes(range(256)) * (40 * 1024) + b"last part"
OPTIONS = {
    "content_type": "application/vnd.android.package-archive",
    "cache_control": "no-cache",
    "content_disposition": 'attachment; filename="android.apk"',
    "content_encoding": "br",
}


def md5(data):
    return hashlib.md5(data, usedforsecurity=False)


class FakeS3(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.requests = []
        self.attempts = Counter()
        self.drops = Counter()
        self.statuses = {}
        self.uploads = {}
        self.objects = {}
        self.aborted = []
        self.bad_part_etag = False
        self.bad_complete_etag = False
        self.complete_error = False
        self.malformed_complete = False
        self.missing_upload_id = False
        self.abort_error = False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def respond(self, status, body=b"", headers=None):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def handle_operation(self):
        self.connection.settimeout(3)
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        number = int(query.get("partNumber", ["0"])[0])
        operation = self.command
        if "uploads" in query:
            operation = "create"
        elif "uploadId" in query:
            operation = {"PUT": f"part-{number}", "POST": "complete", "DELETE": "abort"}[self.command]
        state = self.server
        state.attempts[operation] += 1
        size = int(self.headers.get("Content-Length", "0"))
        record = {"operation": operation, "headers": dict(self.headers), "port": self.client_address[1]}
        state.requests.append(record)
        if state.attempts[operation] <= state.drops[operation]:
            record["received"] = len(self.rfile.read(min(size, 4096)))
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            return
        body = self.rfile.read(size)
        record["received"] = len(body)
        if len(body) != size:
            raise AssertionError(f"short {operation} body")
        if body and self.headers.get("x-amz-content-sha256") != hashlib.sha256(body).hexdigest():
            self.respond(400, b"SHA256 mismatch")
            return
        statuses = state.statuses.get(operation, [])
        if statuses:
            self.respond(statuses.pop(0), b"injected status")
            return
        if operation == "create":
            if state.missing_upload_id:
                self.respond(200, b"<InitiateMultipartUploadResult />")
                return
            upload_id = "test+upload/id="
            state.uploads[upload_id] = {"headers": dict(self.headers), "parts": {}}
            self.respond(200, f'<InitiateMultipartUploadResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><UploadId>{upload_id}</UploadId></InitiateMultipartUploadResult>'.encode())
        elif operation.startswith("part-"):
            if self.headers.get("Content-MD5") != base64.b64encode(md5(body).digest()).decode():
                self.respond(400, b"MD5 mismatch")
                return
            state.uploads[query["uploadId"][0]]["parts"][number] = body
            etag = '"' + ("0" * 32 if state.bad_part_etag else md5(body).hexdigest()) + '"'
            self.respond(200, headers={"ETag": etag})
        elif operation == "complete":
            if state.malformed_complete:
                self.respond(200, b"not XML")
                return
            if state.complete_error:
                self.respond(200, b"<Error><Code>InternalError</Code></Error>")
                return
            upload = state.uploads[query["uploadId"][0]]
            parts = upload["parts"]
            listed = [(int(part.findtext("PartNumber")), part.findtext("ETag")) for part in ET.fromstring(body)]
            expected = [(n, '"' + md5(parts[n]).hexdigest() + '"') for n in sorted(parts)]
            if listed != expected:
                self.respond(400, b"InvalidPart")
                return
            state.objects[parsed.path] = (b"".join(parts[n] for n in sorted(parts)), upload["headers"])
            etag = f'{md5(b"".join(md5(parts[n]).digest() for n in sorted(parts))).hexdigest()}-{len(parts)}'
            if state.bad_complete_etag:
                etag = "wrong"
            del state.uploads[query["uploadId"][0]]
            self.respond(200, f'<CompleteMultipartUploadResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><ETag>"{etag}"</ETag></CompleteMultipartUploadResult>'.encode())
        elif operation == "abort":
            if state.abort_error:
                self.respond(403, b"abort denied")
                return
            state.aborted.append(query["uploadId"][0])
            state.uploads.pop(query["uploadId"][0], None)
            self.respond(204)
        elif operation == "PUT":
            state.objects[parsed.path] = (body, dict(self.headers))
            self.respond(200, headers={"ETag": '"' + md5(body).hexdigest() + '"'})
        else:
            self.respond(200)

    do_PUT = handle_operation
    do_POST = handle_operation
    do_DELETE = handle_operation
    do_HEAD = handle_operation


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.server = FakeS3()
        self.stack.callback(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.stack.callback(thread.join, 5)
        self.stack.callback(self.server.shutdown)
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.path = Path(self.temp) / "android.apk"
        self.path.write_bytes(DATA)
        # Bypass environment discovery entirely. All signing inputs are synthetic.
        self.client = object.__new__(r2.R2Client)
        self.client.host = f"127.0.0.1:{self.server.server_port}"
        self.client.bucket = "test-bucket"
        self.client.access_key = "test-access"
        self.client.secret = "test-secret"
        self.client.region = "auto"
        self.client._conn = None
        self.stack.callback(self.client.close)
        self.stack.enter_context(patch.object(r2.http.client, "HTTPSConnection", http.client.HTTPConnection))
        self.backoff = self.stack.enter_context(patch.object(r2.time, "sleep"))
        self.stack.enter_context(redirect_stdout(io.StringIO()))
        self.stderr = self.stack.enter_context(redirect_stderr(io.StringIO()))

    def multipart(self):
        self.stack.enter_context(patch.object(r2, "MULTIPART_THRESHOLD", 8 * MIB))
        self.stack.enter_context(patch.object(r2, "MULTIPART_PART_SIZE", 5 * MIB))

    def upload(self, **overrides):
        options = dict(OPTIONS)
        options["metadata"] = {"sha256": hashlib.sha256(DATA).hexdigest(), "version": "0.7.test", "build": "123"}
        options.update(overrides)
        self.client.put_file("android.apk", str(self.path), **options)

    def test_single_put_recovers_after_two_mid_body_disconnects(self):
        self.server.drops["PUT"] = 2
        self.upload()
        self.assertEqual(self.server.attempts["PUT"], 3)
        self.assertEqual(self.server.objects["/test-bucket/android.apk"][0], DATA)
        requests = self.server.requests
        self.assertEqual([row["received"] for row in requests[:2]], [4096, 4096])
        self.assertEqual(len({row["port"] for row in requests}), 3)
        self.assertEqual([call.args[0] for call in self.backoff.call_args_list], [1, 2])

    def test_multipart_retries_only_the_failed_part(self):
        self.multipart()
        self.server.drops["part-2"] = 2
        # Observe the commit boundary before the client can read the response.
        pending_at_completion = []
        respond = Handler.respond

        def observe(handler, status, body=b"", headers=None):
            if body.startswith(b"<CompleteMultipartUploadResult"):
                pending_at_completion.append(list(handler.server.uploads))
            respond(handler, status, body, headers)

        with patch.object(Handler, "respond", observe):
            self.upload()
        self.assertEqual(pending_at_completion, [[]])
        self.assertEqual(self.server.attempts, {"create": 1, "part-1": 1, "part-2": 3, "part-3": 1, "complete": 1})
        self.assertEqual(self.server.objects["/test-bucket/android.apk"][0], DATA)
        self.assertEqual(self.server.uploads, {})
        self.assertEqual(self.server.aborted, [])

    def test_exhausted_multipart_aborts_and_surfaces_failure(self):
        self.multipart()
        self.server.drops["part-2"] = 99
        with self.assertRaises(SystemExit):
            self.upload()
        self.assertEqual(self.server.attempts["part-2"], 5)
        self.assertEqual(len(self.server.aborted), 1)
        self.assertEqual(self.server.uploads, {})
        self.assertEqual(self.server.attempts["complete"], 0)
        self.assertEqual(self.server.objects, {})
        self.assertIn("part 2", self.stderr.getvalue())
        self.assertIn("after 5 attempts", self.stderr.getvalue())

    def test_exhausted_single_put_reports_attempt_count(self):
        self.server.drops["PUT"] = 99
        with self.assertRaises(SystemExit):
            self.upload()
        self.assertEqual(self.server.attempts["PUT"], 5)
        self.assertEqual(self.server.objects, {})
        self.assertIn("R2 PUT android.apk failed after 5 attempts", self.stderr.getvalue())
        self.assertEqual([call.args[0] for call in self.backoff.call_args_list], [1, 2, 4, 8])

    def test_single_and_multipart_store_identical_bytes_and_metadata(self):
        self.upload()
        single_data, single_headers = self.server.objects["/test-bucket/android.apk"]
        self.multipart()
        self.upload()
        multi_data, multi_headers = self.server.objects["/test-bucket/android.apk"]
        self.assertEqual(single_data, DATA)
        self.assertEqual(multi_data, DATA)
        expected = {
            "content-type": OPTIONS["content_type"],
            "cache-control": OPTIONS["cache_control"],
            "content-disposition": OPTIONS["content_disposition"],
            "content-encoding": OPTIONS["content_encoding"],
            "x-amz-meta-sha256": hashlib.sha256(DATA).hexdigest(),
            "x-amz-meta-version": "0.7.test",
            "x-amz-meta-build": "123",
        }
        for headers in (single_headers, multi_headers):
            lowered = {name.lower(): value for name, value in headers.items()}
            self.assertEqual({name: lowered[name] for name in expected}, expected)
        data_requests = [row for row in self.server.requests if row["operation"].startswith("part-")]
        self.assertEqual([row["received"] for row in data_requests], [5 * MIB, 5 * MIB, 9])
        self.assertEqual(len({row["port"] for row in data_requests}), 3)

    def test_put_does_not_reuse_the_preceding_head_connection(self):
        self.client.head_object("android.apk")
        self.upload()
        head, put = self.server.requests
        self.assertEqual(head["operation"], "HEAD")
        self.assertNotEqual(head["port"], put["port"])

    def test_reused_connection_updates_the_socket_timeout(self):
        self.client.head_object("android.apk")
        self.client.request("HEAD", "android.apk", payload_hash=r2.EMPTY_SHA256, timeout=7)
        self.assertEqual(self.client._conn.sock.gettimeout(), 7)
        self.assertEqual(len({row["port"] for row in self.server.requests}), 1)

    def test_retry_preserves_the_initial_seek_position(self):
        self.server.drops["PUT"] = 1
        handle = io.BytesIO(b"prefix" + DATA)
        handle.seek(6)
        status, body, headers = self.client.request(
            "PUT", "android.apk", body=handle,
            extra_headers={"content-length": str(len(DATA))},
            payload_hash=hashlib.sha256(DATA).hexdigest(),
        )
        self.assertEqual(status, 200, (body, headers))
        self.assertEqual(self.server.objects["/test-bucket/android.apk"][0], DATA)

    def test_transient_http_errors_retry_bytes_and_refresh_signatures(self):
        self.server.statuses["PUT"] = [503, 429]
        with patch.object(r2, "utc_now", side_effect=[
            r2.datetime(2026, 12, 5, 1, 0, n, tzinfo=r2.timezone.utc) for n in (0, 1, 2)
        ]):
            status, body, headers = self.client.request(
                "PUT", "android.apk", body=DATA,
                extra_headers={"content-length": str(len(DATA))},
                payload_hash=hashlib.sha256(DATA).hexdigest(),
            )
        self.assertEqual(status, 200, (body, headers))
        self.assertEqual(self.server.attempts["PUT"], 3)
        dates = [row["headers"]["x-amz-date"] for row in self.server.requests]
        self.assertEqual(dates, ["20261205T010000Z", "20261205T010001Z", "20261205T010002Z"])
        self.assertEqual(len({row["headers"]["authorization"] for row in self.server.requests}), 3)

    def test_exhausted_http_failure_aborts_multipart(self):
        self.multipart()
        self.server.statuses["part-1"] = [503] * 5
        with self.assertRaises(SystemExit):
            self.upload()
        self.assertIn("part 1 failed after 5 attempts: HTTP 503", self.stderr.getvalue())
        self.assertEqual(self.server.attempts["part-1"], 5)
        self.assertEqual(len(self.server.aborted), 1)

    def test_permission_failure_is_not_retried(self):
        self.server.statuses["PUT"] = [403]
        with self.assertRaises(SystemExit):
            self.upload()
        self.assertEqual(self.server.attempts["PUT"], 1)
        self.assertIn("HTTP 403", self.stderr.getvalue())
        self.backoff.assert_not_called()

    def test_nonseekable_body_is_not_replayed(self):
        class Stream:
            def __init__(self):
                self.handle = io.BytesIO(DATA)

            def read(self, size):
                return self.handle.read(size)

        self.server.drops["PUT"] = 1
        with self.assertRaises(SystemExit):
            self.client.request(
                "PUT", "android.apk", body=Stream(),
                extra_headers={"content-length": str(len(DATA))},
                payload_hash=hashlib.sha256(DATA).hexdigest(),
            )
        self.assertEqual(self.server.attempts["PUT"], 1)
        self.assertIn("after 1 attempt", self.stderr.getvalue())
        self.backoff.assert_not_called()

    def test_part_integrity_failure_aborts_before_completion(self):
        self.multipart()
        self.server.bad_part_etag = True
        with self.assertRaises(SystemExit):
            self.upload()
        self.assertIn("part 1 ETag mismatch", self.stderr.getvalue())
        self.assertEqual(self.server.attempts["complete"], 0)
        self.assertEqual(len(self.server.aborted), 1)

    def test_full_sha256_mismatch_aborts_before_completion(self):
        self.multipart()
        with self.assertRaises(SystemExit):
            self.upload(sha256="0" * 64)
        self.assertIn("source SHA256 changed", self.stderr.getvalue())
        self.assertEqual(self.server.attempts["complete"], 0)
        self.assertEqual(len(self.server.aborted), 1)

    def test_completion_integrity_failure_is_not_success(self):
        self.multipart()
        self.server.bad_complete_etag = True
        with self.assertRaises(SystemExit):
            self.upload()
        self.assertIn("CompleteMultipartUpload android.apk ETag mismatch", self.stderr.getvalue())
        self.assertEqual(len(self.server.aborted), 1)

    def test_http_200_embedded_completion_error_aborts(self):
        self.multipart()
        self.server.complete_error = True
        with self.assertRaises(SystemExit):
            self.upload()
        self.assertIn("CompleteMultipartUpload android.apk failed", self.stderr.getvalue())
        self.assertIn("InternalError", self.stderr.getvalue())
        self.assertEqual(len(self.server.aborted), 1)
        self.assertEqual(self.server.objects, {})

    def test_malformed_completion_response_aborts_with_context(self):
        self.multipart()
        self.server.malformed_complete = True
        with self.assertRaises(SystemExit):
            self.upload()
        self.assertIn("CompleteMultipartUpload android.apk returned invalid XML", self.stderr.getvalue())
        self.assertEqual(len(self.server.aborted), 1)

    def test_completion_disconnect_aborts_without_repeating_post(self):
        self.multipart()
        self.server.drops["complete"] = 1
        with self.assertRaises(SystemExit):
            self.upload()
        self.assertEqual(self.server.attempts["complete"], 1)
        self.assertEqual(len(self.server.aborted), 1)
        self.assertEqual(self.server.objects, {})

    def test_create_without_upload_id_fails_before_parts(self):
        self.multipart()
        self.server.missing_upload_id = True
        with self.assertRaises(SystemExit):
            self.upload()
        self.assertIn("CreateMultipartUpload android.apk returned no UploadId", self.stderr.getvalue())
        self.assertEqual(self.server.attempts, {"create": 1})

    def test_abort_failure_keeps_the_original_upload_error(self):
        self.multipart()
        self.server.drops["part-2"] = 99
        self.server.abort_error = True
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as failure:
            self.upload()
        self.assertEqual(failure.exception.code, 1)
        self.assertIn("part 2 failed after 5 attempts", self.stderr.getvalue())
        self.assertIn("AbortMultipartUpload android.apk HTTP 403", self.stderr.getvalue())
        self.assertIn("incomplete upload may remain", output.getvalue())
        self.assertEqual(self.server.attempts["complete"], 0)

    def test_exact_threshold_uses_production_part_sizes(self):
        self.assertEqual(r2.MULTIPART_THRESHOLD, 64 * MIB)
        self.assertEqual(r2.MULTIPART_PART_SIZE, 16 * MIB)
        with self.path.open("wb") as handle:
            handle.truncate(64 * MIB)
        self.client.put_file("large.bin", str(self.path), **OPTIONS)
        self.assertEqual(self.server.attempts, {"create": 1, "part-1": 1, "part-2": 1, "part-3": 1, "part-4": 1, "complete": 1})
        data, headers = self.server.objects["/test-bucket/large.bin"]
        self.assertEqual(len(data), 64 * MIB)
        self.assertEqual(data.count(0), 64 * MIB)

    def test_empty_file_keeps_single_put_semantics(self):
        self.path.write_bytes(b"")
        self.client.put_file("empty", str(self.path), **OPTIONS)
        self.assertEqual(self.server.attempts, {"PUT": 1})
        self.assertEqual(self.server.objects["/test-bucket/empty"][0], b"")

    def test_create_is_not_blindly_retried_after_disconnect(self):
        self.multipart()
        self.server.drops["create"] = 1
        with self.assertRaises(SystemExit):
            self.upload()
        self.assertEqual(self.server.attempts, {"create": 1})
        self.backoff.assert_not_called()


class PresignTests(unittest.TestCase):
    def test_an_address_allows_only_the_method_it_was_made_for(self):
        client = object.__new__(r2.R2Client)
        client.host, client.bucket, client.region = "storage.invalid", "test-bucket", "auto"
        client.access_key, client.secret = "test-access", "test-secret"
        with patch.object(r2, "utc_now", lambda: datetime(2026, 1, 2, tzinfo=timezone.utc)):
            addresses = {method: client.presign(method, "folder/name", 60) for method in ("GET", "PUT")}
            self.assertEqual(client.presign_get("folder/name", 60), addresses["GET"])
        # The storage works the signature out from the method it is asked for, as here.
        scope = "20260102/auto/s3/aws4_request"
        key = b"AWS4test-secret"
        for part in scope.split("/"):
            key = hmac.new(key, part.encode(), hashlib.sha256).digest()
        for method, address in addresses.items():
            url = urllib.parse.urlsplit(address)
            fields = url.query.split("&")
            signature = next(field for field in fields if field.startswith("X-Amz-Signature="))
            fields.remove(signature)
            canonical = f"{method}\n/test-bucket/folder/name\n{'&'.join(fields)}\nhost:storage.invalid\n\nhost\nUNSIGNED-PAYLOAD"
            text = f"AWS4-HMAC-SHA256\n20260102T000000Z\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
            self.assertEqual(signature.partition("=")[2], hmac.new(key, text.encode(), hashlib.sha256).hexdigest())


if __name__ == "__main__":
    unittest.main()
