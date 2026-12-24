"""Unit tests for deterministic pricing & compliance tools.

Run: pytest tests/test_pricing_tools.py -v
"""

import unittest
from ragbot.tools.pricing_tools import check_model_eligibility, estimate_monthly_api_cost


class TestPricingTools(unittest.TestCase):
    def test_pub01_deepseek_flash_offpeak_with_cache(self):
        res = estimate_monthly_api_cost(
            model_id="deepseek-flash",
            monthly_input_m_tokens=100,
            monthly_output_m_tokens=20,
            cache_hit_ratio=0.60,
            use_off_peak=True,
        )
        # Uncached 40M * 0.30 = 12.0; Cached 60M * 0.006 = 0.36; Output 20M * 1.20 = 24.0
        # Subtotal = 36.36; Off-peak 0.5x = 18.18
        self.assertAlmostEqual(res["total_monthly_cost"], 18.18, places=2)

    def test_pub02_gemini_2027_price_hike(self):
        dec_res = estimate_monthly_api_cost(
            model_id="gemini-3.8-flash",
            monthly_input_m_tokens=50,
            monthly_output_m_tokens=10,
            billing_date="2026-12-20",
        )
        jan_res = estimate_monthly_api_cost(
            model_id="gemini-3.8-flash",
            monthly_input_m_tokens=50,
            monthly_output_m_tokens=10,
            billing_date="2027-01-05",
        )
        self.assertAlmostEqual(dec_res["total_monthly_cost"], 75.0, places=2)
        self.assertAlmostEqual(jan_res["total_monthly_cost"], 150.0, places=2)
        self.assertTrue(any("2027-01-01" in w for w in jan_res["warnings"]))

    def test_pub03_bailian_batch_cache_conflict_raises(self):
        with self.assertRaises(ValueError) as ctx:
            estimate_monthly_api_cost(
                model_id="qwen4-max-intl",
                monthly_input_m_tokens=50,
                monthly_output_m_tokens=10,
                cache_hit_ratio=0.80,
                use_batch_api=True,
            )
        self.assertIn("不可叠加", str(ctx.exception))

    def test_pub04_china_filing_and_500k_context(self):
        res = check_model_eligibility(
            require_china_filing=True,
            min_context_tokens=500000,
        )
        eligible_ids = {m["model_id"] for m in res["eligible_models"]}
        self.assertIn("deepseek-flash", eligible_ids)
        self.assertIn("tencent-hy4-preview", eligible_ids)
        self.assertNotIn("tencent-hy3", eligible_ids)        # 256K < 500K
        self.assertNotIn("gemini-3.8-flash", eligible_ids)   # overseas
        self.assertNotIn("gpt-6.1-sol", eligible_ids)        # overseas

    def test_pub07_openai_data_residency_surcharge(self):
        res = estimate_monthly_api_cost(
            model_id="gpt-6.1-sol",
            monthly_input_m_tokens=10,
            monthly_output_m_tokens=2,
            use_data_residency=True,
        )
        # Base = 10*2 + 2*10 = 40; +10% = 44.0
        self.assertAlmostEqual(res["total_monthly_cost"], 44.0, places=2)

    def test_pub08_batch_and_realtime_conflict(self):
        res = check_model_eligibility(require_batch_api=True, require_realtime=True)
        self.assertEqual(res["status"], "conflict")

    def test_pub06_cross_currency_fx(self):
        res_ds_v4_pro = estimate_monthly_api_cost(
            model_id="deepseek-v4-pro",
            monthly_input_m_tokens=20,
            monthly_output_m_tokens=5,
            use_off_peak=False,
            cache_hit_ratio=0,
            target_currency="CNY",
        )
        res_hy4_preview = estimate_monthly_api_cost(
            model_id="tencent-hy4-preview",
            monthly_input_m_tokens=20,
            monthly_output_m_tokens=5,
            use_off_peak=False,
            cache_hit_ratio=0,
        )
        self.assertLess(res_hy4_preview["total_monthly_cost"], res_ds_v4_pro["converted_monthly_cost"])
        self.assertAlmostEqual(res_ds_v4_pro["converted_monthly_cost"], 332.64, places=2)
        self.assertAlmostEqual(res_hy4_preview["total_monthly_cost"], 210.0, places=2)

    def test_pub09_cache_savings(self):
        res_ds_v4_pro_0_cache = estimate_monthly_api_cost(
            model_id="deepseek-v4-pro",
            monthly_input_m_tokens=50,
            monthly_output_m_tokens=5,
            use_off_peak=False,
            cache_hit_ratio=0,
        )
        res_ds_v4_pro_80_cache = estimate_monthly_api_cost(
            model_id="deepseek-v4-pro",
            monthly_input_m_tokens=50,
            monthly_output_m_tokens=5,
            use_off_peak=False,
            cache_hit_ratio=0.80,
        )
        diff_cache_0_to_80 = res_ds_v4_pro_0_cache["total_monthly_cost"] - res_ds_v4_pro_80_cache["total_monthly_cost"]
        self.assertAlmostEqual(diff_cache_0_to_80, 51.04, places=2)

    def test_negative_tokens_rejected(self):
        with self.assertRaises(ValueError) as neg_token_err:
            estimate_monthly_api_cost(
                model_id="deepseek-v4-pro",
                monthly_input_m_tokens=-10,
                monthly_output_m_tokens=5,
                use_off_peak=False,
                cache_hit_ratio=0,
            )
        self.assertIn("Token volumes must be non-negative.", str(neg_token_err.exception))

        with self.assertRaises(ValueError) as over_cache_ratio_err:
            estimate_monthly_api_cost(
                model_id="deepseek-v4-pro",
                monthly_input_m_tokens=10,
                monthly_output_m_tokens=5,
                use_off_peak=False,
                cache_hit_ratio=1.5,
            )
        self.assertIn("cache_hit_ratio must be between 0.0 and 1.0.", str(over_cache_ratio_err.exception))


if __name__ == "__main__":
    unittest.main()
