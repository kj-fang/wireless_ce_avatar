import os
import tempfile
import unittest
from pathlib import Path

from services.etl_parser.wpp_ddd_parser import _symstore_find


class SymstoreFindTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name)
        (self.store / "000Admin").mkdir()
        self.rows = []

    def register(self, product, version, name, guid):
        txn = f"{len(self.rows) + 1:010d}"
        self.rows.append(f'{txn},add,file,01/01/2026,10:00:00,"{product}","{version}","c"')
        (self.store / "000Admin" / txn).write_text(f'"{name}\\{guid}","C:\\orig\\{name}"\n', encoding="utf-8")
        target = self.store / name / guid / name
        target.parent.mkdir(parents=True)
        target.write_bytes(b"x")
        (self.store / "000Admin" / "history.txt").write_text("\n".join(self.rows) + "\n", encoding="utf-8")
        return str(target)

    def find(self, build, name, variant=None, product="DDDPlayer", mode="exact"):
        found = _symstore_find(str(self.store), product, mode, build, name, variant)
        return found[0] if found else None

    def test_ddd_players_of_one_build_are_told_apart_by_variant(self):
        wina = self.register("DDDPlayer", "103529_WinA", "DDDPlayer.exe", "AAAA1")
        wint = self.register("DDDPlayer", "103529_WinT", "DDDPlayer.exe", "TTTT1")
        assert self.find(103529, "DDDPlayer.exe", "WinA") == wina
        assert self.find(103529, "DDDPlayer.exe", "WinT") == wint
        assert self.find(103529, "DDDPlayer.exe", "WinU") is None

    def test_the_variant_is_matched_without_regard_to_case(self):
        wina = self.register("DDDPlayer", "103529_WinA", "DDDPlayer.exe", "AAAA1")
        assert self.find(103529, "DDDPlayer.exe", "WINA") == wina

    def test_a_registration_without_a_variant_is_never_used_for_a_variant(self):
        self.register("DDDPlayer", "103529", "DDDPlayer.exe", "OLD01")
        assert self.find(103529, "DDDPlayer.exe", "WinA") is None

    def test_the_newest_registration_of_the_same_variant_wins(self):
        self.register("DDDPlayer", "103529_WinA", "DDDPlayer.exe", "AAAA1")
        newer = self.register("DDDPlayer", "103529_WinA", "DDDPlayer.exe", "AAAA2")
        assert self.find(103529, "DDDPlayer.exe", "WinA") == newer

    def test_a_longer_build_id_does_not_match(self):
        self.register("DDDPlayer", "1035290_WinA", "DDDPlayer.exe", "AAAA1")
        assert self.find(103529, "DDDPlayer.exe", "WinA") is None

    def test_pdbs_are_told_apart_by_file_name(self):
        wina = self.register("WiFiDriver", "X_103529_ENG_Free_WinA", "Netwaw20.pdb", "AAAA1")
        wint = self.register("WiFiDriver", "X_103529_ENG_Free_WinT", "Netwtw10.pdb", "TTTT1")
        assert self.find(103529, "Netwaw20.pdb", product="WiFiDriver", mode="contains") == wina
        assert self.find(103529, "Netwtw10.pdb", product="WiFiDriver", mode="contains") == wint

    def test_a_missing_transaction_file_is_skipped(self):
        good = self.register("DDDPlayer", "103529_WinA", "DDDPlayer.exe", "AAAA1")
        self.rows.append('0000000099,add,file,01/01/2026,10:00:00,"DDDPlayer","103529_WinA","c"')
        (self.store / "000Admin" / "history.txt").write_text("\n".join(self.rows) + "\n", encoding="utf-8")
        assert self.find(103529, "DDDPlayer.exe", "WinA") == good
