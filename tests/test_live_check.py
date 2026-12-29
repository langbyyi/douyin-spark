from __future__ import annotations

import time
from datetime import UTC
from types import SimpleNamespace

import pytest

from dyspark import egress as egress_module
from dyspark import login as login_module
from dyspark.account_health import HealthStore
from dyspark.account_profile import OwnProfile
from dyspark.chat import PageState
from dyspark.egress import EgressError
from dyspark.live_check import check_live_environment
from dyspark.session import LiveSession
from dyspark.store import DataDir, LoginRecord

LOGIN_IP = "119.91.206.33"


def make_record(**overrides) -> LoginRecord:
    values = dict(
        account="acc",
        egress_ip=LOGIN_IP,
        proxy="",
        proxy_fingerprint="",
        profile_dir="",
        host="test-host",
        environment="local",
        logged_in_at="2026-12-29T00:00:00+08:00",
        nickname="nick",
        user_id="user-1",
        profile_updated_at="",
        avatar_url="",
    )
    values.update(overrides)
    return LoginRecord(**values)


class FakeSession:
    def __init__(self, ip_result, *, state=PageState.READY, profile=None):
        self.ip_result = ip_result
        self.state = state
        self.profile = profile if profile is not None else OwnProfile("nick", "user-1")
        self.ip_calls = 0

    def egress_ip(self) -> str:
        self.ip_calls += 1
        if isinstance(self.ip_result, Exception):
            raise self.ip_result
        return self.ip_result

    def page_state(self) -> PageState:
        return self.state

    def own_profile(self) -> OwnProfile | None:
        return self.profile


def run_gate(tmp_path, session, record=None, account_proxy=None):
    settings = SimpleNamespace(ip_policy="exact", zone=UTC, data_dir=tmp_path)
    account = SimpleNamespace(name="acc", proxy=account_proxy)
    health = HealthStore(tmp_path)
    result = check_live_environment(
        session, record or make_record(), account, settings, health=health
    )
    return result, health.view("acc")


def test_unavailable_egress_lookup_is_skipped_not_fatal(tmp_path):
    session = FakeSession(EgressError("无法确定出口 IP，所有查询服务均失败：https://a.invalid/"))

    result, health = run_gate(tmp_path, session)

    assert result.ok is True
    assert result.status == "ready"
    assert result.current_ip is None
    assert "出口IP未能确认，已跳过比对" in result.reason
    assert "抖音用户标识一致" in result.reason
    assert health["status"] == "ready"
    assert health["paused"] is False
    assert health["current_ip"] is None


def test_mismatched_egress_ip_still_blocks(tmp_path):
    session = FakeSession("1.2.3.4")

    result, health = run_gate(tmp_path, session)

    assert result.ok is False
    assert result.status == "ip_mismatch"
    assert result.current_ip == "1.2.3.4"
    assert health["paused"] is True


def test_missing_login_baseline_skips_lookup_entirely(tmp_path):
    session = FakeSession(LOGIN_IP)

    result, health = run_gate(tmp_path, session, record=make_record(egress_ip=""))

    assert result.ok is True
    assert result.status == "ready"
    assert session.ip_calls == 0
    assert "登录时未记录出口IP，已跳过比对" in result.reason
    assert health["status"] == "ready"


def test_unknown_ip_does_not_hide_page_or_identity_problems(tmp_path):
    blocked_page = FakeSession(EgressError("down"), state=PageState.VERIFY)
    result, health = run_gate(tmp_path, blocked_page)
    assert result.ok is False
    assert result.status == "blocked"
    assert health["paused"] is True

    other_user = FakeSession(
        EgressError("down"), profile=OwnProfile("nick", "someone-else")
    )
    result, health = run_gate(tmp_path, other_user)
    assert result.ok is False
    assert result.status == "blocked"
    assert "当前抖音用户与登录记录不同" in result.reason


