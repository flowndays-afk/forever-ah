import unittest

from ah.pricing import Listing, ask_metrics, clean_listings, infer_sales, trade_stats

CFG = {"mad_k": 3.0, "cheap_lone_ratio": 0.5, "cheap_lone_share": 0.02, "market_share": 0.15}
G = 10000  # 1 gold in copper


def L(aid, qty, gold, tl="LONG", item=1):
    return Listing(aid, item, qty, int(gold * G), tl)


class TestAsk(unittest.TestCase):
    def test_lone_cheap_and_overpriced_removed(self):
        book = [L(1, 1, 0.5)] + [L(10 + i, 20, 10 + i * 0.1) for i in range(20)] + [L(99, 5, 80)]
        clean, out = clean_listings(book, CFG)
        self.assertEqual({o.auction_id for o in out}, {1, 99})
        m = ask_metrics(book, CFG)
        self.assertEqual(m["min_ask"], int(0.5 * G))
        self.assertGreaterEqual(m["floor_ask"], 10 * G)
        self.assertLess(m["market_ask"], 10.5 * G)

    def test_deep_cheap_supply_kept(self):
        # cheap but with real depth -> it's the market, keep it
        book = [L(1, 400, 5)] + [L(10 + i, 20, 10) for i in range(10)]
        clean, out = clean_listings(book, CFG)
        self.assertIn(1, {c.auction_id for c in clean})


class TestSales(unittest.TestCase):
    def test_cheapest_first_and_cancel(self):
        prev = [L(1, 10, 10), L(2, 10, 11), L(3, 10, 30), L(4, 10, 12, tl="SHORT"), L(5, 20, 11.5)]
        cur = [L(2, 10, 11), L(5, 15, 11.5)]  # 1 bought, 3 cancelled (pricier than surviving 2), 4 expired, 5 partial
        sales = infer_sales(prev, cur)
        self.assertIn((10 * G, 10), sales)
        self.assertIn((int(11.5 * G), 5), sales)
        self.assertNotIn((30 * G, 10), sales)
        self.assertNotIn((12 * G, 10), sales)
        t = trade_stats(sales, CFG)
        self.assertEqual(t["sold_qty"], 15)


if __name__ == "__main__":
    unittest.main()
