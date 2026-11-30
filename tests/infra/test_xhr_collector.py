import unittest

from tests.support.fakes import (
    FakeNetworkResponse,
    FakeRequestId,
    FakeTab,
)


class XhrCollectorTests(unittest.TestCase):
    def setUp(self) -> None:
        from app.infra.xhr_collector import XhrCollector

        self.XhrCollector = XhrCollector
        self.target = "https://example.com/"
        self.collector = XhrCollector(self.target)

    def _ensure_installed(self, tab: FakeTab) -> None:
        if tab.response_handler is None:
            self.collector.install(tab)

    def _drive_response(
        self,
        tab: FakeTab,
        request_id: str,
        response: FakeNetworkResponse,
        body: str,
    ) -> None:
        self._ensure_installed(tab)
        rid = FakeRequestId(request_id)
        tab.bodies[str(rid)] = (body, False)
        response_handler = tab.response_handler
        finished_handler = tab.finished_handler
        assert response_handler is not None
        assert finished_handler is not None
        response_handler(rid, response, None)
        finished_handler(type("E", (), {"request_id": rid})())

    def _drive_json(
        self,
        tab: FakeTab,
        request_id: str,
        url: str,
        body: str,
        mime: str = "application/json",
    ) -> None:
        self._drive_response(
            tab,
            request_id,
            FakeNetworkResponse(url, 200, mime, {"content-type": mime}),
            body,
        )

    def test_records_main_frame_document_response(self) -> None:
        tab = FakeTab()
        self.collector.install(tab)
        handler = tab.response_handler
        assert handler is not None
        document_type = type("T", (), {"value": "Document"})()
        main = type("E", (), {"loader_id": "L1", "type_": document_type})()
        iframe = type("E", (), {"loader_id": "L9", "type_": document_type})()
        handler(
            FakeRequestId("L1"),
            FakeNetworkResponse(self.target, 403, "text/html", {"x-datadome": "1"}),
            main,
        )
        handler(
            FakeRequestId("R2"),
            FakeNetworkResponse("https://x/f", 200, "text/html"),
            iframe,
        )
        document = self.collector.document
        assert document is not None
        self.assertEqual(document.status_code, 403)
        self.assertEqual(document.headers, {"x-datadome": "1"})
        self.collector.reset()
        self.assertIsNone(self.collector.document)

    def test_records_main_frame_navigation_hosts_including_redirects(self) -> None:
        tab = FakeTab()
        self.collector.install(tab)
        handler = tab.request_handler
        assert handler is not None
        document_type = type("T", (), {"value": "Document"})()
        image_type = type("T", (), {"value": "Image"})()

        def event(rid: str, frame: str, url: str, kind: object) -> object:
            request = type("Q", (), {"url": url})()
            fields = {
                "request_id": rid,
                "loader_id": rid,
                "frame_id": frame,
                "request": request,
                "type_": kind,
            }
            return type("E", (), fields)()

        main = FakeTab.MAIN_FRAME_ID
        handler(event("L1", main, "https://public.example/", document_type))
        handler(event("L1", main, "http://169.254.169.254/x", document_type))
        handler(event("R7", main, "https://10.0.0.1/pixel.gif", image_type))
        # An iframe navigation is also a Document whose request id == loader id.
        handler(event("F2", "CHILD", "http://127.0.0.1/", document_type))
        self.assertEqual(
            self.collector.main_frame_hosts, ("public.example", "169.254.169.254")
        )
        self.collector.reset()
        self.assertEqual(self.collector.main_frame_hosts, ())

    def test_install_enables_network_and_registers_handlers(self) -> None:
        tab = FakeTab()
        self.collector.install(tab)
        self.assertTrue(tab.network_enabled)
        self.assertIsNotNone(tab.response_handler)
        self.assertIsNotNone(tab.finished_handler)

        self._drive_json(
            tab,
            "handler-probe",
            "https://api.example.com/handler-probe",
            '{"installed":true}',
        )
        results = self.collector.harvest(tab)
        self.assertEqual(len(results), 1)
        self.assertIn("installed", results[0].body)

    def test_captures_json_subresource(self) -> None:
        tab = FakeTab()
        self.collector.install(tab)
        self._drive_json(
            tab, "1", "https://api.example.com/feed", '{"items":[{"title":"A"}]}'
        )
        results = self.collector.harvest(tab)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].url, "https://api.example.com/feed")
        self.assertEqual(results[0].status_code, 200)
        self.assertEqual(results[0].headers, {"content-type": "application/json"})
        self.assertIn("items", results[0].body)

    def test_skips_non_json_mime(self) -> None:
        tab = FakeTab()
        self.collector.install(tab)
        self._drive_json(
            tab,
            "1",
            "https://cdn.example.com/app.js",
            "console.log(1)",
            mime="application/javascript",
        )
        self.assertEqual(self.collector.harvest(tab), [])

    def test_skips_main_document(self) -> None:
        tab = FakeTab()
        self.collector.install(tab)
        self._drive_response(
            tab,
            "doc",
            FakeNetworkResponse(self.target, 200, "application/json"),
            '{"nope":true}',
        )
        self.assertEqual(self.collector.harvest(tab), [])

    def test_skips_empty_body(self) -> None:
        tab = FakeTab()
        self.collector.install(tab)
        self._drive_json(tab, "1", "https://api.example.com/empty", "")
        self.assertEqual(self.collector.harvest(tab), [])

    def test_enforces_max_responses_cap(self) -> None:
        tab = FakeTab()
        self.collector.install(tab)
        for i in range(self.XhrCollector.MAX_RESPONSES + 5):
            self._drive_json(
                tab, str(i), f"https://api.example.com/i/{i}", f'{{"i":{i}}}'
            )
        results = self.collector.harvest(tab)
        self.assertEqual(len(results), self.XhrCollector.MAX_RESPONSES)

    def test_enforces_max_body_bytes_cap(self) -> None:
        tab = FakeTab()
        self.collector.install(tab)
        oversized = "x" * (self.XhrCollector.MAX_BODY_BYTES + 1)
        self._drive_json(tab, "1", "https://api.example.com/big", oversized)
        self.assertEqual(self.collector.harvest(tab), [])

    def test_enforces_aggregate_bytes_cap(self) -> None:
        tab = FakeTab()
        self.collector.install(tab)
        # Five near-max bodies would exceed 2 MB aggregate; stop once budget trips.
        chunk = "y" * self.XhrCollector.MAX_BODY_BYTES
        for i in range(5):
            self._drive_json(tab, str(i), f"https://api.example.com/chunk/{i}", chunk)
        results = self.collector.harvest(tab)
        total = sum(len(entry.body.encode("utf-8")) for entry in results)
        self.assertLessEqual(total, self.XhrCollector.MAX_AGGREGATE_BYTES)
        self.assertEqual(len(results), 4)
        self.assertLess(len(results), 5)

    def test_headers_allowlist_keeps_only_content_type(self) -> None:
        tab = FakeTab()
        self.collector.install(tab)
        self._drive_response(
            tab,
            "hdr",
            FakeNetworkResponse(
                "https://api.example.com/secure",
                200,
                "application/json",
                {
                    "Content-Type": "application/json; charset=utf-8",
                    "Set-Cookie": "session=secret",
                    "X-Request-Id": "abc",
                },
            ),
            '{"ok":true}',
        )
        results = self.collector.harvest(tab)
        self.assertEqual(len(results), 1)
        self.assertEqual(
            results[0].headers,
            {"content-type": "application/json; charset=utf-8"},
        )
        self.assertNotIn("Set-Cookie", results[0].headers)
        self.assertNotIn("set-cookie", results[0].headers)

    def test_reset_clears_pending_ready_and_collected(self) -> None:
        tab = FakeTab()
        self.collector.install(tab)
        self._drive_json(
            tab, "1", "https://api.example.com/old", '{"from":"failed-attempt"}'
        )
        first = self.collector.harvest(tab)
        self.assertEqual(len(first), 1)

        self.collector.reset()
        self.assertEqual(self.collector.results(), [])

        self._drive_json(
            tab, "2", "https://api.example.com/new", '{"from":"success-attempt"}'
        )
        second = self.collector.harvest(tab)
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0].body, '{"from":"success-attempt"}')
        self.assertNotIn("failed-attempt", second[0].body)
