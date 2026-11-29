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
    const lastSamples = new WeakMap();
    const describe = (target) => ({
        tag: target.tagName,
        class: String(target.className).slice(0, 120),
        bubble: target.closest('[data-bubble-key]')?.dataset.bubbleKey,
        style: target.getAttribute('style'),
    });
    const sample = (method, scroller, extra = {}) => {
        const entry = {
            time: performance.now(), method,
            scrollTop: scroller.scrollTop,
            scrollHeight: scroller.scrollHeight,
            clientHeight: scroller.clientHeight,
            ...details(scroller), ...extra,
        };
        window.__scrollWrites.push(entry);
        lastSamples.set(scroller, entry);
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
    const inspectLayout = (target, method, read) => {
        const scroller = target.closest(selector);
        if (!scroller || window.__stopScrollRecording) return read();
        const previous = lastSamples.get(scroller);
        const value = read();
        sample(method, scroller, {
            target: describe(target),
            measuredHeight: typeof value === 'number' ? value : value.height,
            previousTop: previous?.scrollTop,
            previousScrollHeight: previous?.scrollHeight,
            previousSpacerHeight: previous?.spacerHeight,
            stack: new Error().stack.split('\n').slice(0, 13).join('\n'),
        });
        return value;
    };
    const originalRect = Element.prototype.getBoundingClientRect;
    Element.prototype.getBoundingClientRect = function(...args) {
        return inspectLayout(this, 'getBoundingClientRect', () => originalRect.apply(this, args));
    };
    const offsetHeight = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'offsetHeight');
    Object.defineProperty(HTMLElement.prototype, 'offsetHeight', {
        ...offsetHeight,
        get() {
            return inspectLayout(this, 'offsetHeight', () => offsetHeight.get.call(this));
        },
    });
    new MutationObserver((records) => {
        if (window.__stopScrollRecording) return;
        const scroller = document.querySelector(selector);
        if (!scroller) return;
        const changes = records.filter(({target}) => scroller.contains(target));
        if (!changes.length) return;
        sample('mutations', scroller, {
            changes: changes.map((mutation) => {
                const {target, type, attributeName, oldValue, addedNodes, removedNodes} = mutation;
                const element = target instanceof Element ? target : target.parentElement;
                return {
                    type, attributeName, oldValue,
                    target: describe(element),
                    targetHeight: originalRect.call(element).height,
                    added: addedNodes.length, removed: removedNodes.length,
                };
            }),
        });
    }).observe(document, {
        subtree: true, childList: true, characterData: true,
        attributes: true, attributeOldValue: true,
        attributeFilter: ['class', 'style', 'data-code-highlighted'],
    });
    new PerformanceObserver((list) => {
        if (window.__stopScrollRecording) return;
        for (const entry of list.getEntries()) {
            window.__scrollWrites.push({
                method: 'longtask', time: entry.startTime, duration: entry.duration,
            });
        }
    }).observe({type: 'longtask', buffered: true});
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
