"""Temporary probe: removing a route while one of its requests is being released."""

from __future__ import annotations

import asyncio

from playwright.async_api import Error, async_playwright

from tests._helpers.async_thread import run_in_fresh_loop


def test_unroute_probe(seeded_session: tuple[str, str]) -> None:
    base_url, _session_id = seeded_session

    async def drive() -> None:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            page = await browser.new_page()
            await page.goto(base_url)
            results = {}
            for unroute in (True, False):
                failures: list[str] = []
                for _attempt in range(40):
                    release = asyncio.Event()
                    held = asyncio.Event()
                    done = asyncio.Event()

                    async def delay(route, *, release=release, held=held, done=done):
                        held.set()
                        await release.wait()
                        try:
                            await route.continue_()
                        except Error as error:
                            failures.append(str(error))  # noqa: B023
                        done.set()

                    await page.route("**/v1/probe*", delay)
                    await page.evaluate("void fetch('/v1/probe', {method: 'DELETE'})")
                    await held.wait()
                    release.set()
                    if unroute:
                        await page.unroute("**/v1/probe*", delay)
                    await asyncio.wait_for(done.wait(), 10)
                    await page.unroute_all()
                results[unroute] = (len(failures), failures[:1])
            await browser.close()
            raise AssertionError(f"UNROUTELOG failures of 40, with unroute / without: {results}")

    run_in_fresh_loop(drive())
