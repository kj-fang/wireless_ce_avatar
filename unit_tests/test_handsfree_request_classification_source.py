import unittest

from services.handsfree.case_reader import request_classification_source

CUSTOMER = ["2026-11-30 09:00", "Customer", "Wi-Fi drops after resume"]
INTEL_LATER = ["2026-12-01 08:00", "Agent", "Self-authored test comment"]
PARTNER = ["2026-12-02 08:00", "Partner - Agent", "Partner-authored update"]


class TestRequestClassificationSourceAnyAuthor(unittest.TestCase):
    def test_default_behavior_is_unchanged_and_ignores_an_intel_only_comment(self):
        source = request_classification_source("Case description", [INTEL_LATER])
        self.assertEqual((source["kind"], source["text"]), ("description", "Case description"))

    def test_the_override_is_off_by_default(self):
        with_default = request_classification_source("Case description", [CUSTOMER, INTEL_LATER])
        self.assertEqual(with_default["text"], CUSTOMER[2])          # Intel's later comment is still ignored

    def test_the_override_lets_the_latest_comment_of_any_author_through(self):
        source = request_classification_source("Case description", [CUSTOMER, INTEL_LATER], any_author=True)
        self.assertEqual((source["kind"], source["author"], source["text"]),
                         ("comment", INTEL_LATER[1], INTEL_LATER[2]))

    def test_a_real_customer_comment_still_wins_when_it_is_the_latest_even_with_the_override_on(self):
        customer_latest = ["2026-12-03 08:00", "Customer", "A real later customer reply"]
        source = request_classification_source("Case description", [INTEL_LATER, customer_latest],
                                                any_author=True)
        self.assertEqual(source["text"], customer_latest[2])

    def test_the_auto_scan_trigger_timestamp_still_applies_with_the_override_on(self):
        source = request_classification_source("Case description", [CUSTOMER, INTEL_LATER, PARTNER],
                                                trigger_update=CUSTOMER[0], any_author=True)
        self.assertEqual((source["text"], source["matched_trigger"]), (CUSTOMER[2], True))

    def test_no_comments_at_all_still_falls_back_to_the_description(self):
        source = request_classification_source("Case description", [], any_author=True)
        self.assertEqual((source["kind"], source["text"]), ("description", "Case description"))


if __name__ == "__main__":
    unittest.main()
