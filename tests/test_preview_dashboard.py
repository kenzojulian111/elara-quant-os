import unittest
from unittest.mock import patch

from scripts import preview_dashboard


class DashboardPreviewTests(unittest.TestCase):
    def test_quote_history_covers_the_full_replay_for_each_instrument(self):
        bars = list(preview_dashboard.candles())
        market = preview_dashboard.quotes(bars)
        self.assertEqual(market["crypto"][0]["trend"], [bar.close for bar in bars])
        for rows in market.values():
            for row in rows:
                with self.subTest(symbol=row["symbol"]):
                    self.assertEqual(len(row["trend"]), len(bars))
                    self.assertEqual(row["trend"][-1], row["price"])
                    self.assertEqual(row["updated_at"], bars[-1].ts.timestamp())

    def test_preview_embeds_isolated_paper_reports_and_local_assets(self):
        bars = list(preview_dashboard.candles())[:30]
        with patch.object(preview_dashboard, "candles", return_value=bars):
            data = preview_dashboard.preview_data()
        snapshot = data["snapshot"]
        self.assertEqual(snapshot["mode"], "paper")
        self.assertEqual(snapshot["history"][-1]["close"], data["market"]["crypto"][0]["price"])
        self.assertEqual(len(snapshot["decisions"]), 20)
        for row in snapshot["decisions"]:
            replay = data["reports"][row["trace_id"]]
            self.assertTrue(replay["integrity_ok"])
            self.assertEqual(replay["report"]["signal"], row["direction"])

        html = preview_dashboard.render_preview(data)
        self.assertIn("OFFLINE PREVIEW", html)
        self.assertIn("default-src 'none'", html)
        self.assertNotIn("<script src=", html)
        self.assertNotIn("<link ", html)
        self.assertIn(snapshot["decisions"][0]["trace_id"], html)
