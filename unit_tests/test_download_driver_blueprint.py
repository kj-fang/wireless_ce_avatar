import os
import threading
import time
import zipfile
from pathlib import Path
from unittest import mock

from dd_helpers import DDTestCase, dddplayer_bytes
from flask import Flask

from blueprints.download_driver import download_driver_bp
from blueprints.download_driver import download_driver_routes as routes
from services import download_driver as core
from services.download_driver.job_manager import JobManager

BASE = "/download_driver"
ROOT = Path(__file__).resolve().parent.parent


class BlueprintTestCase(DDTestCase):
    def setUp(self):
        super().setUp()
        self.patch(routes, "manager", JobManager())
        state = routes.WebState()
        state.output_dir = str(self.tmp_path / "out")
        self.patch(routes, "state", state)
        app = Flask(__name__, template_folder=str(ROOT / "templates"), static_folder=str(ROOT / "static"))
        app.register_blueprint(download_driver_bp)
        app.testing = True
        self.client = app.test_client()
        self.auth = {"X-DD-Token": routes.security.token}

    def pick(self, path):
        self.patch(routes.dialogs, "pick_folder", lambda: path)
        return self.client.post(f"{BASE}/api/browse", headers=self.auth, json={})

    def start(self, base_path="", **overrides):
        body = {"base_path": base_path, "driver_type": "Free", "win_type": "WinA", "archive": False,
                "customer": "Dell", "ticket": "", "note": ""}
        body.update(overrides)
        return self.client.post(f"{BASE}/api/start", headers=self.auth, json=body)

    def status(self):
        return self.client.get(f"{BASE}/api/status", headers=self.auth).get_json()

    def wait_done(self, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            snap = self.status()
            if snap["status"] != "running":
                return snap
            time.sleep(0.02)
        raise AssertionError("job did not finish in time")


class PageTests(BlueprintTestCase):
    def test_index_embeds_token_and_config_but_not_the_inbox_path(self):
        inbox = self.make_inbox()
        html = self.client.get(f"{BASE}/").get_data(as_text=True)
        assert routes.security.token in html
        assert '"Dell"' in html and '"archive_types"' in html
        assert str(inbox) not in html

    def test_static_script_is_public(self):
        response = self.client.get("/static/js/download_driver.js")
        self.addCleanup(response.close)
        assert response.status_code == 200 and b"X-DD-Token" in response.data

    def test_status_is_idle_before_any_job(self):
        assert self.status() == {"status": "idle"}


class SecurityTests(BlueprintTestCase):
    def test_api_requires_the_token(self):
        client = self.client
        assert client.get(f"{BASE}/api/status").status_code == 403
        assert client.get(f"{BASE}/api/status", headers={"X-DD-Token": "wrong"}).status_code == 403
        assert client.post(f"{BASE}/api/start", json={}).status_code == 403
        assert client.get(f"{BASE}/api/status", headers=self.auth).status_code == 200

    def test_foreign_host_is_refused_even_for_the_page(self):
        assert self.client.get(f"{BASE}/", base_url="http://evil.example").status_code == 403
        response = self.client.get(f"{BASE}/api/status", headers=self.auth, base_url="http://evil.example")
        assert response.status_code == 403

    def test_non_local_address_is_refused(self):
        response = self.client.get(
            f"{BASE}/api/status", headers=self.auth, environ_overrides={"REMOTE_ADDR": "10.1.2.3"})
        assert response.status_code == 403

    def test_cross_origin_post_is_refused_but_same_origin_is_fine(self):
        post = self.client.post
        auth = self.auth
        assert post(f"{BASE}/api/start", headers={**auth, "Origin": "http://evil.example"}, json={}).status_code == 403
        assert post(f"{BASE}/api/start", headers={**auth, "Origin": "null"}, json={}).status_code == 403
        assert post(f"{BASE}/api/start", headers={**auth, "Sec-Fetch-Site": "cross-site"}, json={}).status_code == 403
        same = post(f"{BASE}/api/start", headers={**auth, "Origin": "http://localhost"}, json={})
        assert same.status_code == 400  # past the guard, rejected only for the empty request

    def test_the_token_is_not_accepted_in_the_query(self):
        token = routes.security.token
        assert self.client.get(f"{BASE}/api/status?token={token}").status_code == 403


class BrowseTests(BlueprintTestCase):
    def test_browse_returns_the_picked_path(self):
        assert self.pick("C:/some/build").get_json() == {"path": os.path.normpath("C:/some/build")}

    def test_cancelled_browse_is_reported(self):
        assert self.pick("").get_json() == {"cancelled": True}

    def test_silent_mode_refuses_without_opening_the_picker(self):
        self.patch(routes.app_config, "silent_mode", True)
        response = self.pick("C:/some/build")
        assert response.status_code == 400 and response.get_json()["title"] == "Silent Mode"

    def test_second_browse_while_picker_is_open_is_busy(self):
        self.patch(routes.dialogs, "pick_folder", lambda: "C:/x")
        assert routes.state.browse_lock.acquire(blocking=False)
        try:
            assert self.client.post(f"{BASE}/api/browse", headers=self.auth, json={}).status_code == 409
        finally:
            routes.state.browse_lock.release()


class StartValidationTests(BlueprintTestCase):
    def test_start_without_a_path_is_an_input_error(self):
        response = self.start()
        assert response.status_code == 400
        assert response.get_json()["title"] == "Input Error" and response.get_json()["severity"] == "warning"

    def test_a_pasted_path_is_accepted_with_quotes_and_spaces(self):
        base, _ = self.build_layout("Free", "WinA", {"a.txt": b"1"})
        assert self.start(f'  "{base}"  ').status_code == 200
        self.wait_done()

    def test_a_relative_path_is_refused(self):
        response = self.start("builds\\98011")
        assert response.status_code == 400 and response.get_json()["title"] == "Invalid Selection"

    def test_a_folder_without_the_expected_layout_is_missing(self):
        response = self.start(str(self.tmp_path))
        assert response.status_code == 400 and response.get_json()["title"] == "Missing Folder"

    def test_an_absurdly_long_path_is_refused(self):
        assert self.start("C:\\" + "a" * 2000).status_code == 400

    def test_malformed_requests_are_rejected(self):
        post = self.client.post
        assert post(f"{BASE}/api/start", headers=self.auth, data="not json", content_type="text/plain").status_code == 400
        assert self.start(customer=5).status_code == 400
        assert self.start(5).status_code == 400
        assert post(f"{BASE}/api/start", headers=self.auth, json=[1, 2]).status_code == 400

    def test_archive_field_errors_use_the_archive_title(self):
        self.make_inbox()
        base, _ = self.build_layout("Free", "WinA", {"a.txt": b"1"})
        response = self.start(base, archive=True, customer="")
        assert response.status_code == 400 and response.get_json()["title"] == "PDB Archive"

    def test_ddd_winp_is_unsupported(self):
        base, _ = self.build_layout("Free", "WinA", {"a.txt": b"1"})
        response = self.start(base, driver_type="DDD", win_type="WinP")
        assert response.get_json()["title"] == "Unsupported Option"


class JobTests(BlueprintTestCase):
    def test_free_flow_zips_and_archives(self):
        inbox = self.make_inbox()
        base, _ = self.build_layout("Free", "WinA", {"a.txt": b"1", "b.pdb": b"2"}, name="78815")

        response = self.start(base, archive=True)
        assert response.status_code == 200
        snap = self.wait_done()

        assert snap["status"] == "done" and snap["severity"] == "info" and snap["message"] == "Completed"
        assert os.path.basename(snap["zip_path"]) == "78815_ENG_Free_WinA.zip"
        assert os.path.dirname(snap["zip_path"]) == routes.state.output_dir
        assert set(zipfile.ZipFile(snap["zip_path"]).namelist()) == {"a.txt"}
        assert len(os.listdir(inbox)) == 1
        assert "queued" in snap["report"]
        assert snap["has_zip"] is True

    def test_ddd_flow_queues_the_dddplayer(self):
        inbox = self.make_inbox()
        base, _ = self.build_layout("DDD", "WinA", {"a64/DDDPlayer.exe": dddplayer_bytes(111), "a64/x.dll": b"1"})

        assert self.start(base, driver_type="DDD", archive=True).status_code == 200
        snap = self.wait_done()

        assert snap["severity"] == "info"
        queued = os.listdir(inbox)
        assert set(zipfile.ZipFile(inbox / queued[0]).namelist()) == {"ticket.json", "DDDPlayer.exe"}

    def test_no_eligible_files_is_an_error_with_no_zip(self):
        inbox = self.make_inbox()
        base, _ = self.build_layout("Free", "WinA", {"only.exe": b"1"})

        self.start(base, archive=True)
        snap = self.wait_done()

        assert snap["severity"] == "error" and snap["title"] == "No Files"
        assert "has_zip" not in snap and os.listdir(inbox) == []

    def test_an_existing_zip_is_never_overwritten(self):
        base, _ = self.build_layout("Free", "WinA", {"a.txt": b"1"}, name="78815")

        self.start(base)
        first = self.wait_done()
        self.start(base)
        second = self.wait_done()

        assert first["zip_path"] != second["zip_path"]
        assert second["zip_path"].endswith("78815_ENG_Free_WinA (1).zip")
        assert os.path.exists(first["zip_path"]) and os.path.exists(second["zip_path"])

    def test_failed_job_reports_the_error(self):
        base, _ = self.build_layout("Free", "WinA", {"a.txt": b"1"})

        def boom(job, zip_path, on_progress):
            raise OSError("disk full")

        self.patch(routes, "manager", JobManager(runner=boom))
        self.start(base)
        snap = self.wait_done()

        assert snap["status"] == "failed" and snap["title"] == "Error" and "disk full" in snap["report"]
        assert snap["message"].startswith("Failed")
        assert "has_zip" not in snap

    def test_only_one_job_runs_at_a_time_and_progress_is_visible(self):
        base, _ = self.build_layout("Free", "WinA", {"a.txt": b"1"})
        gate = threading.Event()

        def slow(job, zip_path, on_progress):
            on_progress(core.Progress("zip", 3, 10, "some\\file.txt"))
            gate.wait(5)
            return core.run(job, zip_path, on_progress)

        self.patch(routes, "manager", JobManager(runner=slow))
        try:
            assert self.start(base).status_code == 200
            busy = self.start(base)
            assert busy.status_code == 409 and busy.get_json()["title"] == "Busy"

            deadline = time.time() + 5
            snap = self.status()
            while snap["message"] == "Starting..." and time.time() < deadline:
                time.sleep(0.02)
                snap = self.status()
            assert snap["status"] == "running"
            assert snap["message"] == "3/10 | some\\file.txt"
            assert snap["progress"] == {"stage": "zip", "current": 3, "total": 10}
        finally:
            gate.set()
        assert self.wait_done()["status"] == "done"


class OpenFolderTests(BlueprintTestCase):
    def setUp(self):
        super().setUp()
        self.opened = []
        self.patch(routes.dialogs, "open_in_explorer",
                   lambda path, select=False: self.opened.append((path, select)))

    def open_folder(self, headers=None):
        return self.client.post(f"{BASE}/api/open-folder", headers=headers or self.auth, json={})

    def test_opens_the_output_folder_when_there_is_no_finished_zip(self):
        assert self.open_folder().get_json() == {"ok": True}
        assert self.opened == [(routes.state.output_dir, False)]
        assert os.path.isdir(routes.state.output_dir)

    def test_selects_the_finished_zip(self):
        base, _ = self.build_layout("Free", "WinA", {"a.txt": b"1"})
        self.start(base)
        snap = self.wait_done()

        assert self.open_folder().status_code == 200
        assert self.opened == [(snap["zip_path"], True)]

    def test_the_path_is_never_taken_from_the_request(self):
        response = self.client.post(f"{BASE}/api/open-folder", headers=self.auth, json={"path": "C:\\Windows"})
        assert response.status_code == 200
        assert self.opened == [(routes.state.output_dir, False)]

    def test_silent_mode_refuses_without_opening_explorer(self):
        self.patch(routes.app_config, "silent_mode", True)
        response = self.open_folder()
        assert response.status_code == 400 and response.get_json()["title"] == "Silent Mode"
        assert self.opened == []

    def test_requires_the_token_and_a_local_origin(self):
        assert self.client.post(f"{BASE}/api/open-folder", json={}).status_code == 403
        assert self.open_folder(headers={**self.auth, "Origin": "http://evil.example"}).status_code == 403
        assert self.opened == []

    def test_a_failure_is_reported(self):
        def boom(path, select=False):
            raise OSError("no explorer")

        self.patch(routes.dialogs, "open_in_explorer", boom)
        response = self.open_folder()
        assert response.status_code == 500 and response.get_json()["title"] == "Open Folder"


class ArchiveShareTests(BlueprintTestCase):
    def setUp(self):
        super().setUp()
        self.opened = []
        self.patch(routes.dialogs, "open_in_explorer", lambda path, select=False: self.opened.append(path))
        self.patch(routes.config, "ANUBIS_INBOX", None)  # restored on cleanup
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("ANUBIS_INBOX", None)
        self.patch(routes.config, "DOWNLOADDRIVER_CONFIG_DIRS", (r"\\srv\config", r"\\old\config"))

    def post(self, name, headers=None):
        return self.client.post(f"{BASE}/api/archive/{name}", headers=headers or self.auth, json={})

    def test_recheck_picks_up_the_inbox_once_the_share_is_readable(self):
        inbox = self.tmp_path / "inbox"
        inbox.mkdir()
        self.patch(routes.config, "_load_share_config", lambda: {})
        assert self.post("recheck").get_json() == {"inbox_ok": False}
        self.patch(routes.config, "_load_share_config", lambda: {"anubis_inbox": str(inbox)})
        assert self.post("recheck").get_json() == {"inbox_ok": True}

    def test_recheck_does_not_report_a_known_but_unreachable_inbox_as_ok(self):
        missing = self.tmp_path / "gone"
        self.patch(routes.config, "_load_share_config", lambda: {"anubis_inbox": str(missing)})
        assert self.post("recheck").get_json() == {"inbox_ok": False}

    def test_recheck_signs_in_when_the_inbox_refuses(self):
        inbox = self.tmp_path / "late"
        self.patch(routes.config, "_load_share_config", lambda: {"anubis_inbox": str(inbox)})
        self.patch(routes.config.anubis_share, "connect", lambda: inbox.mkdir() or True)
        assert self.post("recheck").get_json() == {"inbox_ok": True}

    def test_start_marks_an_unreachable_or_unknown_inbox_so_the_page_can_offer_connect(self):
        base, _ = self.build_layout("Free", "WinA", {"a.txt": b"1"})
        unknown = self.start(base, archive=True)
        assert unknown.status_code == 400 and unknown.get_json()["code"] == "inbox_unknown"

        self.patch(routes.config, "ANUBIS_INBOX", str(self.tmp_path / "gone"))
        unreachable = self.start(base, archive=True)
        assert unreachable.status_code == 400 and unreachable.get_json()["code"] == "inbox_unreachable"

    def test_connect_opens_the_first_config_folder_while_the_inbox_is_unknown(self):
        assert self.post("connect").get_json() == {"ok": True}
        assert self.opened == [r"\\srv\config"]

    def test_connect_opens_the_inbox_once_it_is_known(self):
        self.patch(routes.config, "ANUBIS_INBOX", r"\\srv\inbox")
        self.post("connect")
        assert self.opened == [r"\\srv\inbox"]

    def test_connect_refuses_in_silent_mode_and_failure_is_reported(self):
        self.patch(routes.app_config, "silent_mode", True)
        assert self.post("connect").status_code == 400 and self.opened == []
        self.patch(routes.app_config, "silent_mode", False)

        def boom(path, select=False):
            raise OSError("no explorer")

        self.patch(routes.dialogs, "open_in_explorer", boom)
        response = self.post("connect")
        assert response.status_code == 500 and response.get_json()["title"] == "Archive Share"

    def test_both_need_the_token(self):
        for name in ("recheck", "connect"):
            assert self.client.post(f"{BASE}/api/archive/{name}", json={}).status_code == 403
        assert self.opened == []


class OutputDirTests(DDTestCase):
    def test_the_host_app_can_choose_the_folder(self):
        self.patch(routes, "_output_dir_provider", lambda: str(self.tmp_path / "driver_builds"))
        self.patch(os, "environ", {})
        assert routes.WebState().output_dir == str(self.tmp_path / "driver_builds")

    def test_env_override_beats_the_host_app(self):
        self.patch(routes, "_output_dir_provider", lambda: "from-host")
        self.patch(os, "environ", {"DOWNLOADDRIVER_OUTPUT_DIR": "from-env"})
        assert routes.WebState().output_dir == "from-env"

    def test_an_explicit_folder_wins(self):
        state = routes.WebState()
        state.output_dir = "explicit"
        assert state.output_dir == "explicit"

    def test_set_output_dir_provider_is_exported(self):
        self.patch(routes, "_output_dir_provider", routes.default_output_dir)
        from blueprints.download_driver import set_output_dir_provider
        set_output_dir_provider(lambda: "x")
        assert routes._output_dir_provider() == "x"
