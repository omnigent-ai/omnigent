from __future__ import annotations

import asyncio
import threading

from omnigent.server.request_work import request_scoped_thread


def test_request_scoped_thread_drains_mutation_before_cancellation() -> None:
    async def scenario() -> None:
        started = threading.Event()
        release = threading.Event()
        completed: list[bool] = []

        def write() -> None:
            started.set()
            assert release.wait(5)
            completed.append(True)

        task = asyncio.create_task(request_scoped_thread(write))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            release.set()
            try:
                await asyncio.wait_for(task, 5)
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("request cancellation did not propagate")
            assert completed == [True]
        finally:
            release.set()

    asyncio.run(scenario())
