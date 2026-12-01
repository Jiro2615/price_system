"""No live orders or browsers: exercise the actual CLI teardown with synthetic hangs."""
import asyncio
from contextlib import ExitStack, contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from scripts import rakuten_listing_batch_execute as batch
from scripts.listing.batch_shutdown import finish_item
from test_listing_batch_fast_pipeline import arguments


class ShutdownTests(unittest.TestCase):
    def test_stuck_cancellation_cannot_hide_primary_exception_or_leave_process_running(self):
        # A reader that never acknowledges cancellation. The outer subprocess
        # timeout protects the test even if ordinary unbounded cleanup returns.
        program = """
import asyncio
from scripts.listing.batch_shutdown import run_listing_cli
async def reader():
    while True:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            continue
async def main():
    asyncio.create_task(reader())
    await asyncio.sleep(0)
    raise ValueError('simulated')
run_listing_cli(main(), timeout=.05)
"""
        result = subprocess.run([sys.executable, "-B", "-c", program], cwd=Path(batch.__file__).parents[1],
                                capture_output=True, text=True, timeout=8)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("LISTING_BATCH_ABORT error=ValueError", result.stdout)
        self.assertIn("LISTING_BATCH_CLEANUP_TIMEOUT", result.stdout)
        self.assertIn(":reader", result.stdout)
        self.assertIn("ValueError: simulated", result.stderr)


class ItemBoundaryTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(os.environ.get("RUN_LISTING_OFFLINE_CHROME") == "1", "disposable offline Chrome")
    async def test_real_driver_and_private_browser_are_closed(self):
        from playwright.async_api import async_playwright
        from scripts.listing.batch_local_data import LazyAmazonPages
        async def factory():
            driver = await async_playwright().start()
            try:
                browser = await driver.chromium.launch(channel="chrome", headless=True, args=["--disable-background-networking"])
                context = await browser.new_context(offline=True)
                return driver, browser, context, await context.new_page()
            except BaseException:
                await driver.stop()
                raise
        pages = LazyAmazonPages(factory, 2)
        try:
            first, second = await asyncio.gather(pages.get(1), pages.get(2))
            browser = first.context.browser
            self.assertIsNot(first, second)
            self.assertEqual([first.url, second.url], ["about:blank", "about:blank"])
            self.assertTrue(browser.is_connected())
        finally:
            await pages.close()
        self.assertFalse(browser.is_connected())
        await pages.close()

    async def test_cancel_does_not_release_lease_during_write_or_repeat_it(self):
        entered, release = asyncio.Event(), asyncio.Event()
        events = []
        async def write():
            events.append("write")
            entered.set()
            await release.wait()
            events.append("saved")
        async def owner():
            try:
                await finish_item(write())
            finally:
                events.append("unlock")
            events.append("next-item")
        task = asyncio.create_task(owner())
        await entered.wait()
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
        self.assertEqual(events, ["write"])
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(events, ["write", "saved", "unlock"])

    async def test_success_and_abort_close_owned_driver_preserve_results(self):
        ids = ["B000TEST01", "B000TEST02", "B000TEST03"]
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as folder, ExitStack() as p:
                args = arguments(folder)
                args.prepare_workers = 1
                p.enter_context(patch.dict(os.environ, WEB_ORCHESTRATOR_MANAGED_RUN_ID="test"))
                for name in ("psycopg.connect", "requests.sessions.Session.request"):
                    p.enter_context(patch(name, side_effect=AssertionError("external action")))
                driver = Mock(stop=AsyncMock())
                p.enter_context(patch.object(batch, "create_amazon_page", new=AsyncMock(return_value=(driver,None,None,"page"))))
                p.enter_context(patch.object(batch, "fetch_amazon_result", new=AsyncMock(return_value={})))
                p.enter_context(patch.object(batch, "BatchLocalData"))
                p.enter_context(patch.object(batch, "KEEPA_PRECHECK_MIN_INTERVAL_SECONDS", 0))
                p.enter_context(patch.object(batch, "precheck_local_listing_exclusion", return_value=None))
                p.enter_context(patch.object(batch, "precheck_keepa_before_amazon", return_value=(None, {})))
                p.enter_context(patch.object(batch, "prepare_listing", side_effect=lambda req,**_: {"asin":req.asin, "listing_status":"business_ng"}))
                write = p.enter_context(patch.object(batch,"run_with_listing_write_slot",side_effect=AssertionError("unexpected write")))
                entered = []
                @contextmanager
                def turn(store, run, asin, **kw):
                    entered.append(asin)
                    if fail and asin == ids[1]:
                        raise ConnectionError("synthetic")
                    yield False
                p.enter_context(patch.object(batch, "listing_item_turn", side_effect=turn))
                log = io.StringIO()
                with redirect_stdout(log):
                    if fail:
                        with self.assertRaises(ConnectionError):
                            await batch.run_batch(args, ids)
                        self.assertIn("saved=1 total=3 next_unsaved=B000TEST02 error=ConnectionError", log.getvalue())
                    else:
                        self.assertEqual(await batch.run_batch(args, ids), 0)
                rows = [json.loads(row)["asin"] for row in (Path(folder)/"results.jsonl").read_text(encoding="utf8").splitlines()]
                self.assertEqual(rows, ids[:1] if fail else ids)
                self.assertEqual(entered, ids[:2] if fail else ids)
                driver.stop.assert_awaited_once()
                write.assert_not_called()
