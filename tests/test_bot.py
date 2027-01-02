import asyncio
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import AsyncMock, MagicMock, call, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs

import main


class FakeResponse(io.BytesIO):
    def __init__(self, result=None, status=200, raw=None):
        super().__init__(raw if raw is not None else json.dumps(result).encode())
        self.status = status

    def getcode(self):
        return self.status


def http_error(status, result=None):
    # No real URL or token in the mock HTTP errors.
    return HTTPError(
        "https://example.invalid/", status, "simulated", {},
        io.BytesIO(json.dumps(result or {}).encode()),
    )


def event(area, extra="Ngày 23/12/2026; 8h-10h"):
    return f"KHU VỰC: {area}\n{extra}"


def legacy_hash(content):
    return hashlib.md5(content.encode("utf-8")).hexdigest()


class BotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.log = Path(temp.name) / "sent_logs.txt"
        for fixture in (
            patch.object(main, "LOG_FILE", self.log),
            patch.object(main, "TELEGRAM_TOKEN", "FAKE_TOKEN_FOR_TESTS"),
        ):
            fixture.start()
            self.addCleanup(fixture.stop)
        # All HTTP calls and retry delays are simulated, including accidental calls.
        net = patch.object(main.urllib.request, "urlopen")
        self.urlopen = net.start()
        self.addCleanup(net.stop)
        self.urlopen.side_effect = AssertionError("Unexpected HTTP call")
        sleep = patch.object(main.time, "sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)
        self.output = io.StringIO()
        capture = redirect_stdout(self.output)
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def respond(self, *items):
        self.urlopen.side_effect = items

    def logs(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_empty_result_fails_without_sending(self):
        for content in (None, "", " \n\t\xa0"):
            with self.subTest(content=content), self.assertRaisesRegex(RuntimeError, "EVN_EMPTY"):
                main.process_events(content)
        self.urlopen.assert_not_called()
        self.assertEqual(self.logs(), [])

    def test_bad_format_fails_before_any_delivery(self):
        for content in ([], "Đang tải...", "Địa bàn: Vinh Quang", "KHU VỰC:  ",
                        event("Hoài Đức") + "\nKHU VỰC:\n", "Không có lịch cúp điện. Lỗi tải"):
            with self.subTest(content=content), self.assertRaisesRegex(RuntimeError, "EVN_FORMAT_ERROR"):
                main.process_events(content)
        self.urlopen.assert_not_called()
        self.assertEqual(self.logs(), [])

    def test_explicit_no_schedule_is_success(self):
        for notice in (" KHÔNG CÓ LỊCH\nngừng giảm cung cấp điện. ",
                       "Không có lịch ngừng cung cấp điện", "Không có lịch cúp điện!"):
            self.assertEqual(main.process_events(notice), 0)
        self.assertEqual(self.output.getvalue().count("status=NO_SCHEDULE"), 3)
        self.urlopen.assert_not_called()
        self.assertEqual(self.logs(), [])

    def test_lam_ha_dated_notice_from_evn(self):
        notice = ("HIỆN TẠI ĐIỆN LỰC ĐIỆN LỰC LÂM HÀ\n"
                  "KHÔNG CÓ LỊCH NGỪNG GIẢM CUNG CẤP ĐIỆN\n\n"
                  "TỪ NGÀY 02-01-2027\nĐẾN NGÀY 06-01-2027")
        self.assertEqual(len(notice), 112)
        self.assertEqual(main.process_events(notice), 0)
        self.assertIn("status=NO_SCHEDULE", self.output.getvalue())
        self.assertEqual(main.process_events(notice.replace("ĐIỆN LỰC ", "", 1).lower()), 0)
        self.urlopen.assert_not_called()
        self.assertEqual(self.logs(), [])

    def test_invalid_dated_notice_does_not_hide_errors(self):
        notice = ("Hiện tại Điện lực Lâm Hà không có lịch ngừng giảm cung cấp điện "
                  "từ ngày 02-01-2027 đến ngày 06-01-2027")
        for bad in (notice.replace("Lâm Hà", "Đà Lạt"), notice + " Lỗi tải",
                    notice.replace("06-01", "31-02"), notice.replace("06-01", "01-01"),
                    notice.removesuffix("06-01-2027")):
            with self.subTest(bad=bad), self.assertRaisesRegex(RuntimeError, "EVN_FORMAT_ERROR"):
                main.process_events(bad)
        self.urlopen.assert_not_called()
        self.assertEqual(self.logs(), [])

    def test_heading_is_not_an_event_and_unwatched_areas_are_counted(self):
        content = "Hoài Đức\n" + event("Đà Lạt") + "\n" + event("Bảo Lộc")
        self.assertEqual(main.process_events(content), 0)
        self.assertIn("status=NO_MATCH", self.output.getvalue())
        self.assertIn("total=2 matched=0 history=0 repeated=0 new=0", self.output.getvalue())
        self.urlopen.assert_not_called()
        self.assertEqual(self.logs(), [])

    def test_only_history_and_repeats(self):
        old = event("Vinh Quang")
        self.log.write_text(legacy_hash(old) + "\n")
        self.assertEqual(main.process_events("\n".join([old, old, event("Khác")])), 0)
        self.assertIn("status=ALREADY_SENT", self.output.getvalue())
        self.assertIn("total=3 matched=2 history=1 repeated=1 new=0", self.output.getvalue())
        self.urlopen.assert_not_called()
        self.assertEqual(self.logs(), [legacy_hash(old)])

    def test_mixed_counts_and_no_raw_evn_dump(self):
        old, new = event("Tân Hà Lâm Hà"), event("Hoài Đức", "PRIVATE_DETAIL")
        self.log.write_text(legacy_hash(old) + "\n")
        self.respond(FakeResponse({"ok": True}))
        self.assertEqual(main.process_events("\n".join([old, new, new, event("Khác")])), 1)
        output = self.output.getvalue()
        self.assertIn("status=SENT", output)
        self.assertIn("total=4 matched=3 history=1 repeated=1 new=1 sent=1 failed=0", output)
        self.assertNotIn("PRIVATE_DETAIL", output)
        self.assertEqual(self.logs(), [legacy_hash(old), legacy_hash(new)])
        self.assertEqual(self.urlopen.call_count, 1)

    def test_failed_delivery_is_not_no_new_schedule(self):
        self.respond(FakeResponse({"ok": True}), http_error(400))
        first, second = event("Hoài Đức"), event("Vinh Quang")
        with self.assertRaisesRegex(RuntimeError, "chưa gửi"):
            main.process_events("\n".join([first, second, second]))
        self.assertIn("status=TELEGRAM_FAILED", self.output.getvalue())
        self.assertIn("history=0 repeated=1 new=2 sent=1 failed=1", self.output.getvalue())
        self.assertEqual(self.logs(), [legacy_hash(first)])

    def test_result_table_timeout_distinguishes_blank_from_unavailable(self):
        api = MagicMock(TimeoutError=TimeoutError)
        browser = AsyncMock()
        page = browser.new_context.return_value.new_page.return_value
        driver = api.async_playwright.return_value.__aenter__.return_value
        driver.chromium.launch = AsyncMock(return_value=browser)
        page.locator = MagicMock()
        with patch.dict("sys.modules", {"playwright.async_api": api}), patch("asyncio.sleep"):
            for texts, code in [(["  "], "EVN_EMPTY"), ([], "EVN_UNAVAILABLE"),
                                (["hidden"], "EVN_UNAVAILABLE")]:
                page.wait_for_selector.side_effect = [None, TimeoutError()]
                page.locator.return_value.all_text_contents = AsyncMock(return_value=texts)
                with self.subTest(texts=texts), self.assertRaisesRegex(RuntimeError, code):
                    asyncio.run(main.run())
        self.assertEqual(browser.close.await_count, 3)
        self.urlopen.assert_not_called()
        self.assertEqual(self.logs(), [])

    def test_all_three_areas_and_ignore_unmatched(self):
        events = [event("VINH QUANG"), event("tân hà lâm hà"), event("Hoài Đức")]
        self.respond(*(FakeResponse({"ok": True}) for _ in events))
        self.assertEqual(main.process_events("\n".join(events + [event("Khác")])), 3)
        self.assertEqual(self.logs(), list(map(legacy_hash, events)))
        self.assertEqual(self.urlopen.call_count, 3)

    def test_one_event_matching_multiple_areas_is_sent_once(self):
        item = event("Vinh Quang, Hoài Đức")
        self.respond(FakeResponse({"ok": True}))
        self.assertEqual(main.process_events(item), 1)
        data = parse_qs(self.urlopen.call_args.args[0].data.decode())
        self.assertIn("Vinh Quang, Hoài Đức", data["text"][0])

    def test_success_is_recorded_only_after_confirmation(self):
        item = event("Vinh Quang")
        def confirm(*args, **kwargs):
            self.assertEqual(self.logs(), [])
            return FakeResponse({"ok": True})
        self.urlopen.side_effect = confirm
        self.assertEqual(main.process_events(item), 1)
        self.assertEqual(self.logs(), [legacy_hash(item)])

    def test_no_duplicate_with_existing_log_or_repeated_event(self):
        old = event("Vinh Quang")
        new = event("Hoài Đức")
        self.log.write_text(legacy_hash(old) + "\n")
        self.respond(FakeResponse({"ok": True}))
        self.assertEqual(main.process_events("\n".join((old, new, new))), 1)
        self.assertEqual(main.process_events(new), 0)
        self.assertEqual(self.urlopen.call_count, 1)
        self.assertEqual(self.logs(), [legacy_hash(old), legacy_hash(new)])

    def test_network_error_then_success(self):
        item = event("Tân Hà Lâm Hà")
        self.respond(URLError("simulated"), TimeoutError(), FakeResponse({"ok": True}))
        self.assertEqual(main.process_events(item), 1)
        self.assertEqual(self.urlopen.call_count, 3)
        self.assertEqual(self.sleep.call_args_list, [call(1), call(2)])
        self.assertEqual(self.logs(), [legacy_hash(item)])

    def test_permanent_failure_leaves_no_history(self):
        item = event("Hoài Đức")
        self.respond(http_error(401, {"ok": False, "error_code": 401}))
        with self.assertRaises(RuntimeError):
            main.process_events(item)
        self.assertEqual(self.logs(), [])
        self.assertEqual(self.urlopen.call_count, 1)
        self.sleep.assert_not_called()

    def test_exhausted_retries_then_next_run(self):
        item = event("Vinh Quang")
        self.respond(*(http_error(503) for _ in range(3)))
        with self.assertRaises(RuntimeError):
            main.process_events(item)
        self.assertEqual(self.logs(), [])
        self.assertEqual(self.urlopen.call_count, 3)
        # A later run retries the unrecorded event, then suppresses duplicates.
        self.respond(FakeResponse({"ok": True}))
        self.assertEqual(main.process_events(item), 1)
        self.assertEqual(main.process_events(item), 0)
        self.assertEqual(self.logs(), [legacy_hash(item)])

    def test_rate_limit_honors_retry_after(self):
        self.respond(
            http_error(429, {"ok": False, "error_code": 429,
                             "parameters": {"retry_after": 7}}),
            FakeResponse({"ok": True}),
        )
        self.assertTrue(main.send_telegram("test"))
        self.sleep.assert_called_once_with(7)

    def test_long_rate_limit_defers_instead_of_retrying_too_early(self):
        self.respond(http_error(429, {"parameters": {"retry_after": 120}}))
        self.assertFalse(main.send_telegram("test"))
        self.sleep.assert_not_called()
        self.assertEqual(self.urlopen.call_count, 1)

    def test_http_success_with_api_error_is_not_success(self):
        self.respond(FakeResponse({"ok": False, "error_code": 400}))
        with self.assertRaises(RuntimeError):
            main.process_events(event("Vinh Quang"))
        self.assertEqual(self.logs(), [])
        self.sleep.assert_not_called()

    def test_http_503_then_success(self):
        self.respond(http_error(503), FakeResponse({"ok": True}))
        self.assertTrue(main.send_telegram("test"))
        self.sleep.assert_called_once_with(1)

    def test_rate_limit_in_2xx_response(self):
        self.respond(
            FakeResponse({"ok": False, "error_code": 429,
                          "parameters": {"retry_after": 4}}),
            FakeResponse({"ok": True}),
        )
        self.assertTrue(main.send_telegram("test"))
        self.sleep.assert_called_once_with(4)

    def test_api_false_without_error_code_does_not_record_success(self):
        self.respond(FakeResponse({"ok": False}))
        with self.assertRaises(RuntimeError):
            main.process_events(event("Vinh Quang"))
        self.assertEqual(self.logs(), [])

    def test_malformed_response_is_retried(self):
        self.respond(FakeResponse(raw=b"not json"), FakeResponse({"ok": True}))
        self.assertTrue(main.send_telegram("test"))
        self.assertEqual(self.urlopen.call_count, 2)

    def test_partial_failure_other_successes_still_saved(self):
        first, second, third = map(event, ("Vinh Quang", "Tân Hà Lâm Hà", "Hoài Đức"))
        self.respond(FakeResponse({"ok": True}), http_error(400), FakeResponse({"ok": True}))
        with self.assertRaises(RuntimeError):
            main.process_events("\n".join((first, second, third)))
        self.assertEqual(self.logs(), [legacy_hash(first), legacy_hash(third)])
        self.respond(FakeResponse({"ok": True}))
        self.assertEqual(main.process_events("\n".join((first, second, third))), 1)
        self.assertEqual(self.logs(), [legacy_hash(first), legacy_hash(third), legacy_hash(second)])

    def test_duplicate_failed_event_has_only_one_retry_budget(self):
        item = event("Vinh Quang")
        self.respond(*(http_error(500) for _ in range(3)))
        with self.assertRaises(RuntimeError):
            main.process_events("\n".join((item, item)))
        self.assertEqual(self.urlopen.call_count, 3)
        self.assertEqual(self.logs(), [])

    def test_html_content_is_escaped_and_sent_using_post(self):
        self.respond(FakeResponse({"ok": True}))
        main.process_events(event("Hoài Đức", "A & B < C > D"))
        request = self.urlopen.call_args.args[0]
        data = parse_qs(request.data.decode())
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(self.urlopen.call_args.kwargs["timeout"], 15)
        self.assertEqual(data["parse_mode"], ["HTML"])
        self.assertIn("A &amp; B &lt; C &gt; D", data["text"][0])
        self.assertIn("<b>", data["text"][0])

    def test_missing_token_fails_before_scraping_or_http(self):
        with patch.object(main, "TELEGRAM_TOKEN", None):
            self.assertFalse(main.send_telegram("test"))
            with self.assertRaisesRegex(RuntimeError, "TELEGRAM_BOT_TOKEN"):
                asyncio.run(main.run())
        self.urlopen.assert_not_called()
        self.assertEqual(self.logs(), [])

    def test_error_does_not_print_token_or_url(self):
        self.respond(*(URLError("https://api.telegram.org/botFAKE_TOKEN_FOR_TESTS/sendMessage")
                       for _ in range(3)))
        self.assertFalse(main.send_telegram("test"))
        self.assertNotIn("FAKE_TOKEN_FOR_TESTS", self.output.getvalue())
        self.assertNotIn("api.telegram.org", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
