"""Pytest entry point for the shared browser-only chat session contract."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator

import pytest
from playwright.sync_api import Page

from tests.browser_ui.chat.session_contract import ChatSessionContract, chat_session_handle
from tests.browser_ui.conftest import BrowserContract


@pytest.fixture
def chat_session_contract(
    page: Page,
    browser_contract: BrowserContract,
) -> Iterator[ChatSessionContract]:
    """Renderable idle chat backend with mutable history, catalog, and events."""
    yield from chat_session_handle(page, browser_contract)


_SCROLL_WRITERS = r"""() => {
    const selector = '[data-virtualized-transcript], [role="log"] > div';
    window.__scrollWrites = [];
    window.__stopScrollRecording = false;
    const details = (scroller) => ({
        marker: scroller.hasAttribute('data-virtualized-transcript'),
        overflowAnchor: getComputedStyle(scroller).overflowAnchor,
        spacerHeight: scroller.firstElementChild?.lastElementChild?.style.height,
    });
    const sample = (method, scroller, extra = {}) => {
        window.__scrollWrites.push({
            time: performance.now(), method,
            scrollTop: scroller.scrollTop,
            scrollHeight: scroller.scrollHeight,
            clientHeight: scroller.clientHeight,
            ...details(scroller), ...extra,
        });
    };
    const record = (scroller, method, args, write) => {
        const entry = {
            time: performance.now(), method, args,
            before: scroller.scrollTop,
            scrollHeight: scroller.scrollHeight,
            clientHeight: scroller.clientHeight,
            stack: new Error().stack.split('\n').slice(0, 13).join('\n'),
            ...details(scroller),
        };
        window.__scrollWrites.push(entry);
        try {
            return write();
        } finally {
            entry.after = scroller.scrollTop;
            entry.scrollHeightAfter = scroller.scrollHeight;
            entry.clientHeightAfter = scroller.clientHeight;
            entry.spacerHeightAfter = scroller.firstElementChild?.lastElementChild?.style.height;
        }
    };
    const descriptor = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollTop');
    Object.defineProperty(Element.prototype, 'scrollTop', {
        ...descriptor,
        set(value) {
            if (!this.matches(selector)) return descriptor.set.call(this, value);
            return record(this, 'scrollTop', [value], () => descriptor.set.call(this, value));
        },
    });
    for (const method of ['scroll', 'scrollTo', 'scrollBy', 'scrollIntoView']) {
        const original = Element.prototype[method];
        Element.prototype[method] = function(...args) {
            const scroller = method === 'scrollIntoView'
                ? this.closest(selector)
                : this.matches(selector) ? this : null;
            if (!scroller) return original.apply(this, args);
            return record(scroller, method, args, () => original.apply(this, args));
        };
    }
    document.addEventListener('scroll', (event) => {
        const scroller = event.target;
        if (!(scroller instanceof Element) || !scroller.matches(selector)) return;
        sample('scroll', scroller);
    }, true);
    document.addEventListener('focusin', (event) => {
        const scroller = document.querySelector(selector);
        if (scroller) sample('focusin', scroller, {
            target: event.target.tagName,
            withinTranscript: scroller.contains(event.target),
        });
    }, true);
    const NativeResizeObserver = window.ResizeObserver;
    let observerId = 0;
    window.ResizeObserver = class extends NativeResizeObserver {
        constructor(callback) {
            const id = ++observerId;
            const stack = new Error().stack.split('\n').slice(0, 13).join('\n');
            super((entries, observer) => {
                const scroller = document.querySelector(selector);
                if (!scroller) return callback(entries, observer);
                sample('resize-before', scroller, {
                    observer: id, stack,
                    targets: entries.map(({target, borderBoxSize}) => ({
                        tag: target.tagName,
                        class: String(target.className).slice(0, 120),
                        blockSize: borderBoxSize?.[0]?.blockSize,
                        styleHeight: target.style.height,
                    })),
                });
                try {
                    return callback(entries, observer);
                } finally {
                    sample('resize-after', scroller, {observer: id});
                }
            });
        }
    };
    const frame = () => {
        if (window.__stopScrollRecording) return;
        const scroller = document.querySelector(selector);
        if (scroller) sample('frame', scroller);
        requestAnimationFrame(frame);
    };
    requestAnimationFrame(frame);
}"""


@pytest.fixture
def dump_transcript_scroll_writes(page: Page) -> Callable[[], None]:
    """Record transcript writers from navigation and print them at the requested checkpoint."""
    page.add_init_script(f"({_SCROLL_WRITERS})()")

    def dump() -> None:
        for entry in page.evaluate(
            "() => { window.__stopScrollRecording = true; return window.__scrollWrites; }"
        ):
            print("TRANSCRIPT_SCROLL_WRITE " + json.dumps(entry, sort_keys=True))

    return dump
