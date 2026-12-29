import unittest
from types import SimpleNamespace

from services.handsfree.investigation_categories import (
    available_categories, compile_keyword, describe_categories, resolve_skill_filters,
)


def skill(keywords, exclusive=None):
    return SimpleNamespace(name="test", description="test skill", keywords=keywords,
                           exclusive=exclusive or [], expert_rules="rules")


class TestInvestigationCategories(unittest.TestCase):
    def test_categories_resolve_to_runtime_skill_ids_and_keep_a_fingerprint(self):
        filters = resolve_skill_filters(
            ["connectivity", "p2p"], "wifi",
            {"connection_flow": skill(["TASK_CONNECT"]),
             "assert_code_analysis": skill(["ASSERT", "rtStatus"]),
             "wfd_p2p_flow": skill(["TASK_P2P_DISCOVERY"]),
             "P2P_PIE_Supported_Channel_Query": skill(["OID_WIFI_P2P_GO_QUERY_SUPPORTED_CHANNELS"])},
        )
        self.assertEqual([item.skill_id for item in filters], [
            "connection_flow", "assert_code_analysis", "wfd_p2p_flow", "P2P_PIE_Supported_Channel_Query",
        ])
        self.assertEqual(filters[2].category_ids, ("p2p",))
        self.assertEqual(len(filters[0].fingerprint), 64)

    def test_connectivity_and_disconnection_wifi_include_assert_skill(self):
        assert_skill = skill(["ASSERT", "rtStatus", "FATAL_ERROR"])
        for category in ("connectivity", "disconnection"):
            with self.subTest(category=category):
                base_skill = skill(["TASK_CONNECT"] if category == "connectivity" else ["DeAuth"])
                skills = {
                    ("connection_flow" if category == "connectivity" else "disconnection_analysis"): base_skill,
                    "assert_code_analysis": assert_skill,
                }
                resolved = resolve_skill_filters([category], "wifi", skills)
                self.assertIn("assert_code_analysis", [item.skill_id for item in resolved])

    def test_category_mapping_is_strict_about_domain_and_missing_runtime_skills(self):
        with self.assertRaisesRegex(ValueError, "unsupported for bt"):
            resolve_skill_filters(["p2p"], "bt", {})
        with self.assertRaisesRegex(ValueError, "unavailable: connection_flow"):
            resolve_skill_filters(["connectivity"], "wifi", {})
        with self.assertRaisesRegex(ValueError, "unsupported log category"):
            resolve_skill_filters(["Connectivity"], "wifi", {})

    def test_p2p_and_bluetooth_categories_resolve_to_domain_skills(self):
        wifi = {"wfd_p2p_flow": skill(["TASK_P2P_DISCOVERY"]),
                "P2P_PIE_Supported_Channel_Query": skill(["OID_WIFI_P2P_GO_QUERY_SUPPORTED_CHANNELS"])}
        bluetooth = {"Bluetooth_device_abnormal_disconnected": skill(["[CMD DEC]Disconnect"]),
                     "Bluetooth_Connection_Lifecycle_Analysis": skill(["[EVT DEC]DisconnectionCompl"])}
        self.assertEqual([item.skill_id for item in resolve_skill_filters(["p2p"], "wifi", wifi)],
                         list(wifi))
        self.assertEqual([item.skill_id for item in resolve_skill_filters(["disconnection"], "bt", bluetooth)],
                         list(bluetooth))
        self.assertIn("p2p", available_categories("wifi", wifi))
        self.assertNotIn("p2p", available_categories("wifi", {"wfd_p2p_flow": wifi["wfd_p2p_flow"]}))

    def test_runtime_skill_changes_change_the_audit_fingerprint(self):
        before = resolve_skill_filters(["connectivity"], "wifi", {
            "connection_flow": skill(["TASK_CONNECT"]),
            "assert_code_analysis": skill(["ASSERT"]),
        })[0]
        after = resolve_skill_filters(["connectivity"], "wifi", {
            "connection_flow": skill(["TASK_CONNECT", "TASK_DISCONNECT"]),
            "assert_code_analysis": skill(["ASSERT"]),
        })[0]
        self.assertNotEqual(before.fingerprint, after.fingerprint)

    def test_category_catalog_explains_scope_and_includes_runtime_skill_descriptions(self):
        catalog = describe_categories(("p2p",), "wifi", {
            "wfd_p2p_flow": skill(["TASK_P2P_DISCOVERY"]),
            "P2P_PIE_Supported_Channel_Query": skill(["OID_WIFI_P2P_GO_QUERY_SUPPORTED_CHANNELS"]),
        })
        self.assertIn("Miracast", catalog[0]["description"])
        self.assertEqual([item["skill_id"] for item in catalog[0]["mapped_skills"]], [
            "wfd_p2p_flow", "P2P_PIE_Supported_Channel_Query",
        ])
        self.assertEqual(catalog[0]["mapped_skills"][0]["description"], "test skill")

    def test_only_star_is_a_wildcard_and_brackets_stay_literal(self):
        self.assertIsNotNone(compile_keyword("TASK_CONNECT*CLIENT").search("TASK_CONNECT_ABC_CLIENT"))
        self.assertIsNone(compile_keyword("[CMD DEC]Disconnect").search("CDisconnect"))
        self.assertIsNotNone(compile_keyword("[CMD DEC]Disconnect").search("[CMD DEC]Disconnect"))
        self.assertIsNone(compile_keyword("TASK_CONNECT?CLIENT").search("TASK_CONNECT_CLIENT"))


if __name__ == "__main__":
    unittest.main()