"""Freshness gate: stale event dates are dropped, future and undated facts kept."""

from __future__ import annotations

from datetime import date

import pytest

from src.config import load_config
from src.processors import freshness
from src.processors.freshness import is_active_story, is_fresh

TODAY = date(2026, 11, 30)  # frozen clock
ARTICLE = {"id": 1, "title": "Something happened"}


def fresh(event_date, article=ARTICLE, days=4):
    return is_fresh({"event_date": event_date}, article, freshness_days=days, today=TODAY)


def test_default_is_four_days(monkeypatch):
    monkeypatch.delenv("FRESHNESS_DAYS", raising=False)
    assert load_config().freshness_days == 4


def test_env_overrides_days(monkeypatch):
    monkeypatch.setenv("FRESHNESS_DAYS", "7")
    assert load_config().freshness_days == 7


@pytest.mark.parametrize("event", ["2026-11-30", "2026-11-28", "2026-11-26"])
def test_recent_events_kept(event):
    assert fresh(event)


@pytest.mark.parametrize("event", ["2026-11-25", "2026-08-01"])
def test_old_events_dropped(event):
    assert not fresh(event)


@pytest.mark.parametrize("event", ["2026-12-01", "2027-03-15"])
def test_future_events_kept(event):
    assert fresh(event)


@pytest.mark.parametrize("event", [None, "", "not-a-date"])
def test_missing_or_bad_date_kept(event):
    assert fresh(event)


def test_window_follows_setting():
    assert not fresh("2026-11-25", days=4)
    assert fresh("2026-11-25", days=5)


def test_hook_returns_false_for_now():
    assert is_active_story(ARTICLE) is False


def test_active_story_keeps_old_fact(monkeypatch):
    seen = []

    def hook(article):
        seen.append(article)
        return True

    monkeypatch.setattr(freshness, "is_active_story", hook)
    assert fresh("2026-01-01")
    assert seen == [ARTICLE]


def test_hook_not_consulted_for_fresh_fact(monkeypatch):
    monkeypatch.setattr(freshness, "is_active_story", lambda a: pytest.fail("consulted"))
    assert fresh("2026-11-29")