def test_live_session_reuses_recent_egress_failure(monkeypatch):
    lookups: list[object] = []

    def unavailable(context, urls):
        lookups.append(urls)
        raise EgressError("无法确定出口 IP，所有查询服务均失败：https://a.invalid/")

    monkeypatch.setattr(egress_module, "lookup", unavailable)
    session = object.__new__(LiveSession)
    session.settings = SimpleNamespace(ip_echo_urls=("https://a.invalid/",))
    session.context = object()
    session._egress_failure = None

    for _ in range(3):
        with pytest.raises(EgressError):
            session.egress_ip()

    assert len(lookups) == 1


def test_live_session_retries_after_cooldown_and_clears_failure(monkeypatch):
    monkeypatch.setattr(egress_module, "lookup", lambda context, urls: LOGIN_IP)
    session = object.__new__(LiveSession)
    session.settings = SimpleNamespace(ip_echo_urls=("https://a.invalid/",))
    session.context = object()
    session._egress_failure = (time.monotonic() - 10_000, "old failure")

    assert session.egress_ip() == LOGIN_IP
    assert session._egress_failure is None


class FakeNotifier:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def push(self, title: str, body: str, **kwargs):
        self.sent.append((title, body))


class FakeChat:
    def __init__(self):
        self.page = SimpleNamespace(wait_for_timeout=lambda ms: None)

    def state(self, wait_s: float = 0) -> PageState:
        return PageState.READY

    def own_profile(self) -> OwnProfile:
        return OwnProfile("nick", "user-1")


def login_settings(tmp_path):
    return SimpleNamespace(
        data_dir=tmp_path,
        zone=UTC,
        ip_policy="exact",
        cloud=False,
        ip_echo_urls=("https://a.invalid/",),
    )


def test_login_saves_record_without_egress_ip_when_lookup_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(
        login_module.egress,
        "lookup",
        lambda context, urls: (_ for _ in ()).throw(EgressError("查询服务均失败")),
    )
    notifier = FakeNotifier()
    account = SimpleNamespace(name="acc", proxy=None)

    record = login_module.complete_login(
        login_settings(tmp_path), account, object(), FakeChat(), notifier
    )

    assert record.egress_ip == ""
    saved = LoginRecord.load(DataDir(tmp_path).login_file("acc"))
    assert saved is not None and saved.egress_ip == ""
    health = HealthStore(tmp_path).view("acc")
    assert health["status"] == "ready"
    assert health["paused"] is False
    assert "出口IP未记录" in health["reason"]
    assert notifier.sent == [("登录成功", "账号 acc 已登录，出口IP未记录")]


def test_login_saves_egress_ip_and_still_rejects_change(tmp_path, monkeypatch):
    notifier = FakeNotifier()
    account = SimpleNamespace(name="acc", proxy=None)
    monkeypatch.setattr(login_module.egress, "lookup", lambda context, urls: LOGIN_IP)

    record = login_module.complete_login(
        login_settings(tmp_path), account, object(), FakeChat(), notifier
    )
    assert record.egress_ip == LOGIN_IP

    monkeypatch.setattr(login_module.egress, "lookup", lambda context, urls: "1.2.3.4")
    with pytest.raises(login_module.LoginError, match="登录期间出口IP由"):
        login_module.complete_login(
            login_settings(tmp_path),
            account,
            object(),
            FakeChat(),
            FakeNotifier(),
            initial_ip=LOGIN_IP,
        )


def test_initial_login_ip_failure_is_not_a_login_error(tmp_path, monkeypatch):
    monkeypatch.setattr(
        login_module.egress,
        "lookup",
        lambda context, urls: (_ for _ in ()).throw(EgressError("查询服务均失败")),
    )
    settings = SimpleNamespace(ip_echo_urls=(".invalid",), data_dir=tmp_path)
    account = SimpleNamespace(name="acc", proxy=None)

    assert login_module.initial_login_ip(settings, account, object()) is None
