from __future__ import annotations

from types import SimpleNamespace

import pytest

from dyspark import egress as egress_module
from dyspark.config import DEFAULT_IP_ECHO_URLS
from dyspark.egress import EgressError, lookup


class FakeResponse:
    def __init__(self, body: str, status: int = 200):
        self._body = body
        self.status = status
        self.ok = 200 <= status < 400

    def text(self) -> str:
        return self._body


class FakePage:
    def __init__(self, outcome):
        self.outcome = outcome
        self.urls: list[str] = []
        self.closed = False

    def goto(self, url, **kwargs):
        self.urls.append(url)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def inner_text(self, selector):
        return ""

    def close(self):
        self.closed = True


class FakeContext:
    """Hands out one fresh tab per new_page() call; an exception poisons only that tab."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.pages: list[FakePage] = []

    def new_page(self):
        page = FakePage(self.outcomes[len(self.pages)])
        self.pages.append(page)
        return page


def test_failed_navigation_does_not_poison_the_next_service():
    context = FakeContext(
        [
            RuntimeError("Page.goto: net::ERR_HTTP_RESPONSE_CODE_FAILURE"),
            FakeResponse("119.91.206.33\n"),
        ]
    )

    assert lookup(context, ["https://a.invalid/", "https://b.invalid/"]) == "119.91.206.33"
    assert [page.urls for page in context.pages] == [
        ["https://a.invalid/"],
        ["https://b.invalid/"],
    ]
    assert all(page.closed for page in context.pages)


def test_http_error_status_is_skipped_and_reported():
    context = FakeContext(
        [
            FakeResponse("blocked", status=400),
            FakeResponse("bad gateway", status=502),
        ]
    )

    with pytest.raises(EgressError) as excinfo:
        lookup(context, ["https://a.invalid/", "https://b.invalid/"])

    message = str(excinfo.value)
    assert "https://a.invalid/" in message and "http 400" in message
    assert "https://b.invalid/" in message and "http 502" in message
    assert len(context.pages) == 2
    assert all(page.closed for page in context.pages)


def test_single_tab_never_receives_a_second_navigation():
    context = FakeContext(
        [
            RuntimeError("Page.goto: net::ERR_CONNECTION_REFUSED"),
            RuntimeError("Page.goto: net::ERR_CONNECTION_REFUSED"),
            FakeResponse("119.93.206.33"),
        ]
    )

    assert lookup(context, ["https://a.invalid/", "https://b.invalid/", "https://c.invalid/"]) == (
        "119.93.206.33"
    )
    assert all(len(page.urls) == 1 for page in context.pages)
    assert all(page.closed for page in context.pages)


def test_ipv6_answer_is_used_only_as_fallback():
    context = FakeContext(
        [
            FakeResponse("no address here"),
            FakeResponse("2001:4860:4860::8888"),
        ]
    )

    assert lookup(context, ["https://a.invalid/", "https://b.invalid/"]) == "2001:4860:4860::8888"


def test_overall_budget_stops_probing_more_services(monkeypatch):
    # deadline, first probe start, then the budget is spent for every later service
    clock = iter([0.0, 0.0, 0.05, 0.05, 0.05])
    monkeypatch.setattr(
        egress_module, "time", SimpleNamespace(monotonic=lambda: next(clock))
    )
    context = FakeContext([RuntimeError("connection timed out")] * 3)

    with pytest.raises(EgressError) as excinfo:
        lookup(
            context,
            ["https://a.invalid/", "https://b.invalid/", "https://c.invalid/"],
            budget_ms=30,
        )

    message = str(excinfo.value)
    assert "connection timed out" in message
    assert "https://b.invalid/ (time budget exhausted)" in message
    assert "https://c.invalid/ (time budget exhausted)" in message
    assert len(context.pages) == 1
    assert context.pages[0].closed


def test_default_echo_services_put_china_reachable_ones_first():
    assert DEFAULT_IP_ECHO_URLS[0] == "https://ip.3322.net/"
    assert DEFAULT_IP_ECHO_URLS[-1] == "https://api.ipify.org/?format=json"
    assert len(set(DEFAULT_IP_ECHO_URLS)) == len(DEFAULT_IP_ECHO_URLS)
