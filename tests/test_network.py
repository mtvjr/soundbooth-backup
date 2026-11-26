import email.utils
from pathlib import Path
import tempfile
import unittest

import httpx

from soundbooth_backup.errors import (
    AuthenticationRequired,
    BlockedCapacity,
    Cancelled,
    ExpiredLocation,
    InvalidMedia,
    PersistentNetworkFailure,
    ProviderSchemaChanged,
    UnavailableContent,
)
from soundbooth_backup.network import NetworkClient, NetworkSettings


class Clock:
    def __init__(self):
        self.now = 0.0
        self.epoch = 1700000000
        self.on_sleep = None

    def monotonic(self):
        return self.now

    def time(self):
        return self.epoch + self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.on_sleep:
            self.on_sleep()


class Interrupted(httpx.SyncByteStream):
    def __iter__(self):
        yield b"x" * 65536
        raise httpx.ReadError("sensitive https://soundbooth.app/?private=secret")


class NetworkTests(unittest.TestCase):
    def test_cancel_during_task_retry_preserves_the_other_lease_owner(self):
        import threading
        from soundbooth_backup.transfers import TransferQueue

        queue = TransferQueue()
        cancel = threading.Event()
        entered, release = threading.Event(), threading.Event()
        owners = []

        def worker():
            with queue.slot(10, threading.Event()) as lease:
                owners.append(lease)
                entered.set()
                release.wait(3)

        thread = threading.Thread(target=worker)
        clock = Clock()

        def on_sleep():
            if thread.ident is None:
                thread.start()
                self.assertTrue(entered.wait(3))
                cancel.set()

        clock.on_sleep = on_sleep
        try:
            with NetworkClient(
                "secret",
                NetworkSettings(interval=0, mib_per_second=0),
                cancel=cancel,
                coordinator=queue,
                clock=clock,
                transport=httpx.MockTransport(lambda request: httpx.Response(503)),
            ) as client:
                with self.assertRaises(Cancelled):
                    with client.task(0):
                        client.bytes("https://cdn.example/source")
                self.assertIs(queue._owner, owners[0])
        finally:
            release.set()
            if thread.ident:
                thread.join(3)

    def test_cancelled_waiter_does_not_release_another_threads_slot(self):
        import threading
        from soundbooth_backup.transfers import TransferQueue

        queue = TransferQueue()
        cancel = threading.Event()
        entered, release = threading.Event(), threading.Event()
        owners = []

        def worker():
            with queue.slot(10, threading.Event()) as lease:
                owners.append(lease)
                entered.set()
                release.wait(3)

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(entered.wait(3))
            cancel.set()
            with self.assertRaises(Cancelled):
                with queue.slot(0, cancel):
                    self.fail("Cancelled waiter acquired a slot")
            self.assertIs(queue._owner, owners[0])
        finally:
            release.set()
            thread.join(3)

    def test_long_retry_after_returns_promptly_and_shared_host_cooldown_is_respected(self):
        import threading
        from soundbooth_backup.transfers import TransferQueue

        queue = TransferQueue()
        clock = Clock()
        requests = []

        def handler(request):
            requests.append(request.url.host)
            return (
                httpx.Response(429, headers={"Retry-After": "86400"})
                if request.url.host == "cdn.example"
                else httpx.Response(200, content=b"ok")
            )

        with (
            NetworkClient(
                "secret",
                NetworkSettings(interval=0, mib_per_second=0),
                transport=httpx.MockTransport(handler),
                clock=clock,
                coordinator=queue,
            ) as first,
            NetworkClient(
                "secret",
                NetworkSettings(interval=0, mib_per_second=0),
                transport=httpx.MockTransport(handler),
                clock=clock,
                coordinator=queue,
            ) as second,
        ):
            with self.assertRaisesRegex(PersistentNetworkFailure, "86400"):
                first.bytes("https://cdn.example/cover", authenticated=False)
            self.assertEqual(clock.now, 0)
            with self.assertRaises(PersistentNetworkFailure):
                second.bytes("https://cdn.example/another", authenticated=False)
            self.assertEqual(second.bytes("https://soundbooth.app/book"), b"ok")
            with queue.slot(0, threading.Event()):
                self.assertIsNotNone(queue._owner)
        self.assertEqual(requests, ["cdn.example", "soundbooth.app"])

    def test_retry_sleep_does_not_hold_a_transfer_slot(self):
        from soundbooth_backup.transfers import TransferQueue

        queue = TransferQueue()
        clock = Clock()
        calls = []

        def handler(request):
            calls.append(True)
            return httpx.Response(503) if len(calls) == 1 else httpx.Response(200, content=b"ok")

        observed = []
        clock.on_sleep = lambda: observed.append(queue._owner)
        with NetworkClient(
            "secret",
            NetworkSettings(interval=0, mib_per_second=0),
            transport=httpx.MockTransport(handler),
            clock=clock,
            coordinator=queue,
        ) as client:
            with client.task(0):
                self.assertEqual(client.bytes("https://cdn.example/a"), b"ok")
                self.assertIsNotNone(queue._owner)
            self.assertIsNone(queue._owner)
        self.assertTrue(observed)
        self.assertTrue(all(owner is None for owner in observed))

    def client(self, handler, clock=None, **settings):
        return NetworkClient(
            "private-token",
            NetworkSettings(**settings),
            transport=httpx.MockTransport(handler),
            clock=clock or Clock(),
        )

    def test_redirects_are_paced_and_credential_scope_never_returns(self):
        clock = Clock()
        seen = []
        locations = ["https://public.example/cover?signature=secret", "https://soundbooth.app/end"]

        def handler(request):
            seen.append((clock.now, request.headers.get("cookie")))
            if locations:
                return httpx.Response(
                    302,
                    headers={
                        "Location": locations.pop(0),
                        "Set-Cookie": "evil=server; Domain=soundbooth.app",
                    },
                )
            return httpx.Response(200, content=b"ok")

        with self.client(handler, clock) as client:
            self.assertEqual(client.bytes("https://soundbooth.app/start"), b"ok")
        self.assertEqual([round(x[0], 6) for x in seen], [0, 2, 4])
        self.assertIn("private-token", seen[0][1])
        self.assertEqual([x[1] for x in seen[1:]], [None, None])

    def test_public_host_and_explicit_public_never_receive_token(self):
        seen = []

        def handler(request):
            seen.append(request.headers.get("cookie"))
            return httpx.Response(200, content=b"ok")

        with self.client(handler) as client:
            client.bytes("https://cdn.example/image")
            client.bytes("https://soundbooth.app/public", authenticated=False)
        self.assertEqual(seen, [None, None])

    def test_bandwidth_limit_covers_multiple_operations(self):
        clock = Clock()
        with self.client(
            lambda r: httpx.Response(200, content=b"x" * 1024**2), clock, interval=0, mib_per_second=2
        ) as client:
            client.bytes("https://soundbooth.app/a")
            client.bytes("https://soundbooth.app/b")
        self.assertAlmostEqual(clock.now, 1)

    def test_whole_transfer_retry_restarts_without_duplicate_prefix(self):
        count = 0

        def handler(request):
            nonlocal count
            count += 1
            if count == 1:
                return httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, stream=Interrupted())
            return httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, content=b"complete")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.mp3"
            path.write_bytes(b"old")
            with self.client(handler, retries=1, interval=0) as client:
                self.assertEqual(client.download("https://soundbooth.app/a", path), path)
            self.assertEqual(path.read_bytes(), b"complete")
            self.assertEqual(list(path.parent.glob("*.partial")), [])
        self.assertEqual(count, 2)

    def test_status_and_interrupted_body_share_one_retry_budget(self):
        count = 0

        def handler(request):
            nonlocal count
            count += 1
            return httpx.Response(503) if count == 1 else httpx.Response(200, stream=Interrupted())

        with self.client(handler, retries=2) as client:
            with self.assertRaises(PersistentNetworkFailure) as raised:
                client.bytes("https://soundbooth.app/?signed=secret")
        self.assertEqual(count, 3)
        self.assertNotIn("secret", str(raised.exception))
        self.assertNotIn("https", str(raised.exception))

    def test_truncated_content_length_retries_and_preserves_destination(self):
        count = 0

        def handler(request):
            nonlocal count
            count += 1
            return httpx.Response(
                200, headers={"Content-Type": "audio/mpeg", "Content-Length": "10"}, content=b"x"
            )

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.mp3"
            path.write_bytes(b"old")
            with self.client(handler, retries=1) as client:
                with self.assertRaises(PersistentNetworkFailure):
                    client.download("https://soundbooth.app/a", path)
            self.assertEqual(path.read_bytes(), b"old")
            self.assertEqual(list(path.parent.glob("*.partial")), [])
        self.assertEqual(count, 2)

    def test_retry_after_seconds_and_http_date(self):
        for header in ("7", email.utils.formatdate(1700000007, usegmt=True)):
            clock = Clock()
            starts = []

            def handler(request, starts=starts, clock=clock, header=header):
                starts.append(clock.now)
                return (
                    httpx.Response(429, headers={"Retry-After": header})
                    if len(starts) == 1
                    else httpx.Response(200, content=b"ok")
                )

            with self.client(handler, clock, mib_per_second=0) as client:
                client.bytes("https://soundbooth.app/a")
            self.assertAlmostEqual(starts[1], 7)

    def test_authenticated_forbidden_differs_from_public_and_stream(self):
        with self.client(lambda r: httpx.Response(403)) as client:
            with self.assertRaises(AuthenticationRequired):
                client.bytes("https://soundbooth.app/player/api/book/a")
            with self.assertRaises(UnavailableContent):
                client.bytes("https://cdn.example/image")
            with self.assertRaises(UnavailableContent):
                client.bytes("https://soundbooth.app/image", authenticated=False)
            with self.assertRaises(UnavailableContent):
                client.bytes("https://soundbooth.app/player/api/stream/a")

    def test_no_partial_status_or_content_range(self):
        for response in (
            httpx.Response(206, content=b"x"),
            httpx.Response(200, headers={"Content-Range": "bytes 0-1/2"}, content=b"x"),
        ):
            with self.client(lambda r, response=response: response) as client:
                with self.assertRaises(UnavailableContent):
                    client.bytes("https://soundbooth.app/a")

    def test_size_limits_with_and_without_headers(self):
        for headers in ({"Content-Length": "100"}, {}):
            with self.client(
                lambda r, headers=headers: httpx.Response(200, headers=headers, content=b"123456")
            ) as client:
                with self.assertRaises(InvalidMedia):
                    client.bytes("https://soundbooth.app/a", max_bytes=5)

    def test_media_type_and_json_schema(self):
        with self.client(
            lambda r: httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<html>")
        ) as client:
            with self.assertRaises(InvalidMedia):
                client.bytes("https://soundbooth.app/a", expected_types=("audio/mpeg",))
        for body in (b"[]", b"not json", b"\xff"):
            with self.client(
                lambda r, body=body: httpx.Response(
                    200, headers={"Content-Type": "application/json"}, content=body
                )
            ) as client:
                with self.assertRaises(ProviderSchemaChanged):
                    client.json("https://soundbooth.app/a")

    def test_cancel_during_rate_wait_does_not_start_request(self):
        clock = Clock()
        count = 0

        def handler(request):
            nonlocal count
            count += 1
            return httpx.Response(200, content=b"ok")

        with self.client(handler, clock, mib_per_second=0) as client:
            client.bytes("https://soundbooth.app/a")
            clock.on_sleep = client.cancel.set
            with self.assertRaises(Cancelled):
                client.bytes("https://soundbooth.app/b")
        self.assertEqual(count, 1)

    def test_cancel_during_stream_preserves_existing_file(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.mp3"
            path.write_bytes(b"old")
            with self.client(
                lambda r: httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, content=b"x" * 100000),
                clock,
            ) as client:
                clock.on_sleep = client.cancel.set
                with self.assertRaises(Cancelled):
                    client.download("https://soundbooth.app/a", path)
            self.assertEqual(path.read_bytes(), b"old")
            self.assertEqual(list(path.parent.glob("*.partial")), [])

    def test_unsafe_urls_fail_without_sending_or_echoing(self):
        for url in (
            "http://soundbooth.app/a",
            "https://user:secret@soundbooth.app/a",
            "https://soundbooth.app:8443/a",
            "https://soundbooth.app/a#secret",
            "https://soundbooth.app/\nsecret",
        ):
            with self.client(lambda r: self.fail("unexpected request")) as client:
                with self.assertRaises(UnavailableContent) as raised:
                    client.bytes(url)
                self.assertNotIn("secret", str(raised.exception))

    def test_headers_callback_known_unknown_and_redirect_final_only(self):
        class Body(httpx.SyncByteStream):
            def __iter__(self):
                yield b"body"

        for length in (4, None):
            calls = []
            seen = []

            def handler(request, length=length, calls=calls):
                calls.append(request.url.path)
                if request.url.path == "/start":
                    return httpx.Response(302, headers={"Location": "/final", "Content-Length": "0"})
                headers = {"Content-Type": "audio/mpeg"}
                if length is not None:
                    headers["Content-Length"] = str(length)
                return httpx.Response(200, headers=headers, stream=Body())

            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "chapter.mp3"
                with self.client(handler) as client:
                    client.download("https://soundbooth.app/start", path, on_headers=seen.append)
                self.assertEqual(path.read_bytes(), b"body")
            self.assertEqual(calls, ["/start", "/final"])
            self.assertEqual(seen, [length])

    def test_headers_capacity_block_prevents_body_read_and_retry(self):
        reads = []
        requests = []
        seen = []

        class Body(httpx.SyncByteStream):
            def __iter__(self):
                reads.append("read")
                yield b"body"

        def handler(request):
            requests.append(request)
            return httpx.Response(
                200, headers={"Content-Type": "audio/mpeg", "Content-Length": "4"}, stream=Body()
            )

        def admit(length):
            seen.append(length)
            raise BlockedCapacity("Backlog is full")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "chapter.mp3"
            path.write_bytes(b"previous")
            with self.client(handler, retries=3) as client:
                with self.assertRaises(BlockedCapacity):
                    client.download("https://soundbooth.app/chapter", path, on_headers=admit)
            self.assertEqual(path.read_bytes(), b"previous")
            self.assertEqual(list(Path(directory).glob("*.partial")), [])
        self.assertEqual(seen, [4])
        self.assertEqual(reads, [])
        self.assertEqual(len(requests), 1)

    def test_headers_callback_runs_again_for_whole_transfer_retry(self):
        count = 0
        seen = []

        def handler(request):
            nonlocal count
            count += 1
            if count == 1:
                return httpx.Response(
                    200,
                    headers={"Content-Type": "audio/mpeg", "Content-Length": "100000"},
                    stream=Interrupted(),
                )
            return httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, content=b"complete")

        with tempfile.TemporaryDirectory() as directory:
            with self.client(handler, retries=1) as client:
                client.download(
                    "https://soundbooth.app/chapter", Path(directory) / "chapter.mp3", on_headers=seen.append
                )
        self.assertEqual(seen, [100000, 8])

    def test_permanent_not_found_is_not_retried(self):
        count = 0

        def handler(request):
            nonlocal count
            count += 1
            return httpx.Response(404)

        with self.client(handler) as client:
            with self.assertRaises(UnavailableContent):
                client.bytes("https://soundbooth.app/a")
        self.assertEqual(count, 1)

    def test_expired_location_refresh_and_body_retry_share_transfer_budget(self):
        requests = []
        refreshes = []

        def handler(request):
            requests.append(request.url.path)
            if len(requests) == 1:
                return httpx.Response(403)
            if len(requests) == 2:
                return httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, stream=Interrupted())
            return httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, content=b"complete")

        def refresh():
            refreshes.append(True)
            return "https://cdn.example/fresh"

        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "chapter.mp3"
            with self.client(handler, retries=2) as client:
                client.download("https://cdn.example/old", destination, refresh_url=refresh)
            self.assertEqual(destination.read_bytes(), b"complete")
        self.assertEqual(requests, ["/old", "/fresh", "/fresh"])
        self.assertEqual(refreshes, [True])

    def test_expiry_does_not_reset_budget_or_refresh_permanent_failures(self):
        for code in (403, 404):
            requests, refreshes = [], []

            def handler(request, requests=requests, code=code):
                requests.append(True)
                return httpx.Response(code)

            def refresh(refreshes=refreshes):
                refreshes.append(True)
                return "https://cdn.example/fresh"

            with tempfile.TemporaryDirectory() as directory:
                with self.client(handler, retries=2) as client:
                    with self.assertRaises(ExpiredLocation if code == 403 else UnavailableContent):
                        client.download(
                            "https://cdn.example/old", Path(directory) / "chapter.mp3", refresh_url=refresh
                        )
            self.assertEqual(len(requests), 2 if code == 403 else 1)
            self.assertEqual(len(refreshes), 1 if code == 403 else 0)

    def test_no_remaining_retry_does_not_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.client(lambda r: httpx.Response(403), retries=0) as client:
                with self.assertRaises(ExpiredLocation):
                    client.download(
                        "https://cdn.example/old",
                        Path(directory) / "chapter.mp3",
                        refresh_url=lambda: self.fail("budget was exhausted"),
                    )


if __name__ == "__main__":
    unittest.main()
