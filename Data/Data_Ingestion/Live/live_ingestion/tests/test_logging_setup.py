import logging

from live_ingestion.logging_setup import configure_logging


def test_configure_logging_passes_requested_level_to_basic_config(monkeypatch):
    calls = []
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: calls.append(kwargs))
    configure_logging("DEBUG")
    assert calls[0]["level"] == logging.DEBUG


def test_configure_logging_is_case_insensitive(monkeypatch):
    calls = []
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: calls.append(kwargs))
    configure_logging("warning")
    assert calls[0]["level"] == logging.WARNING


def test_configure_logging_falls_back_to_info_for_unknown_level(monkeypatch):
    calls = []
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: calls.append(kwargs))
    configure_logging("NOT_A_REAL_LEVEL")
    assert calls[0]["level"] == logging.INFO
