"""#223: while slskd is down, don't search, don't flood the log, and don't count albums or users as failed."""
import json
from unittest import mock

import pytest
import requests
import slskd_api

import soularr

UP = {"isLoggedIn": True}
LOGGED_OUT = {"isLoggedIn": False}
DOWN = requests.exceptions.ConnectionError("refused")


class FakeClock:
    def __init__(self):
        self.now = 1_000_000.0
        self.sleeps = 0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        if self.sleeps > 5_000:
            raise AssertionError("loop did not terminate")
        self.now += seconds


@pytest.fixture
def env(tmp_path, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(soularr.time, "time", clock.time)
    monkeypatch.setattr(soularr.time, "sleep", clock.sleep)
    monkeypatch.setattr(soularr, "slskd", mock.MagicMock())
    monkeypatch.setattr(soularr, "lidarr", mock.MagicMock())
    monkeypatch.setattr(soularr, "logger", mock.MagicMock())
    monkeypatch.setattr(soularr, "minimum_search_interval", 5)
    monkeypatch.setattr(soularr, "stalled_timeout", 3600)
    monkeypatch.setattr(soularr, "remote_queue_timeout", 300)
    monkeypatch.setattr(soularr, "slskd_host_url", "http://slskd:5030")
    monkeypatch.setattr(soularr, "slskd_url_base", "/")
    monkeypatch.setattr(soularr, "slskd_download_dir", str(tmp_path))
    monkeypatch.setattr(soularr, "ignore_failed_users", True)
    monkeypatch.setattr(soularr, "failed_user_ignore_hours", 168)
    monkeypatch.setattr(soularr, "failed_users", {})
    monkeypatch.setattr(soularr, "failed_users_file_path", str(tmp_path / "failed_users.json"))
    monkeypatch.setattr(soularr, "search_retry_wait_hours", 24)
    monkeypatch.setattr(soularr, "search_attempts_file_path", str(tmp_path / "search_attempts.json"))
    soularr.slskd.server.state.return_value = UP
    env = mock.Mock(clock=clock, path=tmp_path)
    return env


def wanted(*ids):
    return [{"id": i, "title": f"Album {i}", "artist": {"artistName": "Artist"}} for i in ids]


def grabbed(album_id=1):
    file = {"filename": "Music\\Album 1\\01.flac", "file_dir": "Music\\Album 1", "id": "a", "username": "peer", "size": 1}
    return {album_id: {"files": [file], "filetype": "flac", "title": "Album 1", "artist": "Artist", "year": "2020"}}


def finished(path):
    folder = path / "Album 1"
    folder.mkdir()
    (folder / "01.flac").touch()
    soularr.slskd.transfers.get_download.return_value = {"state": "Completed, Succeeded"}


# --- slskd_outage ---


def test_real_client_against_a_stopped_slskd(env, monkeypatch):
    monkeypatch.setattr(soularr, "slskd", slskd_api.SlskdClient(host="http://127.0.0.1:1", api_key="x", timeout=2))
    assert soularr.slskd_outage() == "slskd is not available (ConnectionError)"


def test_http_error_is_named(env):
    response = requests.Response()
    response.status_code = 503
    soularr.slskd.server.state.side_effect = requests.exceptions.HTTPError(response=response)
    assert soularr.slskd_outage() == "slskd is not available (HTTP 503)"


def test_logged_out_only_matters_for_searches(env):
    soularr.slskd.server.state.return_value = LOGGED_OUT
    assert "not logged in" in soularr.slskd_outage()
    assert soularr.slskd_outage(check_login=False) is None


def test_missing_field_is_not_an_outage(env):
    soularr.slskd.server.state.return_value = {}
    assert soularr.slskd_outage() is None


# --- searching ---


@pytest.mark.parametrize("state", [DOWN, LOGGED_OUT])
def test_no_search_is_sent_during_an_outage(env, monkeypatch, state):
    search = mock.Mock()
    monkeypatch.setattr(soularr, "search_for_album", search)
    soularr.slskd.server.state.side_effect = [state]
    assert soularr.search_and_queue(wanted(1, 2, 3)) == ({}, [], [])
    search.assert_not_called()
    assert soularr.logger.warning.call_count == 1


def test_album_searched_when_slskd_goes_down_is_not_a_failure(env, monkeypatch):
    search = mock.Mock(return_value=False)
    monkeypatch.setattr(soularr, "search_for_album", search)
    # Album 1 fails normally with slskd up; slskd drops while album 2 is searched
    soularr.slskd.server.state.side_effect = [UP, UP, UP, DOWN]
    _, failed_search, failed_grab = soularr.search_and_queue(wanted(1, 2, 3))
    assert [a["id"] for a in failed_search] == [1]
    assert failed_grab == []
    assert search.call_count == 2


def test_connection_lost_mid_search_keeps_earlier_grabs(env, monkeypatch):
    def find(album, grab_list):
        grab_list.update(grabbed(album["id"]))
        return True

    monkeypatch.setattr(soularr, "search_for_album", mock.Mock(side_effect=[True, DOWN]))
    monkeypatch.setattr(soularr, "find_download", find)
    soularr.slskd.server.state.side_effect = [UP, UP, DOWN, DOWN]
    grab_list, failed_search, failed_grab = soularr.search_and_queue(wanted(1, 2))
    assert list(grab_list) == [1]
    assert failed_search == failed_grab == []


def test_request_error_with_slskd_up_still_propagates(env, monkeypatch):
    """e.g. Lidarr went away: that isn't an slskd outage, so main() handles it as before."""
    monkeypatch.setattr(soularr, "search_for_album", mock.Mock(side_effect=DOWN))
    with pytest.raises(requests.exceptions.ConnectionError):
        soularr.search_and_queue(wanted(1))


# --- monitoring ---


def test_downtime_does_not_time_out_an_album(env, monkeypatch):
    """Down for 50 minutes after 20 minutes of downloading: over stalled_timeout in total, but not in download time."""
    start = env.clock.now
    monkeypatch.setattr(soularr, "process_completed_album", mock.Mock())
    soularr.slskd.transfers.get_download.return_value = {"state": "InProgress"}

    def state():
        elapsed = env.clock.now - start
        if 1200 <= elapsed < 4200:
            raise DOWN
        if elapsed >= 4500 and not (env.path / "Album 1").exists():
            finished(env.path)
        return UP

    soularr.slskd.server.state.side_effect = state
    grab_list, failed_grab = grabbed(), []
    soularr.monitor_downloads(grab_list, failed_grab)
    soularr.process_completed_album.assert_called_once()
    assert grab_list == {} and failed_grab == []
    assert soularr.failed_users == {}
    assert soularr.logger.warning.call_count == 1  # one line for the whole outage
    soularr.logger.exception.assert_not_called()


def test_long_outage_gives_up_without_blaming_anyone(env):
    soularr.slskd.server.state.side_effect = DOWN
    grab_list, failed_grab = grabbed(), []
    soularr.monitor_downloads(grab_list, failed_grab)
    assert list(grab_list) == [1]
    assert failed_grab == [] and soularr.failed_users == {}
    soularr.slskd.transfers.get_download.assert_not_called()
    assert soularr.logger.warning.call_count == 2


def test_logged_out_slskd_is_still_monitored(env, monkeypatch):
    """Transfers between peers can finish without the Soulseek server."""
    monkeypatch.setattr(soularr, "process_completed_album", mock.Mock())
    soularr.slskd.server.state.return_value = LOGGED_OUT
    finished(env.path)
    soularr.monitor_downloads(grabbed(), [])
    soularr.process_completed_album.assert_called_once()


# --- retry wait ---


def test_only_settled_albums_change_their_retry_entry(env, monkeypatch):
    """1 downloads, 2 fails, 3 is still downloading when we give up, 4 is never searched."""
    before = {str(i): {"attempts": 1, "last_failed": "2026-01-01T00:00:00"} for i in (1, 2, 3, 4)}
    (env.path / "search_attempts.json").write_text(json.dumps(before))
    albums = wanted(1, 2, 3, 4)
    monkeypatch.setattr(soularr, "search_and_queue", lambda _: ({**grabbed(1), **grabbed(3)}, [albums[1]], []))
    monkeypatch.setattr(soularr, "monitor_downloads", lambda grab_list, failed: grab_list.pop(1))
    assert soularr.grab_most_wanted(albums) == 1
    after = json.loads((env.path / "search_attempts.json").read_text())
    assert "1" not in after
    assert after["2"]["attempts"] == 2
    assert after["3"] == before["3"] and after["4"] == before["4"]


# --- whole run ---


def test_run_is_skipped_before_the_page_advances(env, tmp_path, monkeypatch):
    (tmp_path / "config.ini").write_text(
        "[Lidarr]\napi_key=x\nhost_url=http://lidarr\ndownload_dir=/d\n"
        "[Slskd]\napi_key=x\nhost_url=http://127.0.0.1:1\ndownload_dir=/d\n"
        "[Search Settings]\nsearch_type=incrementing_page\n"
    )
    (tmp_path / ".current_page.txt").write_text("3")
    monkeypatch.setattr("sys.argv", ["soularr.py", "-c", str(tmp_path), "-v", str(tmp_path)])
    monkeypatch.setattr(soularr, "setup_logging", mock.Mock())
    get_records = mock.Mock()
    monkeypatch.setattr(soularr, "get_records", get_records)
    # main() rebinds these module globals; let monkeypatch restore them
    for name in ("config", "lidarr", "slskd", "lock_file_path", "current_page_file_path"):
        monkeypatch.setattr(soularr, name, getattr(soularr, name))
    soularr.main()
    get_records.assert_not_called()
    assert (tmp_path / ".current_page.txt").read_text() == "3"
    assert not (tmp_path / ".soularr.lock").exists()
    soularr.logger.warning.assert_called_once_with("slskd is not available (ConnectionError). Skipping this run.")
