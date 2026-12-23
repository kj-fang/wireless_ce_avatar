import sys
import types
import unittest
from types import SimpleNamespace
from unittest import mock

from services.download_driver import anubis_share


class FakeWinError(Exception):
    def __init__(self, winerror):
        super().__init__(winerror)
        self.winerror = winerror


class AnubisShareTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.error = None

        def add_connection(resource, password, user, flags):
            self.calls.append((resource.lpRemoteName, password, user, flags))
            if self.error is not None:
                raise FakeWinError(self.error)

        fake = {
            "pywintypes": types.SimpleNamespace(error=FakeWinError),
            "win32netcon": types.SimpleNamespace(RESOURCETYPE_DISK=1),
            "win32wnet": types.SimpleNamespace(
                NETRESOURCE=lambda: types.SimpleNamespace(), WNetAddConnection2=add_connection),
        }
        modules = mock.patch.dict(sys.modules, fake)
        modules.start()
        self.addCleanup(modules.stop)
        for name, value in (("_connected", False), ("_refused", False)):
            patcher = mock.patch.object(anubis_share, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.set_key(SimpleNamespace(anubis_share_user="svc", anubis_share_passwd="pw"))

    def set_key(self, key):
        patcher = mock.patch.object(anubis_share.app_config, "key", key, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_without_an_account_nothing_is_attempted(self):
        self.set_key(SimpleNamespace())
        assert anubis_share.connect() is False and self.calls == []

    def test_a_non_string_account_is_ignored(self):
        self.set_key(mock.MagicMock())
        assert anubis_share.connect() is False and self.calls == []

    def test_a_missing_password_is_ignored_but_an_empty_one_is_used(self):
        self.set_key(SimpleNamespace(anubis_share_user="svc"))
        assert anubis_share.connect() is False and self.calls == []
        self.set_key(SimpleNamespace(anubis_share_user="svc", anubis_share_passwd=""))
        assert anubis_share.connect() is True
        assert self.calls == [(anubis_share.ANUBIS_SHARE, "", "svc", 0)]

    def test_signs_in_for_this_session_only_and_remembers_it(self):
        assert anubis_share.connect() is True
        assert anubis_share.connect() is True
        assert self.calls == [(anubis_share.ANUBIS_SHARE, "pw", "svc", 0)]

    def test_an_existing_session_as_someone_else_is_kept(self):
        self.error = 1219
        assert anubis_share.connect() is True

    def test_a_refused_password_is_not_retried(self):
        self.error = 1326
        assert anubis_share.connect() is False
        assert anubis_share.connect() is False
        assert len(self.calls) == 1

    def test_a_network_failure_may_be_retried(self):
        self.error = 53
        assert anubis_share.connect() is False
        self.error = None
        assert anubis_share.connect() is True
        assert len(self.calls) == 2
