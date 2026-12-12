import unittest

from binance_surge import density as dn
from binance_surge import exchanges as ex
from binance_surge.chart import build_scene
from binance_surge.binance_api import Candle
from binance_surge.settings import Settings


class FakeHttp:
    """Answers by URL fragment: routes = {fragment: callable(params, body) -> (status, data)}; records calls."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, url, params=None, body=None):
        self.calls.append((url, params, body))
        for fragment, handler in self.routes.items():
            if fragment in url:
                return handler(params or {}, body)
        return 404, None


def hub_with(routes, clock=None):
    http = FakeHttp(routes)
    return ex.ExchangeHub(http=http, clock=clock or (lambda: 1000.0)), http


class HelpersTest(unittest.TestCase):
    def test_base_and_scale_candidates(self):
        self.assertEqual(ex.base_of("BTCUSDT"), "BTC")
        self.assertEqual(ex.scale_candidates("BTC"), [("BTC", 1.0)])
        self.assertEqual(ex.scale_candidates("1000PEPE"), [("1000PEPE", 1.0), ("PEPE", 1000.0)])
        self.assertEqual(ex.scale_candidates("1MBABYDOGE"), [("1MBABYDOGE", 1.0), ("BABYDOGE", 1_000_000.0)])

    def test_parse_levels_variants(self):
        self.assertEqual(ex.parse_levels([["2", "3", "0", "1"]], 2.0, 10.0), [(4.0, 30.0)])
        self.assertEqual(ex.parse_levels([{"p": "5", "s": 7}]), [(5.0, 7.0)])
        self.assertEqual(ex.parse_levels([{"px": "5", "sz": "7", "n": 1}]), [(5.0, 7.0)])
        self.assertEqual(ex.parse_levels([["x", "1"], ["1", "0"], None]), [])

    def test_every_exchange_has_a_fetcher_url_and_setting(self):
        hub = ex.ExchangeHub(http=lambda *a, **k: (404, None))
        settings = Settings()
        self.assertEqual(len(ex.EXCHANGES), 23)
        for info in ex.EXCHANGES:
            self.assertTrue(hasattr(hub, f"_fetch_{info.id}"), info.id)
            self.assertTrue(hasattr(settings, f"dens_ex_{info.id}"), info.id)
            self.assertIn(info.kind, ("F", "S"))
        self.assertEqual(set(ex.enabled_ids(settings)), {e.id for e in ex.EXCHANGES})
        settings.dens_ex_okx_f = False
        self.assertNotIn("okx_f", ex.enabled_ids(settings))
        self.assertIn("okx_s", ex.enabled_ids(settings))


class ExchangeParsingTest(unittest.TestCase):
    def test_binance_futures(self):
        hub, http = hub_with({"fapi.binance.com": lambda p, b: (200, {"bids": [["99", "2"], ["98", "1"]], "asks": [["101", "3"]]})})
        book = hub.fetch("binance_f", "BTCUSDT")
        self.assertEqual(book.bids, [(99.0, 2.0), (98.0, 1.0)])
        self.assertEqual(book.asks, [(101.0, 3.0)])
        self.assertEqual(http.calls[0][1]["symbol"], "BTCUSDT")

    def test_unknown_symbol_is_remembered_for_a_while(self):
        now = [1000.0]
        hub, http = hub_with({"fapi.binance.com": lambda p, b: (400, {"code": -1121})}, clock=lambda: now[0])
        with self.assertRaises(ex.NotListed):
            hub.fetch("binance_f", "XYZUSDT")
        with self.assertRaises(ex.NotListed):
            hub.fetch("binance_f", "XYZUSDT")
        self.assertEqual(len(http.calls), 1)                 # the second answer came from the memory
        now[0] += ex.MISSING_CACHE_SEC + 1
        with self.assertRaises(ex.NotListed):
            hub.fetch("binance_f", "XYZUSDT")
        self.assertEqual(len(http.calls), 2)

    def test_rate_limit_and_server_errors_are_not_remembered(self):
        hub, http = hub_with({"fapi.binance.com": lambda p, b: (429, None)})
        with self.assertRaises(ex.ExchangeError):
            hub.fetch("binance_f", "BTCUSDT")
        with self.assertRaises(ex.ExchangeError):
            hub.fetch("binance_f", "BTCUSDT")
        self.assertEqual(len(http.calls), 2)

    def test_bybit(self):
        hub, _ = hub_with({"bybit.com": lambda p, b: (200, {"retCode": 0, "result": {"b": [["10", "5"]], "a": [["11", "4"]]}})})
        book = hub.fetch("bybit_f", "ABCUSDT")
        self.assertEqual((book.bids, book.asks), ([(10.0, 5.0)], [(11.0, 4.0)]))
        hub, _ = hub_with({"bybit.com": lambda p, b: (200, {"retCode": 10001, "retMsg": "params error"})})
        with self.assertRaises(ex.NotListed):
            hub.fetch("bybit_f", "ABCUSDT")

    def test_okx_converts_contracts_to_coins(self):
        routes = {
            "public/instruments": lambda p, b: (200, {"data": [{"instId": "BTC-USDT-SWAP", "ctVal": "0.01"},
                                                                {"instId": "BTC-USD-SWAP", "ctVal": "100"}]}),
            "market/books": lambda p, b: (200, {"data": [{"bids": [["100", "300", "0", "4"]], "asks": [["101", "200", "0", "2"]]}]}),
        }
        hub, http = hub_with(routes)
        book = hub.fetch("okx_f", "BTCUSDT")
        self.assertEqual(book.bids, [(100.0, 3.0)])            # 300 contracts x 0.01 BTC
        self.assertEqual(book.asks, [(101.0, 2.0)])
        self.assertEqual(http.calls[-1][1]["instId"], "BTC-USDT-SWAP")
        with self.assertRaises(ex.NotListed):
            hub.fetch("okx_f", "ZZZUSDT")

    def test_gate_uses_quanto_multiplier(self):
        routes = {
            "futures/usdt/contracts": lambda p, b: (200, [{"name": "ETH_USDT", "quanto_multiplier": "0.1"}]),
            "futures/usdt/order_book": lambda p, b: (200, {"asks": [{"p": "2001", "s": 50}], "bids": [{"p": "2000", "s": 100}]}),
        }
        hub, _ = hub_with(routes)
        book = hub.fetch("gate_f", "ETHUSDT")
        self.assertEqual(book.bids, [(2000.0, 10.0)])
        self.assertEqual(book.asks, [(2001.0, 5.0)])

    def test_gate_steps_the_limit_down_on_error(self):
        seen = []

        def order_book(p, b):
            seen.append(p["limit"])
            return (400, None) if p["limit"] > 50 else (200, {"asks": [{"p": "1", "s": 1}], "bids": [{"p": "1", "s": 1}]})
        hub, _ = hub_with({"contracts": lambda p, b: (200, [{"name": "A_USDT", "quanto_multiplier": "1"}]),
                           "order_book": order_book})
        hub.fetch("gate_f", "AUSDT")
        self.assertEqual(seen, [100, 50])

    def test_bitget(self):
        hub, http = hub_with({"merge-depth": lambda p, b: (200, {"code": "00000", "data": {"asks": [["5", "2"]], "bids": [["4", "3"]]}})})
        book = hub.fetch("bitget_f", "ABCUSDT")
        self.assertEqual((book.bids, book.asks), ([(4.0, 3.0)], [(5.0, 2.0)]))
        self.assertEqual(http.calls[0][1]["productType"], "USDT-FUTURES")

    def test_hyperliquid_uses_post_and_k_prefix(self):
        def info(p, body):
            if body["type"] == "meta":
                return 200, {"universe": [{"name": "BTC"}, {"name": "kPEPE"}]}
            return 200, {"levels": [[{"px": "0.0123", "sz": "1000", "n": 3}], [{"px": "0.0124", "sz": "500", "n": 1}]]}
        hub, http = hub_with({"hyperliquid": info})
        book = hub.fetch("hyperliquid_f", "1000PEPEUSDT")
        self.assertEqual(http.calls[-1][2], {"type": "l2Book", "coin": "kPEPE"})
        self.assertAlmostEqual(book.bids[0][0], 12.3)           # kPEPE price x 1000 = Binance 1000PEPE price
        self.assertEqual(book.asks[0][1], 500.0)

    def test_kucoin_lots_and_btc_name(self):
        routes = {
            "contracts/active": lambda p, b: (200, {"data": [{"symbol": "XBTUSDTM", "multiplier": 0.001, "quoteCurrency": "USDT", "isInverse": False}]}),
            "level2/depth100": lambda p, b: (200, {"data": {"bids": [[66968, 2000]], "asks": [[66969.1, 1000]]}}),
        }
        hub, http = hub_with(routes)
        book = hub.fetch("kucoin_f", "BTCUSDT")
        self.assertEqual(http.calls[-1][1]["symbol"], "XBTUSDTM")
        self.assertEqual(book.bids, [(66968.0, 2.0)])

    def test_bingx_sorts_asks(self):
        hub, _ = hub_with({"bingx": lambda p, b: (200, {"code": 0, "data": {"bids": [["9", "1"], ["10", "1"]], "asks": [["13", "1"], ["12", "1"]]}})})
        book = hub.fetch("bingx_f", "ABCUSDT")
        self.assertEqual([p for p, _q in book.bids], [10.0, 9.0])
        self.assertEqual([p for p, _q in book.asks], [12.0, 13.0])

    def test_upbit_converts_krw_to_usdt(self):
        routes = {
            "market/all": lambda p, b: (200, [{"market": "KRW-BTC"}, {"market": "KRW-USDT"}]),
            "v1/ticker": lambda p, b: (200, [{"trade_price": 1400.0}]),
            "v1/orderbook": lambda p, b: (200, [{"orderbook_units": [{"ask_price": 140_000_000, "bid_price": 139_860_000,
                                                                       "ask_size": 0.5, "bid_size": 1.5}]}]),
        }
        hub, _ = hub_with(routes)
        book = hub.fetch("upbit_s", "BTCUSDT")
        self.assertAlmostEqual(book.asks[0][0], 100_000.0)
        self.assertAlmostEqual(book.bids[0][0], 99_900.0)
        self.assertEqual(book.bids[0][1], 1.5)

    def test_binance_alpha(self):
        routes = {
            "alpha/all/token/list": lambda p, b: (200, {"data": [
                {"symbol": "gorilla", "alphaId": "ALPHA_175", "volume24h": "10"},
                {"symbol": "GORILLA", "alphaId": "ALPHA_999", "volume24h": "99999"}]}),
            "alpha-trade/fullDepth": lambda p, b: (200, {"data": {"bids": [["0.0004", "1000"]], "asks": [["0.0005", "10"]]}}),
        }
        hub, http = hub_with(routes)
        book = hub.fetch("alpha_s", "GORILLAUSDT")
        self.assertEqual(http.calls[-1][1]["symbol"], "ALPHA_999USDT")   # the most traded token with that ticker
        self.assertEqual(book.bids, [(0.0004, 1000.0)])
        with self.assertRaises(ex.NotListed):
            hub.fetch("alpha_s", "BTCUSDT")

    def test_coinbase_tries_usd_then_usdt(self):
        hub = ex.ExchangeHub(http=lambda url, p=None, b=None: (404, None) if "-USD/" in url else (200, {"bids": [["7", "2", 1]], "asks": [["8", "1", 1]]}))
        result = hub.fetch("coinbase_s", "ABCUSDT")
        self.assertEqual(result.bids, [(7.0, 2.0)])

    def test_kraken_names_and_unknown_pair(self):
        seen = []

        def depth(p, b):
            seen.append(p["pair"])
            if p["pair"] == "XBTUSD":
                return 200, {"error": [], "result": {"XXBTZUSD": {"asks": [["101", "1", 1]], "bids": [["100", "2", 1]]}}}
            return 200, {"error": ["EQuery:Unknown asset pair"]}
        hub, _ = hub_with({"kraken.com": depth})
        book = hub.fetch("kraken_s", "BTCUSDT")
        self.assertEqual(seen, ["XBTUSD"])
        self.assertEqual(book.bids, [(100.0, 2.0)])
        with self.assertRaises(ex.NotListed):
            hub.fetch("kraken_s", "NOPEUSDT")

    def test_scaled_name_fallback(self):
        # Bybit-like exchange that lists PEPE (not 1000PEPE): price x 1000 matches Binance's 1000PEPE
        def orderbook(p, b):
            if p["symbol"] == "1000PEPEUSDT":
                return 200, {"retCode": 10001}
            return 200, {"retCode": 0, "result": {"b": [["0.00001", "5"]], "a": [["0.0000101", "5"]]}}
        hub, _ = hub_with({"bybit.com": orderbook})
        book = hub.fetch("bybit_f", "1000PEPEUSDT")
        self.assertAlmostEqual(book.bids[0][0], 0.01)

    def test_spot_markets(self):
        orderbook = lambda p, b: (200, {"retCode": 0, "result": {"b": [["9", "1"]], "a": [["10", "2"]]}})
        hub, http = hub_with({"bybit.com": orderbook})
        book = hub.fetch("bybit_s", "ABCUSDT")
        self.assertEqual(http.calls[0][1]["category"], "spot")
        self.assertEqual(book.asks, [(10.0, 2.0)])
        hub, http = hub_with({"okx.com/api/v5/market/books": lambda p, b: (200, {"code": "0", "data": [{"bids": [["5", "7", "0", "1"]], "asks": [["6", "3", "0", "1"]]}]})})
        book = hub.fetch("okx_s", "ABCUSDT")
        self.assertEqual(http.calls[0][1]["instId"], "ABC-USDT")
        self.assertEqual(book.bids, [(5.0, 7.0)])          # spot size is already in coins
        hub, _ = hub_with({"gateio.ws/api/v4/spot/order_book": lambda p, b: (200, {"bids": [["3", "4"]], "asks": [["4", "5"]]})})
        self.assertEqual(hub.fetch("gate_s", "ABCUSDT").bids, [(3.0, 4.0)])
        hub, _ = hub_with({"bitget.com/api/v2/spot": lambda p, b: (200, {"code": "00000", "data": {"bids": [["3", "4"]], "asks": [["4", "5"]]}})})
        self.assertEqual(hub.fetch("bitget_s", "ABCUSDT").asks, [(4.0, 5.0)])
        hub, _ = hub_with({"api.kucoin.com": lambda p, b: (200, {"code": "200000", "data": {"bids": [["3", "4"]], "asks": [["4", "5"]]}})})
        self.assertEqual(hub.fetch("kucoin_s", "ABCUSDT").bids, [(3.0, 4.0)])
        hub, _ = hub_with({"spot/v1/market/depth": lambda p, b: (200, {"code": 0, "data": {"bids": [["3", "4"]], "asks": [["4", "5"]]}})})
        self.assertEqual(hub.fetch("bingx_s", "ABCUSDT").bids, [(3.0, 4.0)])
        hub, http = hub_with({"sapi.asterdex.com": lambda p, b: (200, {"bids": [["3", "4"]], "asks": [["4", "5"]]})})
        self.assertEqual(hub.fetch("aster_s", "ABCUSDT").asks, [(4.0, 5.0)])
        self.assertTrue(http.calls[0][0].startswith("https://sapi."))

    def test_kraken_futures(self):
        hub, http = hub_with({"futures.kraken.com": lambda p, b: (200, {"result": "success", "orderBook": {"bids": [[100, 2]], "asks": [[101, 3]]}})})
        book = hub.fetch("kraken_f", "BTCUSDT")
        self.assertEqual(http.calls[0][1]["symbol"], "PF_XBTUSD")
        self.assertEqual(book.bids, [(100.0, 2.0)])
        hub, _ = hub_with({"futures.kraken.com": lambda p, b: (200, {"result": "error", "error": "unknown"})})
        with self.assertRaises(ex.NotListed):
            hub.fetch("kraken_f", "NOPEUSDT")

    def test_hyperliquid_spot(self):
        def info(p, body):
            if body["type"] == "spotMeta":
                return 200, {"tokens": [{"name": "USDC", "index": 0}, {"name": "UBTC", "index": 142}],
                             "universe": [{"name": "@142", "tokens": [142, 0]}]}
            return 200, {"levels": [[{"px": "100", "sz": "2", "n": 1}], [{"px": "101", "sz": "3", "n": 1}]]}
        hub, http = hub_with({"hyperliquid": info})
        book = hub.fetch("hyperliquid_s", "BTCUSDT")
        self.assertEqual(http.calls[-1][2], {"type": "l2Book", "coin": "@142"})
        self.assertEqual(book.bids, [(100.0, 2.0)])
        with self.assertRaises(ex.NotListed):
            hub.fetch("hyperliquid_s", "ZZZUSDT")

    def test_vataga_names_cover_the_supported_exchanges(self):
        from binance_surge import vataga
        for key in ("binance", "bybit", "okx", "gate", "bitget", "kucoin", "aster", "hyperliquid"):
            self.assertEqual(vataga.VATAGA_MARKETS[f"{key}_f"], (key, "F"))
            self.assertEqual(vataga.VATAGA_MARKETS[f"{key}_s"], (key, "S"))
        self.assertEqual(vataga.VATAGA_MARKETS["bingx_f"], ("bingx", "F"))     # BingX is in Vataga.terminal
        self.assertEqual(vataga.VATAGA_MARKETS["bingx_s"], ("bingx", "S"))
        for info in ex.EXCHANGES:                                              # every searched market can be opened
            self.assertIn(info.id, vataga.VATAGA_MARKETS, info.id)
            self.assertEqual(vataga.VATAGA_MARKETS[info.id][1], info.kind)

    def test_fetch_all_separates_books_missing_and_errors(self):
        routes = {
            "fapi.binance.com": lambda p, b: (200, {"bids": [["1", "1"]], "asks": [["2", "1"]]}),
            "bybit.com": lambda p, b: (200, {"retCode": 10001}),
            "fapi.asterdex.com": lambda p, b: (503, None),
        }
        hub, _ = hub_with(routes)
        books, errors, missing = hub.fetch_all(["binance_f", "bybit_f", "aster_f"], "ABCUSDT")
        self.assertEqual(list(books), ["binance_f"])
        self.assertEqual(missing, ["bybit_f"])
        self.assertIn("aster_f", errors)


def book_of(bids, asks):
    return ex.Book("x", "ABCUSDT", bids=sorted(bids, reverse=True), asks=sorted(asks))


class WallTest(unittest.TestCase):
    def test_find_walls_applies_size_and_distance(self):
        book = book_of([(99.0, 2000.0), (97.0, 3000.0), (80.0, 9000.0)], [(101.0, 1500.0), (101.5, 5.0)])
        walls = dn.find_walls(book, 100.0, 100_000.0, 5.0)
        self.assertEqual({(w.side, w.price) for w in walls}, {("bid", 99.0), ("bid", 97.0), ("ask", 101.0)})
        self.assertAlmostEqual([w for w in walls if w.side == "bid" and w.price == 99.0][0].usd, 198_000.0)
        self.assertFalse([w for w in dn.find_walls(book, 100.0, 100_000.0, 1.5) if w.price == 97.0])

    def test_neighbouring_levels_are_one_wall(self):
        levels = [(100.00, 100.0), (100.01, 100.0), (100.02, 100.0), (105.0, 1.0)]    # within 0.03% = one wall
        walls = dn.find_walls(book_of([], levels), 99.0, 20_000.0, 10.0)
        self.assertEqual(len(walls), 1)
        self.assertAlmostEqual(walls[0].usd, 100 * 100.0 + 100.01 * 100 + 100.02 * 100)
        self.assertEqual(walls[0].levels, 3)

    def test_bad_input(self):
        self.assertEqual(dn.find_walls(book_of([(1, 1)], []), 0.0, 1.0, 5.0), [])
        self.assertEqual(dn.find_walls(book_of([(1, 1)], []), 1.0, 0.0, 5.0), [])


class MultipleOfFiveTest(unittest.TestCase):
    def test_price_step(self):
        self.assertAlmostEqual(dn.price_step([1.2785, 1.2786, 1.2788, 1.2790]), 0.0001)
        self.assertAlmostEqual(dn.price_step([100.0, 100.5, 101.0]), 0.5)
        self.assertAlmostEqual(dn.price_step([0.05, 0.10, 0.20]), 0.05)
        self.assertEqual(dn.price_step([1.0]), 0.0)

    def test_is_multiple_of_five(self):
        self.assertTrue(dn.is_multiple_of_five(1.2785, 0.0001))
        self.assertTrue(dn.is_multiple_of_five(1.2790, 0.0001))
        self.assertFalse(dn.is_multiple_of_five(1.2787, 0.0001))
        self.assertTrue(dn.is_multiple_of_five(66965.0, 0.1))
        self.assertFalse(dn.is_multiple_of_five(66965.1, 0.1))
        self.assertTrue(dn.is_multiple_of_five(7.0, 0.0))        # unknown step: no filtering

    def test_find_walls_keeps_only_round_prices(self):
        bids = [(1.2780, 10.0), (1.2781, 10.0), (1.2782, 10.0), (1.2783, 10.0), (1.2784, 10.0),
                (1.2785, 200_000.0), (1.2787, 300_000.0), (1.2790, 150_000.0)]
        book = book_of(bids, [(1.3000, 1.0), (1.3001, 1.0)])
        every = dn.find_walls(book, 1.28, 100_000.0, 5.0)
        five = dn.find_walls(book, 1.28, 100_000.0, 5.0, round_five=True)
        self.assertEqual(sorted(w.price for w in every), [1.2787, 1.279])      # 1.2785 and 1.2787 are one wall
        self.assertEqual(sorted(w.price for w in five), [1.2785, 1.279])


class TrackerTest(unittest.TestCase):
    def wall(self, usd, price=100.0, side="bid"):
        return dn.RawWall(side, price, usd)

    def test_age_counts_from_first_sight_and_survives_small_moves(self):
        t = dn.DensityTracker()
        t.update(1000.0, "okx_f", [self.wall(200_000)])
        t.update(1060.0, "okx_f", [self.wall(200_000, price=100.02)])
        (d,) = t.densities(1060.0, 100.0, 100_000)
        self.assertEqual(d.age_sec, 60.0)
        self.assertEqual(d.exchange, "okx_f")

    def test_min_age_filter(self):
        t = dn.DensityTracker()
        t.update(1000.0, "okx_f", [self.wall(200_000)])
        self.assertEqual(t.densities(1010.0, 100.0, 100_000, min_age_sec=120), [])
        t.update(1060.0, "okx_f", [self.wall(200_000)])
        t.update(1130.0, "okx_f", [self.wall(200_000)])
        self.assertEqual(len(t.densities(1130.0, 100.0, 100_000, min_age_sec=120)), 1)

    def test_below_display_size_is_tracked_but_not_shown(self):
        t = dn.DensityTracker()
        t.update(1000.0, "okx_f", [self.wall(60_000)])
        self.assertEqual(t.densities(1000.0, 100.0, 100_000), [])
        t.update(1030.0, "okx_f", [self.wall(150_000)])
        (d,) = t.densities(1030.0, 100.0, 100_000)
        self.assertEqual(d.age_sec, 30.0)

    def test_pulled_wall_disappears_and_exchanges_are_independent(self):
        t = dn.DensityTracker()
        t.update(1000.0, "okx_f", [self.wall(200_000)])
        t.update(1000.0, "bybit_f", [self.wall(300_000, price=99.0)])
        t.update(1010.0, "okx_f", [])
        self.assertEqual([d.exchange for d in t.densities(1010.0, 100.0, 100_000)], ["bybit_f"])

    def test_futures_and_spot_of_one_exchange_are_separate(self):
        t = dn.DensityTracker()
        t.update(1000.0, "bybit_f", [self.wall(200_000)])
        t.update(1000.0, "bybit_s", [self.wall(250_000)])
        self.assertEqual({d.exchange for d in t.densities(1000.0, 100.0, 100_000)}, {"bybit_f", "bybit_s"})

    def test_long_gap_resets_ages(self):
        t = dn.DensityTracker()
        t.update(1000.0, "okx_f", [self.wall(200_000)])
        t.update(1000.0 + dn.RESET_GAP_SEC + 1, "okx_f", [self.wall(200_000)])
        (d,) = t.densities(1000.0 + dn.RESET_GAP_SEC + 1, 100.0, 100_000)
        self.assertEqual(d.age_sec, 0.0)

    def test_forget_exchange_after_silence(self):
        t = dn.DensityTracker()
        t.update(1000.0, "okx_f", [self.wall(200_000)])
        t.forget_exchange("okx_f", 1050.0)
        self.assertEqual(len(t.densities(1050.0, 100.0, 100_000)), 1)
        t.forget_exchange("okx_f", 1000.0 + dn.FORGET_AFTER_SEC + 1)
        self.assertEqual(t.densities(1000.0 + dn.FORGET_AFTER_SEC + 1, 100.0, 100_000), [])


class FormatTest(unittest.TestCase):
    def test_fmt(self):
        self.assertEqual(dn.fmt_usd(50_000), "50K")
        self.assertEqual(dn.fmt_usd(1_250_000), "1.25M")
        self.assertEqual(dn.fmt_usd(2_000_000), "2M")
        self.assertEqual(dn.fmt_age(45), "45с")
        self.assertEqual(dn.fmt_age(14 * 60), "14м")
        self.assertEqual(dn.fmt_age(3600 + 5 * 60), "1ч05м")

    def test_label_has_exchange_with_market_letter_and_no_percent(self):
        d = dn.Density("okx_s", "ask", 101.0, 250_000, 1.0, 840.0)
        self.assertEqual(dn.density_label(d, ex.exchange_label("okx_s")), "250K $ OKX S · 14м")
        self.assertEqual(ex.exchange_label("kraken_f"), "Kraken F")
        self.assertNotIn("%", dn.density_label(d, "OKX S"))

    def test_settings_rows_give_futures_and_spot_for_each_exchange(self):
        rows = ex.exchange_rows()
        self.assertEqual(len(rows), 13)
        by_name = {name: (f, s) for name, _note, f, s in rows}
        self.assertEqual(by_name["Bybit"], ("bybit_f", "bybit_s"))
        self.assertEqual(by_name["Upbit"], (None, "upbit_s"))
        self.assertEqual(by_name["Coinbase"], (None, "coinbase_s"))
        self.assertEqual(by_name["Binance Alpha"], (None, "alpha_s"))
        self.assertEqual(by_name["Kraken"], ("kraken_f", "kraken_s"))


class VatagaUrlTest(unittest.TestCase):
    def test_exchange_specific_urls(self):
        from binance_surge import vataga
        s = Settings()
        base = f"http://localhost:{s.vataga_port}/api/open/{s.vataga_partner_id}/"
        self.assertEqual(vataga.build_api_url(s, "BTCUSDT"), base + f"binance/{s.vataga_type.upper()}/BTCUSDT")
        self.assertEqual(vataga.build_api_url(s, "BTCUSDT", "bybit", "F"), base + "bybit/F/BTCUSDT")
        self.assertEqual(vataga.build_api_url(s, "BTWUSDT", *vataga.VATAGA_MARKETS["bingx_f"]), base + "bingx/F/BTWUSDT")
        ok, text = vataga.open_symbol("BTCUSDT", s, "unknown_x")
        self.assertFalse(ok)
        self.assertIn("нет этой биржи", text)


class ErosionTimeTest(unittest.TestCase):
    def test_effective_min_is_the_bigger_of_the_setting_and_n_average_candles(self):
        self.assertEqual(dn.effective_min_usd(100_000, 5, 50_000), 250_000)       # 5 x 50K > 100K
        self.assertEqual(dn.effective_min_usd(100_000, 5, 10_000), 100_000)       # 5 x 10K < 100K
        self.assertEqual(dn.effective_min_usd(100_000, 0, 50_000), 100_000)       # 0 = off
        self.assertEqual(dn.effective_min_usd(100_000, 5, None), 100_000)         # volume unknown
        self.assertEqual(dn.effective_min_usd(100_000, 5, 0.0), 100_000)

    def test_average_volume_uses_closed_candles_and_caches(self):
        calls = []
        now = [1000.0]

        def fetch(symbol):
            calls.append(symbol)
            return [Candle(i, i, 1, 1, 1, 1, v, 1) for i, v in enumerate([100.0, 200.0, 300.0, 9999.0])]   # last = still open
        avg = dn.AverageVolume(fetch, clock=lambda: now[0])
        self.assertEqual(avg.get("AAAUSDT"), 200.0)
        self.assertEqual(avg.get("AAAUSDT"), 200.0)
        self.assertEqual(calls, ["AAAUSDT"])
        now[0] += dn.AVERAGE_TTL_SEC + 1
        avg.get("AAAUSDT")
        self.assertEqual(len(calls), 2)

    def test_average_volume_survives_errors(self):
        state = {"fail": False}

        def fetch(symbol):
            if state["fail"]:
                raise RuntimeError("network")
            return [Candle(0, 0, 1, 1, 1, 1, 50.0, 1), Candle(1, 1, 1, 1, 1, 1, 1.0, 1)]
        now = [0.0]
        avg = dn.AverageVolume(fetch, clock=lambda: now[0])
        self.assertEqual(avg.get("X"), 50.0)
        state["fail"] = True
        now[0] += dn.AVERAGE_TTL_SEC + 1
        self.assertEqual(avg.get("X"), 50.0)            # the old value is kept
        self.assertIsNone(dn.AverageVolume(fetch, clock=lambda: 0.0).get("Y"))

    def test_feed_threshold_follows_average_candles(self):
        s = only(Settings(dens_min_usd=100_000, dens_round_five=False, dens_erosion_minutes=5.0), "binance_f")
        bids = [(99.0, 2000.0), (98.0, 4000.0)]                                  # 198K and 392K
        feed = dn.DensityFeed("ABCUSDT", FakeHub({"binance_f": book_of(bids, [])}), lambda: s, lambda: 100.0,
                              clock=lambda: 1000.0, avg_minute=lambda: 50_000.0)  # 5 x 50K = 250K
        result = feed.poll_once()
        self.assertEqual([d.price for d in result.densities], [98.0])
        self.assertEqual(result.threshold_usd, 250_000)
        self.assertIn("Порог плотности 250K $ = 5 мин × средняя минутная свеча 50K $", dn.describe_feed(result))
        s.dens_erosion_minutes = 0.0
        result = feed.poll_once()
        self.assertEqual(len(result.densities), 2)
        self.assertNotIn("свеча", dn.describe_feed(result))

    def test_feed_survives_volume_error(self):
        s = only(Settings(dens_min_usd=100_000, dens_round_five=False), "binance_f")

        def broken():
            raise RuntimeError("no klines")
        feed = dn.DensityFeed("ABCUSDT", FakeHub({"binance_f": book_of([(99.0, 2000.0)], [])}), lambda: s, lambda: 100.0,
                              clock=lambda: 1000.0, avg_minute=broken)
        self.assertEqual(len(feed.poll_once().densities), 1)

    def test_watcher_passes_the_average_volume_per_coin(self):
        s = only(Settings(dens_min_usd=100_000, dens_round_five=False, dens_erosion_minutes=5.0), "bybit_f")
        books = {"AAAUSDT": book_of([(99.0, 4000.0)], []), "BBBUSDT": book_of([(99.0, 4000.0)], [])}      # 396K each

        class Hub:
            def fetch_all(self, ids, symbol):
                return {"bybit_f": books[symbol]}, {}, []
        volumes = {"AAAUSDT": 10_000.0, "BBBUSDT": 100_000.0}                                              # 50K / 500K
        watcher = dn.DensityWatcher(Hub(), lambda: s, lambda: ["AAAUSDT", "BBBUSDT"], clock=lambda: 1000.0,
                                    average_volume=volumes.get)
        watcher.cycle()
        self.assertEqual(len(watcher.found["AAAUSDT"]), 1)
        self.assertEqual(watcher.found["BBBUSDT"], [])


class VatagaProbeTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from binance_surge import vataga
        self.vataga = vataga
        self.tmp = tempfile.TemporaryDirectory()
        patch = mock.patch.object(vataga, "names_path", lambda: Path(self.tmp.name) / "vataga_exchanges.json")
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)
        self.calls = []

    def fake_post(self, accepted):
        class Resp:
            def __init__(self, code):
                self.status_code, self.text = code, ""

        def post(url, timeout=3):
            self.calls.append(url)
            return Resp(200 if url.split("/")[-3] in accepted else 404)
        return post

    def test_other_spelling_is_found_and_remembered(self):
        from unittest import mock
        s = Settings()
        with mock.patch.object(self.vataga.requests, "post", self.fake_post({"BingX"})):
            ok, _ = self.vataga.open_symbol("BTWUSDT", s, "bingx_f")
        self.assertTrue(ok)
        self.assertEqual(self.vataga.load_known_names(), {"bingx": "BingX"})
        self.assertTrue(self.calls[0].endswith("/bingx/F/BTWUSDT"))          # the default spelling is tried first
        self.calls.clear()
        with mock.patch.object(self.vataga.requests, "post", self.fake_post({"BingX"})):
            self.assertTrue(self.vataga.open_symbol("BTWUSDT", s, "bingx_s")[0])
        self.assertEqual(len(self.calls), 1)                                  # the remembered name goes first
        self.assertTrue(self.calls[0].endswith("/BingX/S/BTWUSDT"))

    def test_nothing_works_gives_a_helpful_message(self):
        from unittest import mock
        with mock.patch.object(self.vataga.requests, "post", self.fake_post(set())):
            ok, text = self.vataga.open_symbol("BTWUSDT", Settings(), "bingx_f")
        self.assertFalse(ok)
        self.assertIn("Пробовал имена: bingx", text)
        self.assertIn("vataga_exchanges.json", text)

    def test_other_errors_stop_the_search(self):
        from unittest import mock

        class Resp:
            status_code, text = 500, "boom"
        calls = []
        with mock.patch.object(self.vataga.requests, "post", lambda url, timeout=3: calls.append(url) or Resp()):
            ok, text = self.vataga.open_symbol("BTWUSDT", Settings(), "bybit_f")
        self.assertFalse(ok)
        self.assertEqual(len(calls), 1)
        self.assertIn("HTTP 500", text)

    def test_plain_open_uses_binance(self):
        from unittest import mock
        with mock.patch.object(self.vataga.requests, "post", self.fake_post({"binance"})):
            self.assertTrue(self.vataga.open_symbol("BTCUSDT", Settings())[0])


class MarkerTest(unittest.TestCase):
    def dens(self, side, exchange="bybit_f", usd=250_000.0, price=101.0):
        return dn.Density(exchange, side, price, usd, 1.0, 120.0)

    def test_marker_kind_and_tooltip(self):
        kind, tip = dn.marker_info([self.dens("ask")])
        self.assertEqual(kind, "ask")
        self.assertIn("250K $ Bybit F · 2м", tip)
        self.assertIn("1.00% от цены", tip)
        self.assertEqual(dn.marker_info([self.dens("bid")])[0], "bid")
        self.assertEqual(dn.marker_info([self.dens("bid"), self.dens("ask")])[0], "both")
        many = dn.marker_info([self.dens("ask")] * 11)[1]
        self.assertIn("и ещё 3", many)

    def test_watcher_cycle_marks_only_coins_with_densities(self):
        s = only(Settings(dens_min_usd=100_000, dens_round_five=False), "bybit_f")
        books = {"AAAUSDT": book_of([(99.0, 2000.0)], [(101.0, 1.0)]), "BBBUSDT": book_of([(99.0, 1.0)], [(101.0, 1.0)])}

        class Hub:
            def fetch_all(self, ids, symbol):
                return {"bybit_f": books[symbol]}, {}, []
        now = [1000.0]
        watcher = dn.DensityWatcher(Hub(), lambda: s, lambda: ["AAAUSDT", "BBBUSDT", "CCCUSDT"], clock=lambda: now[0])
        books["CCCUSDT"] = book_of([], [])
        s.dens_marker_max_coins = 2
        watcher.cycle()
        self.assertEqual(sorted(watcher.found), ["AAAUSDT", "BBBUSDT"])        # only the first 2 coins are checked
        self.assertEqual(len(watcher.found["AAAUSDT"]), 1)
        self.assertEqual(watcher.found["BBBUSDT"], [])
        first = watcher.version
        now[0] += 100
        watcher.cycle()
        self.assertEqual(watcher.version, first)                               # nothing changed: no redraw
        books["BBBUSDT"] = book_of([(99.0, 5000.0)], [(101.0, 1.0)])
        watcher.cycle()                                                        # checked <18 s ago: result kept
        self.assertEqual(watcher.version, first)
        now[0] += 100
        watcher.cycle()
        self.assertEqual(watcher.version, first + 1)

    def test_watcher_off_by_setting_or_window(self):
        s = only(Settings(dens_min_usd=1000, dens_round_five=False), "bybit_f")

        class Hub:
            calls = 0

            def fetch_all(self, ids, symbol):
                Hub.calls += 1
                return {"bybit_f": book_of([(99.0, 100.0)], [])}, {}, []
        watcher = dn.DensityWatcher(Hub(), lambda: s, lambda: ["AAAUSDT"], clock=lambda: 1000.0)
        watcher.cycle()
        self.assertEqual(len(watcher.found["AAAUSDT"]), 1)
        watcher.cycle()
        self.assertEqual(Hub.calls, 1)                  # a coin checked a moment ago is not asked again
        s.dens_marker_enabled = False
        watcher.cycle()
        self.assertEqual(watcher.found, {})
        s.dens_marker_enabled, s.window2_enabled = True, False
        watcher.cycle()
        self.assertEqual(watcher.found, {})
        self.assertEqual(Hub.calls, 1)


class FakeHub:
    def __init__(self, books, errors=None, missing=None):
        self.books, self.errors, self.missing = books, errors or {}, missing or []

    def fetch_all(self, ids, symbol):
        return {i: b for i, b in self.books.items() if i in ids}, dict(self.errors), list(self.missing)


def only(settings, *ids):
    for info in ex.EXCHANGES:
        setattr(settings, f"dens_ex_{info.id}", info.id in ids)
    return settings


class FeedTest(unittest.TestCase):
    def make(self, hub, settings, ref=100.0):
        return dn.DensityFeed("ABCUSDT", hub, lambda: settings, lambda: ref, clock=lambda: 1000.0)

    def test_poll_builds_densities_and_status(self):
        s = only(Settings(dens_min_usd=100_000, dens_round_five=False), "binance_f", "okx_f", "gate_f")
        hub = FakeHub({"binance_f": book_of([(99.0, 2000.0)], [(101.0, 5.0)]), "okx_f": book_of([], [(102.0, 1500.0)])},
                      missing=["gate_f"])
        result = self.make(hub, s).poll_once()
        self.assertEqual([(d.exchange, d.side) for d in result.densities], [("binance_f", "bid"), ("okx_f", "ask")])
        text = dn.describe_feed(result)
        self.assertIn("ответили 2 из 3", text)
        self.assertIn("нет монеты: Gate F", text)

    def test_round_five_filter_in_feed_and_exemption_for_converted_prices(self):
        bids = [(1.2780, 1.0), (1.2781, 1.0), (1.2782, 1.0), (1.2785, 200_000.0), (1.2787, 300_000.0)]
        s = only(Settings(dens_min_usd=100_000, dens_round_five=True), "bybit_f")
        feed = dn.DensityFeed("ABCUSDT", FakeHub({"bybit_f": book_of(bids, [])}), lambda: s, lambda: 1.28, clock=lambda: 1000.0)
        self.assertEqual([d.price for d in feed.poll_once().densities], [1.2785])
        s2 = only(Settings(dens_min_usd=100_000, dens_round_five=True), "upbit_s")      # converted prices: no tick filter
        feed = dn.DensityFeed("ABCUSDT", FakeHub({"upbit_s": book_of(bids, [])}), lambda: s2, lambda: 1.28, clock=lambda: 1000.0)
        self.assertEqual([d.price for d in feed.poll_once().densities], [1.2787])      # no tick filter: one cluster

    def test_max_lines_keeps_the_biggest(self):
        s = only(Settings(dens_min_usd=1000, dens_max_lines=2, dens_round_five=False), "binance_f")
        bids = [(99.0, 100.0), (98.0, 300.0), (97.0, 200.0)]
        result = self.make(FakeHub({"binance_f": book_of(bids, [])}), s).poll_once()
        self.assertEqual([d.price for d in result.densities], [98.0, 97.0])

    def test_ref_price_falls_back_to_book_middle(self):
        s = only(Settings(dens_min_usd=1000), "binance_f")
        feed = dn.DensityFeed("ABCUSDT", FakeHub({"binance_f": book_of([(99.0, 100.0)], [(101.0, 100.0)])}),
                              lambda: s, lambda: None, clock=lambda: 1000.0)
        self.assertAlmostEqual(feed.poll_once().ref_price, 100.0)

    def test_errors_are_reported_not_raised(self):
        feed = self.make(FakeHub({}, errors={"okx_f": "нет связи"}), Settings())
        result = feed.poll_once()
        self.assertEqual(result.densities, [])
        self.assertIn("ошибки: OKX F (нет связи)", dn.describe_feed(result))

    def test_waiting_text(self):
        self.assertIn("загрузка", dn.describe_feed(dn.FeedResult()))


class SceneTest(unittest.TestCase):
    def test_extra_prices_widen_the_scale_and_y_of_maps_them(self):
        candles = [Candle(i * 60_000, i * 60_000 + 59_999, 100, 101, 99, 100, 1.0, 1) for i in range(30)]
        plain = build_scene(candles, 100.0, 800, 400)
        wide = build_scene(candles, 100.0, 800, 400, extra_prices=[90.0, 110.0])
        self.assertLess(wide.low, 90.0)
        self.assertGreater(wide.high, 110.0)
        self.assertLess(plain.low, 99.0)
        self.assertLess(wide.y_of(110.0), wide.y_of(90.0))          # higher price = smaller y
        self.assertTrue(plain.low <= 100.0 <= plain.high)


if __name__ == "__main__":
    unittest.main()
