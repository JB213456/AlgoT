import time

from ingestion_runtime import healthcheck


def test_missing_heartbeat_file_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(healthcheck, "HEARTBEAT_PATH", tmp_path / "missing")
    assert healthcheck.main() == 1


def test_unreadable_heartbeat_content_fails(tmp_path, monkeypatch):
    path = tmp_path / "heartbeat"
    path.write_text("not-a-number")
    monkeypatch.setattr(healthcheck, "HEARTBEAT_PATH", path)
    assert healthcheck.main() == 1


def test_stale_heartbeat_fails(tmp_path, monkeypatch):
    path = tmp_path / "heartbeat"
    path.write_text(str(time.time() - 120))
    monkeypatch.setattr(healthcheck, "HEARTBEAT_PATH", path)
    monkeypatch.setattr(healthcheck, "MAX_STALENESS_SECONDS", 60.0)
    assert healthcheck.main() == 1


def test_fresh_heartbeat_succeeds(tmp_path, monkeypatch):
    path = tmp_path / "heartbeat"
    path.write_text(str(time.time()))
    monkeypatch.setattr(healthcheck, "HEARTBEAT_PATH", path)
    monkeypatch.setattr(healthcheck, "MAX_STALENESS_SECONDS", 60.0)
    assert healthcheck.main() == 0


def test_heartbeat_exactly_at_the_staleness_boundary_is_not_stale(tmp_path, monkeypatch):
    path = tmp_path / "heartbeat"
    path.write_text(str(time.time() - 1))
    monkeypatch.setattr(healthcheck, "HEARTBEAT_PATH", path)
    monkeypatch.setattr(healthcheck, "MAX_STALENESS_SECONDS", 60.0)
    assert healthcheck.main() == 0
