"""Closure evidence remains independent of cancellation and unrelated traffic."""

import asyncio
from unittest.mock import Mock

import pytest

from omnigent.inner.egress.grant_traffic import ProxyGrantTraffic


@pytest.mark.parametrize("outcome", ["closed", "cancelled", "error", "missing"])
async def test_transport_receipt_is_required_after_handler_finishes(outcome):
    traffic = ProxyGrantTraffic()
    destination = ("api.example.test", 443)
    receipt = asyncio.get_running_loop().create_future()
    writer = Mock()
    protocol = writer.transport.get_protocol.return_value
    protocol._get_close_waiter.return_value = None if outcome == "missing" else receipt
    handler = asyncio.create_task(asyncio.Event().wait())
    traffic.track_task(destination, handler)
    traffic.track_writer(destination, writer)
    traffic.track_writer(destination, writer)
    handler.cancel()
    await asyncio.gather(handler, return_exceptions=True)
    assert not traffic.stopped(destination)
    assert traffic.stopped(("other.example.test", 443))
    if outcome != "missing":
        observed = asyncio.Event()
        receipt.add_done_callback(lambda _: observed.set())
        if outcome == "cancelled":
            receipt.cancel()
        elif outcome == "error":
            receipt.set_exception(ConnectionError("closure unavailable"))
        else:
            receipt.set_result(None)
        await asyncio.wait_for(observed.wait(), 1)
    assert traffic.stopped(destination) is (outcome == "closed")


async def test_new_epoch_does_not_hide_old_transport_closure():
    traffic = ProxyGrantTraffic()
    destination = ("api.example.test", 443)
    receipts = [asyncio.get_running_loop().create_future() for _ in range(2)]
    for epoch, receipt in enumerate(receipts):
        writer = Mock()
        writer.transport.get_protocol.return_value._get_close_waiter.return_value = receipt
        traffic.track_writer(destination, writer, epoch)
    assert not traffic.stopped(destination, before_epoch=1)
    closed = asyncio.Event()
    receipts[0].add_done_callback(lambda _: closed.set())
    receipts[0].set_result(None)
    await asyncio.wait_for(closed.wait(), 1)
    assert traffic.stopped(destination, before_epoch=1)
    assert not traffic.stopped(destination, before_epoch=2)
    failed = asyncio.Event()
    receipts[1].add_done_callback(lambda _: failed.set())
    receipts[1].cancel()
    await asyncio.wait_for(failed.wait(), 1)
    assert traffic.stopped(destination, before_epoch=1)
    assert not traffic.stopped(destination, before_epoch=2)
