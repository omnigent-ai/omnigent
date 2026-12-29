"""Closure evidence remains independent of cancellation and unrelated traffic."""

import asyncio
import socket
from contextlib import suppress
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


@pytest.mark.parametrize("outcome", ["closed", "cancelled", "error"])
async def test_repeated_epochs_keep_one_earliest_receipt(outcome):
    traffic = ProxyGrantTraffic()
    destination = ("api.example.test", 443)
    receipt = asyncio.get_running_loop().create_future()
    writer = Mock()
    writer.transport.get_protocol.return_value._get_close_waiter.return_value = receipt
    for epoch in [7, 64, 3, *range(65, 128)]:
        traffic.track_writer(destination, writer, epoch)
    assert len(receipt._callbacks) == 1
    assert len(traffic._pending) == 1
    assert sum(map(len, traffic._pending.values())) == 1
    assert traffic.stopped(destination, before_epoch=3)
    assert not traffic.stopped(destination, before_epoch=4)
    completed = asyncio.Event()
    receipt.add_done_callback(lambda _: completed.set())
    if outcome == "closed":
        receipt.set_result(None)
    elif outcome == "cancelled":
        receipt.cancel()
    else:
        receipt.set_exception(ConnectionError("closure unavailable"))
    await asyncio.wait_for(completed.wait(), 1)
    assert not traffic._pending
    assert traffic.stopped(destination, before_epoch=3)
    assert traffic.stopped(destination, before_epoch=4) is (outcome == "closed")


@pytest.mark.parametrize("outcome", ["closed", "cancelled", "error"])
async def test_keepalive_writer_reuses_one_receipt_across_epochs(outcome):
    traffic = ProxyGrantTraffic()
    destination = ("api.example.test", 443)
    client, peer = socket.socketpair()
    peer.setblocking(False)
    with client, peer:
        _, writer = await asyncio.open_connection(sock=client)
        try:
            receipt = writer.transport.get_protocol()._get_close_waiter(writer)
            for epoch in range(64):
                traffic.track_writer(destination, writer, epoch)
                assert len(receipt._callbacks) == 1
                assert sum(map(len, traffic._pending.values())) == 1
                assert not traffic.stopped(destination, before_epoch=epoch + 1)
            completed = asyncio.Event()
            receipt.add_done_callback(lambda _: completed.set())
            if outcome == "cancelled":
                receipt.cancel()
            elif outcome == "error":
                receipt.set_exception(ConnectionError("closure unavailable"))
            if outcome != "closed":
                await asyncio.wait_for(completed.wait(), 1)
                assert not traffic._pending
                assert not traffic.stopped(destination)
            writer.write(b"alive")
            await writer.drain()
            assert (
                await asyncio.wait_for(asyncio.get_running_loop().sock_recv(peer, 5), 1)
                == b"alive"
            )
        finally:
            writer.close()
            with suppress(asyncio.CancelledError, ConnectionError):
                await asyncio.wait_for(writer.wait_closed(), 1)
            assert await asyncio.wait_for(asyncio.get_running_loop().sock_recv(peer, 1), 1) == b""
        await asyncio.wait_for(completed.wait(), 1)
        assert not traffic._pending
        assert traffic.stopped(destination) is (outcome == "closed")
