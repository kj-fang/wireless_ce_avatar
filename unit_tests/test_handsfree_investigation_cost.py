import unittest

from services.handsfree.investigation_cost import usage_cost


class TestUsageCost(unittest.TestCase):
    def test_a_priced_call_is_costed_from_its_tokens(self):
        result = usage_cost([{"call_id": "a", "model_or_deployment": "claude-sonnet-4-6",
                              "input_tokens": 1_000_000, "output_tokens": 1_000_000}])
        self.assertEqual(result["by_call"], {"a": 18.0})        # $3 in + $15 out per million
        self.assertEqual(result["total_usd"], 18.0)
        self.assertEqual(result["unpriced_models"], [])

    def test_cached_tokens_use_their_own_multipliers(self):
        result = usage_cost([{"call_id": "a", "model_or_deployment": "claude-sonnet-4-6", "input_tokens": 0,
                              "output_tokens": 0, "cache_read_tokens": 1_000_000, "cache_write_tokens": 1_000_000}])
        self.assertEqual(result["total_usd"], 4.05)             # 0.3 read + 3.75 write

    def test_an_unknown_model_is_unpriced_and_never_guessed(self):
        result = usage_cost([{"call_id": "a", "model_or_deployment": "some-new-model", "input_tokens": 5000},
                             {"call_id": "b", "model_or_deployment": "claude-sonnet-4-6", "input_tokens": 1_000_000}])
        self.assertIsNone(result["by_call"]["a"])
        self.assertEqual(result["total_usd"], 3.0)
        self.assertEqual(result["unpriced_models"], ["some-new-model"])

    def test_nothing_in_nothing_out(self):
        self.assertEqual(usage_cost(None)["by_call"], {})
        self.assertEqual(usage_cost([None, "x"])["total_usd"], 0.0)


if __name__ == "__main__":
    unittest.main()
