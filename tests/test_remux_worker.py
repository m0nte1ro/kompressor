from threading import Event
from unittest.mock import Mock

from app.config import Settings
from app.workers.lane_lock import acquire_lane, lane_is_owned
from app.workers import remux


def test_lane_lock_is_independent_and_stale_file_not_running(tmp_path):
    database = tmp_path / "kompressor.sqlite3"
    assert not lane_is_owned(database, "remux")
    with acquire_lane(database, "cpu"):
        with acquire_lane(database, "remux"):
            assert lane_is_owned(database, "cpu")
            assert lane_is_owned(database, "remux")
            assert not lane_is_owned(database, "gpu")
            assert acquire_lane(database, "remux") is None
        assert not lane_is_owned(database, "remux")
        assert lane_is_owned(database, "cpu")
    assert not lane_is_owned(database, "cpu")


def test_remux_worker_does_not_require_gpu_or_encoder(tmp_path, monkeypatch):
    config = Settings(media_backend="filesystem", database_path=tmp_path / "db.sqlite3",
                      workspace_root=tmp_path / "workspace", mkvmerge_binary="mkvmerge")
    (config.workspace_root / "jobs").mkdir(parents=True)
    monkeypatch.setattr(remux.shutil, "which", lambda binary: binary)
    run = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(remux.subprocess, "run", run)
    assert remux.remux_preflight(config) is None
    run.assert_called_once()
    assert run.call_args.args[0] == ["mkvmerge", "--version"]
    stop = Event()
    stop.set()
    with acquire_lane(config.database_path, "gpu"):
        assert remux.run_remux_worker(config, stop) == 0
        assert lane_is_owned(config.database_path, "gpu")
    assert not lane_is_owned(config.database_path, "remux")


def test_remux_missing_tools_and_seed_refuse_without_lock(tmp_path, monkeypatch):
    config = Settings(media_backend="filesystem", database_path=tmp_path / "db.sqlite3")
    monkeypatch.setattr(remux.shutil, "which", lambda binary: None)
    assert remux.run_remux_worker(config, Event()) == 3
    assert not lane_is_owned(config.database_path, "remux")
    config.media_backend = "seed"
    assert remux.run_remux_worker(config, Event()) == 2


def test_runtime_status_is_liveness_not_job_availability(tmp_path, monkeypatch):
    database = tmp_path / "db.sqlite3"
    monkeypatch.setattr(remux.shutil, "which", lambda binary: binary)
    assert remux.remux_status(database, "mkvmerge", filesystem=True)["state"] == "stopped"
    with acquire_lane(database, "remux"):
        status = remux.remux_status(database, "mkvmerge", filesystem=True)
        assert status["state"] == "idle"
        assert status["running"] is True
        assert status["accepting_jobs"] is False
        assert status["mkvmerge_available"] is True
        assert remux.remux_status(database, "mkvmerge", filesystem=False)["state"] == "disabled"
