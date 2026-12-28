import json
import os
import time
import zipfile
from unittest import mock

from dd_helpers import DDTestCase, dddplayer_bytes, free_ticket

from services import download_driver as core
from services.download_driver import ArchiveFields, JobRequest, PreparedJob, ValidationError, config
from services.download_driver.archive import find_dddplayer_build_id, validate_archive_fields


def job_zip_names(inbox):
    jobs = sorted(os.listdir(inbox))
    return jobs, [set(zipfile.ZipFile(inbox / j).namelist()) for j in jobs]


def request(base, driver="Free", win="WinA", archive=None):
    return JobRequest(base, driver, win, archive)


class CoreTestCase(DDTestCase):
    def fake_walk_with_error(self):
        real_walk = os.walk

        def fake_walk(top, onerror=None, **kw):
            yield from real_walk(top, **kw)
            if onerror:
                onerror(PermissionError(13, "denied", r"C:\locked"))

        self.patch(os, "walk", fake_walk)


class RunTests(CoreTestCase):
    def test_free_archive_success(self):
        inbox = self.make_inbox()
        target = self.make_tree("t", {"a.txt": b"1", "d.dll": b"2", "b.pdb": b"3", "c.exe": b"4"})
        zip_path = str(self.tmp_path / "out.zip")
        job = PreparedJob(target, "x.zip", archive_kind="PDB", archive_ticket=free_ticket())

        result = core.run(job, zip_path)

        assert set(zipfile.ZipFile(zip_path).namelist()) == {"a.txt", "d.dll"}
        assert not os.path.exists(zip_path + ".tmp")
        jobs, names = job_zip_names(inbox)
        assert len(jobs) == 1 and jobs[0].endswith(".zip")
        assert names[0] == {"ticket.json", "b.pdb"}
        assert not result.needs_attention and not result.no_files
        assert result.zipped_count == 2 and result.zip_path == zip_path
        assert "queued" in result.archive_summary

    def test_extensions_are_matched_without_regard_to_case(self):
        inbox = self.make_inbox()
        target = self.make_tree("t", {"a.txt": b"1", "B.PDB": b"2", "C.EXE": b"3", "d.Pdb": b"4"})
        zip_path = str(self.tmp_path / "out.zip")
        job = PreparedJob(target, "x.zip", archive_kind="PDB", archive_ticket=free_ticket())

        core.run(job, zip_path)

        assert set(zipfile.ZipFile(zip_path).namelist()) == {"a.txt"}
        assert job_zip_names(inbox)[1][0] == {"ticket.json", "B.PDB", "d.Pdb"}

    def test_a_zip_that_appears_during_compression_is_not_overwritten(self):
        target = self.make_tree("t", {"a.txt": b"1"})
        zip_path = self.tmp_path / "out.zip"

        def other_download_creates_it(progress):
            if progress.stage == "zip" and progress.current == 0:
                zip_path.write_bytes(b"customer package")

        result = core.run(PreparedJob(target, "x.zip"), str(zip_path), other_download_creates_it)

        assert zip_path.read_bytes() == b"customer package"
        assert result.zip_path == str(self.tmp_path / "out (1).zip")
        assert set(zipfile.ZipFile(result.zip_path).namelist()) == {"a.txt"}
        assert not os.path.exists(str(zip_path) + ".tmp")

    def test_archive_not_requested(self):
        inbox = self.make_inbox()
        target = self.make_tree("t", {"a.txt": b"1", "b.pdb": b"3"})
        result = core.run(PreparedJob(target, "x.zip"), str(self.tmp_path / "out.zip"))
        assert result.archive_summary == "Archive: not requested"
        assert os.listdir(inbox) == []

    def test_ticket_json_content(self):
        inbox = self.make_inbox()
        target = self.make_tree("t", {"a.txt": b"1", "b.pdb": b"3"})
        core.run(PreparedJob(target, "x.zip", "PDB", free_ticket(note="hi")), str(self.tmp_path / "out.zip"))
        job = os.listdir(inbox)[0]
        ticket = json.loads(zipfile.ZipFile(inbox / job).read("ticket.json"))
        assert ticket["build_version"] == "bv" and ticket["note"] == "hi"
        assert ticket["requested_by"] and ticket["requested_at"]

    def test_no_eligible_files_creates_nothing(self):
        inbox = self.make_inbox()
        target = self.make_tree("t", {"only.exe": b"1", "x.pdb": b"2"})
        zip_path = str(self.tmp_path / "out.zip")
        result = core.run(PreparedJob(target, "x.zip", "PDB", free_ticket()), zip_path)
        assert result.no_files
        assert not os.path.exists(zip_path) and not os.path.exists(zip_path + ".tmp")
        assert os.listdir(inbox) == []
        assert "nothing was archived" in result.report()

    def test_zip_failure_leaves_no_partial_file(self):
        inbox = self.make_inbox()
        target = self.make_tree("t", {"a.txt": b"1", "b.txt": b"2", "c.txt": b"3"})
        zip_path = str(self.tmp_path / "out.zip")
        real_write = zipfile.ZipFile.write
        calls = {"n": 0}

        def bad_write(zf, *a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk full")
            return real_write(zf, *a, **kw)

        self.patch(zipfile.ZipFile, "write", bad_write)
        with self.assertRaises(OSError):
            core.run(PreparedJob(target, "x.zip", "PDB", free_ticket()), zip_path)
        assert not os.path.exists(zip_path) and not os.path.exists(zip_path + ".tmp")
        assert os.listdir(inbox) == []

    def test_scan_error_zips_but_does_not_queue_free_archive(self):
        inbox = self.make_inbox()
        target = self.make_tree("t", {"a.txt": b"1", "b.pdb": b"3"})
        self.fake_walk_with_error()
        zip_path = str(self.tmp_path / "out.zip")

        result = core.run(PreparedJob(target, "x.zip", "PDB", free_ticket()), zip_path)

        assert os.path.exists(zip_path)
        assert os.listdir(inbox) == []
        assert result.archive_failed and result.needs_attention
        assert result.scan_errors == [r"C:\locked"]
        assert r"C:\locked" in result.report()

    def test_archive_failure_is_reported_not_raised(self):
        target = self.make_tree("t", {"a.txt": b"1", "b.pdb": b"3"})
        self.patch(config, "ANUBIS_INBOX", str(self.tmp_path / "missing_inbox"))
        zip_path = str(self.tmp_path / "out.zip")

        result = core.run(PreparedJob(target, "x.zip", "PDB", free_ticket()), zip_path)

        assert os.path.exists(zip_path)
        assert result.archive_failed and result.needs_attention
        assert "FAILED to queue" in result.archive_summary

    def test_no_pdb_files_is_an_archive_failure(self):
        self.make_inbox()
        target = self.make_tree("t", {"a.txt": b"1"})
        result = core.run(PreparedJob(target, "x.zip", "PDB", free_ticket()), str(self.tmp_path / "out.zip"))
        assert result.archive_failed
        assert "no .pdb files found" in result.archive_summary

    def test_explicit_files_still_queue_after_scan_error(self):
        inbox = self.make_inbox()
        target = self.make_tree("t", {"a.txt": b"1"})
        exe = self.tmp_path / "DDDPlayer.exe"
        exe.write_bytes(dddplayer_bytes(333))
        self.fake_walk_with_error()
        ticket = free_ticket(artifact_type="exe", product="DDDPlayer")
        job = PreparedJob(target, "x.zip", "DDDPlayer", ticket, staged_files=[(str(exe), "DDDPlayer.exe")])

        result = core.run(job, str(self.tmp_path / "out.zip"))

        jobs, names = job_zip_names(inbox)
        assert len(jobs) == 1 and names[0] == {"ticket.json", "DDDPlayer.exe"}
        assert result.needs_attention and not result.archive_failed
        ticket_json = json.loads(zipfile.ZipFile(inbox / jobs[0]).read("ticket.json"))
        assert "_staged_files" not in ticket_json

    def test_progress_events(self):
        self.make_inbox()
        target = self.make_tree("t", {"a.txt": b"1", "b.txt": b"2", "p.pdb": b"3"})
        events = []

        core.run(PreparedJob(target, "x.zip", "PDB", free_ticket()), str(self.tmp_path / "out.zip"), events.append)

        stages = [e.stage for e in events]
        assert stages[0] == "scan" and events[0].current == 0
        assert stages.count("scan") == 1 + 3  # start + one per scanned file (pdb included)
        zip_events = [e for e in events if e.stage == "zip"]
        assert [e.current for e in zip_events] == [0, 1, 2] and all(e.total == 2 for e in zip_events)
        assert stages[-1] == "archive" and events[-1].archive_kind == "PDB"

    def test_failing_progress_callback_does_not_fail_the_job(self):
        inbox = self.make_inbox()
        target = self.make_tree("t", {"a.txt": b"1", "b.pdb": b"3"})
        zip_path = str(self.tmp_path / "out.zip")

        def boom(_event):
            raise RuntimeError("display broke")

        result = core.run(PreparedJob(target, "x.zip", "PDB", free_ticket()), zip_path, boom)

        assert os.path.exists(zip_path) and not result.needs_attention
        assert len(os.listdir(inbox)) == 1


class ValidateTests(CoreTestCase):
    def test_missing_fields_is_a_warning(self):
        with self.assertRaises(ValidationError) as ctx:
            core.validate(request("", "Free", "WinA"))
        assert ctx.exception.title == "Input Error" and ctx.exception.severity == "warning"

    def test_ddd_winp_is_unsupported(self):
        with self.assertRaises(ValidationError) as ctx:
            core.validate(request("C:\\x", "DDD", "WinP"))
        assert ctx.exception.title == "Unsupported Option" and ctx.exception.severity == "warning"

    def test_unknown_driver_type_is_invalid_selection(self):
        with self.assertRaises(ValidationError) as ctx:
            core.validate(request("C:\\x", "Nope", "WinA"))
        assert ctx.exception.title == "Invalid Selection" and ctx.exception.severity == "error"

    def test_missing_target_folder(self):
        with self.assertRaises(ValidationError) as ctx:
            core.validate(request(str(self.tmp_path / "nothing")))
        assert ctx.exception.title == "Missing Folder"

    def test_rlg_never_archives_even_if_requested(self):
        self.make_inbox()
        base, target = self.build_layout("RLG", "WinA", {"a.txt": b"1"})
        job = core.validate(request(base, "RLG", archive=ArchiveFields("Dell")))
        assert job.archive_kind is None and job.archive_ticket is None
        assert job.target_path == target

    def test_trailing_slashes_do_not_empty_the_zip_name(self):
        from services.download_driver.job import default_zip_name
        for path in ("C:/builds/78815/", "C:\\builds\\78815\\", "C:\\builds\\78815", r"\\srv\share\78815\\"):
            assert default_zip_name(path, "Free", "WinA") == "78815_ENG_Free_WinA.zip", path

    def test_free_build_version_comes_from_default_zip_name_not_save_name(self):
        inbox = self.make_inbox()
        base, _ = self.build_layout("Free", "WinA", {"a.txt": b"1", "b.pdb": b"2"}, name="78815")
        job = core.validate(request(base, archive=ArchiveFields("Dell", " IPS-1 ", " note ")))
        assert job.default_zip_name == "78815_ENG_Free_WinA.zip"
        assert job.archive_ticket["build_version"] == "78815_ENG_Free_WinA"
        assert job.archive_ticket["ticket"] == "IPS-1" and job.archive_ticket["note"] == "note"

        core.run(job, str(self.tmp_path / "renamed_by_user.zip"))

        queued = os.listdir(inbox)[0]
        ticket = json.loads(zipfile.ZipFile(inbox / queued).read("ticket.json"))
        assert ticket["build_version"] == "78815_ENG_Free_WinA"

    def test_bad_archive_fields_are_warnings(self):
        self.make_inbox()
        base, _ = self.build_layout("Free", "WinA", {"a.txt": b"1"})
        bad_fields = [
            ArchiveFields(""),
            ArchiveFields("Dell", note="a,b"),
            ArchiveFields("Dell", note='say "hi"'),
            ArchiveFields("Dell", note="caf\u00e9"),
            ArchiveFields("D" * 41),
            ArchiveFields("Dell", ticket="T" * 41),
            ArchiveFields("Dell", note="N" * 81),
        ]
        for fields in bad_fields:
            with self.subTest(fields=fields):
                with self.assertRaises(ValidationError) as ctx:
                    core.validate(request(base, archive=fields))
                assert ctx.exception.title == "PDB Archive" and ctx.exception.severity == "warning"

    def test_unknown_inbox_blocks_archive(self):
        self.patch(config, "ANUBIS_INBOX", None)
        base, _ = self.build_layout("Free", "WinA", {"a.txt": b"1"})
        with self.assertRaises(ValidationError) as ctx:
            core.validate(request(base, archive=ArchiveFields("Dell")))
        assert "inbox location is unknown" in ctx.exception.message and ctx.exception.severity == "error"

    def test_unreachable_inbox_blocks_archive(self):
        self.patch(config, "ANUBIS_INBOX", str(self.tmp_path / "gone"))
        base, _ = self.build_layout("Free", "WinA", {"a.txt": b"1"})
        with self.assertRaises(ValidationError) as ctx:
            core.validate(request(base, archive=ArchiveFields("Dell")))
        assert "not reachable" in ctx.exception.message

    def test_no_archive_checks_when_archive_not_requested(self):
        self.patch(config, "ANUBIS_INBOX", None)
        base, _ = self.build_layout("Free", "WinA", {"a.txt": b"1"})
        assert core.validate(request(base)).archive_kind is None


class DddTests(CoreTestCase):
    """The ACL workaround (search the arch subfolder) and the Jenkins build id lookup."""

    def test_ddd_searches_arch_subfolder_and_archives_only_that_path(self):
        self.make_inbox()
        base, target = self.build_layout(
            "DDD", "WinA", {"a64/DDDPlayer.exe": dddplayer_bytes(111), "a64/x.dll": b"1"})
        job = core.validate(request(base, "DDD", archive=ArchiveFields("Dell")))
        arch_dir = os.path.join(target, "a64")
        assert job.archive_kind == "DDDPlayer"
        assert job.archive_ticket["target_path"] == os.path.abspath(arch_dir)
        assert job.archive_ticket["build_version"] == "111_WinA"
        assert job.archive_ticket["artifact_type"] == "exe" and job.archive_ticket["product"] == "DDDPlayer"
        assert job.staged_files == [(os.path.join(arch_dir, "DDDPlayer.exe"), "DDDPlayer.exe")]
        assert job.target_path == target

    def test_ddd_exe_outside_arch_subfolder_is_not_used(self):
        self.make_inbox()
        base, _ = self.build_layout("DDD", "WinA", {"DDDPlayer.exe": dddplayer_bytes(111), "a64/x.dll": b"1"})
        with self.assertRaises(ValidationError) as ctx:
            core.validate(request(base, "DDD", archive=ArchiveFields("Dell")))
        assert ctx.exception.title == "DDDPlayer Archive" and "Could not find" in ctx.exception.message

    def test_ddd_conflicting_build_ids_are_an_error(self):
        self.make_inbox()
        base, _ = self.build_layout("DDD", "WinA", {
            "a64/x/DDDPlayer.exe": dddplayer_bytes(111), "a64/y/DDDPlayer.exe": dddplayer_bytes(222)})
        with self.assertRaises(ValidationError) as ctx:
            core.validate(request(base, "DDD", archive=ArchiveFields("Dell")))
        assert "111" in ctx.exception.message and "222" in ctx.exception.message

    def test_ddd_customer_zip_still_walks_the_whole_winx_folder(self):
        self.make_inbox()
        base, _ = self.build_layout("DDD", "WinA", {
            "a64/DDDPlayer.exe": dddplayer_bytes(111), "a64/x.dll": b"1", "readme.txt": b"2"})
        job = core.validate(request(base, "DDD", archive=ArchiveFields("Dell")))
        zip_path = str(self.tmp_path / "out.zip")

        core.run(job, zip_path)

        assert set(zipfile.ZipFile(zip_path).namelist()) == {"readme.txt", "a64/x.dll"}

    def test_find_dddplayer_same_ids_are_fine_and_none_found(self):
        for sub in ("a", "b"):
            (self.tmp_path / sub).mkdir()
            (self.tmp_path / sub / "DDDPlayer.exe").write_bytes(dddplayer_bytes(333))
        path, build_id = find_dddplayer_build_id(str(self.tmp_path))
        assert build_id == "333" and path.endswith("DDDPlayer.exe")
        empty = self.tmp_path / "empty"
        empty.mkdir()
        assert find_dddplayer_build_id(str(empty)) == (None, None)

    def test_validate_archive_fields_accepts_normal_values(self):
        assert validate_archive_fields({"customer": "Lenovo/LCFC", "ticket": "IPS-123", "note": "ok note"}) is None

    def test_build_id_is_read_from_jenkins_workspace_variants(self):
        self.make_inbox()
        for workspace in ("WIFI_DRV", "WIFI_DRV@2", "WIFI_DRV@13"):
            with self.subTest(workspace=workspace):
                pdb = ("D:\\Jenkins\\workspace\\windows-wifi-driver\\" + workspace +
                       "\\98011\\Source_WINA\\drv\\Shared\\DDD\\Player\\x64\\DDDPlayer.pdb").encode()
                base, _ = self.build_layout(
                    "DDD", "WinA", {"a64/DDDPlayer.exe": b"MZ" + pdb + b"\x00 WIFI_DRV_TO_ICPS_MSG x"})
                job = core.validate(request(base, "DDD", archive=ArchiveFields("Dell")))
                assert job.archive_ticket["build_version"] == "98011_WinA"

    def test_exe_without_readable_build_id_is_reported_as_such(self):
        self.make_inbox()
        base, target = self.build_layout("DDD", "WinA", {"a64/DDDPlayer.exe": b"no jenkins path in here"})
        with self.assertRaises(ValidationError) as ctx:
            core.validate(request(base, "DDD", archive=ArchiveFields("Dell")))
        message = ctx.exception.message
        assert "could not read a Jenkins build ID" in message
        assert os.path.join(target, "a64", "DDDPlayer.exe") in message
        assert "Could not find" not in message


class InboxConfigTests(DDTestCase):
    def write_config(self, name, inbox=None, raw=None):
        folder = self.tmp_path / name
        folder.mkdir()
        text = raw if raw is not None else json.dumps({"anubis_inbox": inbox})
        (folder / config.DOWNLOADDRIVER_CONFIG_FILE_NAME).write_text(text, encoding="utf-8")
        return str(folder)

    def test_first_config_folder_that_answers_wins(self):
        new = self.write_config("new", r"\\server\new")
        old = self.write_config("old", r"\\laptop\old")
        self.patch(config, "DOWNLOADDRIVER_CONFIG_DIRS", (new, old))
        assert config._load_share_config()["anubis_inbox"] == r"\\server\new"

    def test_falls_back_when_the_first_folder_is_missing_or_unreadable(self):
        broken = self.write_config("broken", raw="{not json")
        old = self.write_config("old", r"\\laptop\old")
        missing = str(self.tmp_path / "nowhere")
        self.patch(config, "DOWNLOADDRIVER_CONFIG_DIRS", (missing, broken, old))
        assert config._load_share_config()["anubis_inbox"] == r"\\laptop\old"

    def test_nothing_readable_gives_an_empty_config(self):
        self.patch(config, "DOWNLOADDRIVER_CONFIG_DIRS", (str(self.tmp_path / "a"), str(self.tmp_path / "b")))
        assert config._load_share_config() == {}

    def test_env_replaces_the_folder_list_for_one_machine(self):
        builtin = self.write_config("builtin", r"\\server\builtin")
        local = self.write_config("local", r"\\server\local")
        self.patch(config, "DOWNLOADDRIVER_CONFIG_DIRS", (builtin,))
        with mock.patch.dict(os.environ, {"DOWNLOADDRIVER_CONFIG_DIRS": local}):
            assert config._load_share_config()["anubis_inbox"] == r"\\server\local"

    def test_an_unreachable_folder_cannot_hang_the_read(self):
        def slow(directory):
            time.sleep(1.0)
            return {"anubis_inbox": "late"}
        self.patch(config, "DOWNLOADDRIVER_CONFIG_DIRS", ("slow",))
        with mock.patch.object(config, "_read_config_file", side_effect=slow):
            started = time.monotonic()
            assert config._load_share_config(timeout=0.1) == {}
            assert time.monotonic() - started < 0.8

    def test_signing_in_cannot_push_the_read_past_the_one_deadline(self):
        def slow_sign_in():
            time.sleep(1.0)
            return True
        reads = mock.Mock(return_value={})
        with mock.patch.object(config, "_read_all_dirs", reads), \
                mock.patch.object(config.anubis_share, "connect", slow_sign_in):
            started = time.monotonic()
            assert config._load_share_config(timeout=0.2) == {}
            assert time.monotonic() - started < 0.8
        assert reads.call_count == 1

    def test_a_refused_share_is_read_again_after_signing_in(self):
        reads = mock.Mock(side_effect=[{}, {"anubis_inbox": r"\\server\in"}])
        with mock.patch.object(config, "_read_all_dirs", reads), \
                mock.patch.object(config.anubis_share, "connect", return_value=True) as connect:
            assert config._load_share_config() == {"anubis_inbox": r"\\server\in"}
        connect.assert_called_once_with()

    def test_the_share_is_read_once_when_signing_in_is_not_possible(self):
        reads = mock.Mock(return_value={})
        with mock.patch.object(config, "_read_all_dirs", reads), \
                mock.patch.object(config.anubis_share, "connect", return_value=False):
            assert config._load_share_config() == {}
        assert reads.call_count == 1

    def test_a_failed_lookup_is_asked_again_and_only_a_found_path_is_cached(self):
        self.patch(config, "ANUBIS_INBOX", None)  # restored on cleanup
        del vars(config)["ANUBIS_INBOX"]
        loads = mock.Mock(side_effect=[{}, {"anubis_inbox": r"\\srv\in"}])
        with mock.patch.dict(os.environ), mock.patch.object(config, "_load_share_config", loads):
            os.environ.pop("ANUBIS_INBOX", None)
            assert config.ANUBIS_INBOX is None
            assert config.ANUBIS_INBOX == r"\\srv\in"
            assert config.ANUBIS_INBOX == r"\\srv\in"
        assert loads.call_count == 2

    def test_inbox_comes_from_env_without_touching_the_share(self):
        self.patch(config, "ANUBIS_INBOX", None)  # restored on cleanup
        del vars(config)["ANUBIS_INBOX"]
        with mock.patch.dict(os.environ, {"ANUBIS_INBOX": r"C:\inbox"}), \
                mock.patch.object(config, "_load_share_config", side_effect=AssertionError("share was read")):
            assert config.ANUBIS_INBOX == r"C:\inbox"
