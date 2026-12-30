import unittest
from datetime import timedelta

import httpx

from app.crypto.feed import CoinbaseFeed, FeedError, aggregate, parse_candles, parse_trades
from tests.crypto_fakes import D, at, history


def trade_row(identifier, when, price="100", size="1"):
    return {"trade_id": identifier, "side": "buy", "price": price, "size": size, "time": when.isoformat().replace("+00:00", "Z")}


class FeedTests(unittest.TestCase):
    def feed(self, handler):
        client = httpx.Client(base_url="https://test.invalid", transport=httpx.MockTransport(handler))
        self.addCleanup(client.close)
        self.sleeps = []
        return CoinbaseFeed(client, self.sleeps.append)

    def test_malformed_and_nonpositive_records_are_dropped(self):
        rows = [trade_row(3, at()), trade_row(2, at(), price="0"), trade_row(1, at(), size="-1"), {"trade_id": 9}, None,
                trade_row(4, at(), price="NaN"), trade_row(3, at())]
        self.assertEqual([t.trade_id for t in parse_trades("BTC-EUR", rows)], [3])
        stamp = int(at().timestamp())
        good = [stamp, 9, 11, 10, 10, 5]
        self.assertEqual(len(parse_candles([good, good])), 1)
        for bad in ([stamp, 0, 11, 10, 10, 5], [stamp, 9, 11, 10, 10, 0], [stamp, 9, 11, 12, 10, 5], [stamp + 60, 9, 11, 10, 10, 5], [1], "x"):
            self.assertEqual(parse_candles([bad]), {})
        self.assertEqual(parse_candles([good, [stamp, 9, 11, 10, 11, 5]]), {})
        with self.assertRaises(FeedError):
            parse_candles({"message": "no"})

    def test_aggregation(self):
        hourly = history(at(), 98, volume=2)
        bar, missing = aggregate(hourly, at(-4))
        self.assertEqual((bar.close, bar.volume, bar.hours, missing), (D(98), D(8), 4, 0))
        del hourly[at(-1)]
        self.assertEqual(aggregate(hourly, at(-4))[0].hours, 3)
        del hourly[at(-2)]
        self.assertEqual(aggregate(hourly, at(-4)), (None, 2))

    def test_trades_page_back_to_submission(self):
        def handler(request):
            top = int(request.url.params.get("after", 1001)) - 1
            return httpx.Response(200, json=[trade_row(i, at() + timedelta(seconds=i)) for i in range(top, top - 100, -1)])
        trades, complete = self.feed(handler).trades("BTC-EUR", at() + timedelta(seconds=750))
        self.assertTrue(complete)
        self.assertEqual((trades[0].trade_id, trades[-1].trade_id, len(trades)), (701, 1000, 300))
        trades, complete = self.feed(handler).trades("BTC-EUR", at(-10))
        self.assertFalse(complete)

    def test_retries_are_bounded(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(429 if len(calls) < 3 else 200, json=[])
        self.assertEqual(self.feed(handler).trades("BTC-EUR"), ([], True))
        self.assertEqual((len(calls), len(self.sleeps)), (3, 2))
        for status, expected in ((503, 3), (404, 1)):
            calls.clear()

            def failing(request, status=status):
                calls.append(request)
                return httpx.Response(status)
            with self.assertRaises(FeedError):
                self.feed(failing).trades("BTC-EUR")
            self.assertEqual(len(calls), expected)

    def test_missing_hours_are_refetched_with_another_url(self):
        urls = []

        def handler(request):
            urls.append(str(request.url))
            hours = range(10) if len(urls) > 1 else [h for h in range(10) if h != 4]
            return httpx.Response(200, json=[[int(at(h).timestamp()), 9, 11, 10, 10, 5] for h in hours])
        self.assertEqual(len(self.feed(handler).hourly_confirmed("BTC-EUR", at(), at(10))), 10)
        self.assertEqual(len(set(urls)), 2)


if __name__ == "__main__":
    unittest.main()
