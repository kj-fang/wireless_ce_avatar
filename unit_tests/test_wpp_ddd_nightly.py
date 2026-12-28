import unittest
from unittest import mock

from services.etl_parser import wpp_ddd_parser as parser_module
from services.etl_parser.wpp_ddd_parser import DddParser, WppParserError


class DddNightlyLookupTests(unittest.TestCase):
    def setUp(self):
        # Skip the constructor: it creates a workspace folder and changes the working directory.
        self.parser = object.__new__(DddParser)
        self.parser.get_latest_nightly = mock.Mock()

    def build_details(self):
        return self.parser._DddParser__get_build_details_using_dddplayer()

    def test_an_unreachable_pf_falls_back_to_reading_the_binary(self):
        self.parser.get_latest_nightly.side_effect = WppParserError("no PF")
        with mock.patch.object(parser_module, "ANUBIS_ONLY", False):
            assert self.build_details() == (0, "")
        self.parser.get_latest_nightly.assert_called_once_with(fatal=False)

    def test_anubis_only_never_asks_pf_for_the_nightly(self):
        with mock.patch.object(parser_module, "ANUBIS_ONLY", True):
            assert self.build_details() == (0, "")
        self.parser.get_latest_nightly.assert_not_called()
