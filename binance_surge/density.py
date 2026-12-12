"""Finding big orders ("densities") in order books and following how long they stand.

Pure logic + a small background feed; no tkinter here.

* `find_walls` groups price levels that are closer than CLUSTER_PERCENT to each other and keeps the groups worth at
  least `min_usd`, within `max_distance_percent` of the reference price; optionally only walls on prices that are a
  multiple of 5 price steps.
* A wall must be at least `dens_min_usd` AND at least "erosion time" (default 5 minutes) of average trading: the sum of
  that many average 1-minute candles of the coin (`effective_min_usd`), i.e. it would take about that long to eat it.
* `DensityTracker` remembers every wall between refreshes: when it was first seen (age).
  Public APIs give no order timestamps, so the age counts from the moment this app first saw the wall.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from .exchanges import EXCHANGE_BY_ID, Book, ExchangeHub, enabled_ids, exchange_label

CLUSTER_PERCENT = 0.03        # levels closer than this (% of price) to the first level of a group count as one wall
MATCH_PERCENT = 0.05          # a wall that moved less than this between refreshes is the same wall
TRACK_RATIO = 0.5             # walls down to this share of the minimum size are tracked (so that age survives a dip)
FORGET_AFTER_SEC = 120.0      # no data from the exchange for this long -> its walls are forgotten
RESET_GAP_SEC = 120.0         # nobody refreshed the coin for this long -> the age cannot be trusted any more


@dataclass
class RawWall:
    side: str        # "bid" (buy wall under the price) or "ask" (sell wall above it)
    price: float     # price of the biggest level of the group
    usd: float       # total size of the group in USD
    levels: int = 1


@dataclass
class Density:
    exchange: str
    side: str
    price: float
    usd: float
    distance_percent: float     # how far from the reference price (positive number)
    age_sec: float              # since the app first saw it


def price_step(prices: list[float]) -> float:
    """Price step (tick) of a book: the smallest gap between neighbouring prices, rounded down to 1 / 2 / 5 x 10^k."""
    unique = sorted(set(prices))
    gaps = [b - a for a, b in zip(unique, unique[1:]) if b - a > 0]
    if not gaps:
        return 0.0
    smallest = min(gaps) * 1.02
    exponent = math.floor(math.log10(smallest))
    for mantissa in (5, 2, 1):
        step = mantissa * 10 ** exponent
        if step <= smallest:
            return step
    return 10 ** exponent


def is_multiple_of_five(price: float, step: float) -> bool:
    """True when `price` lies on a multiple of 5 price steps (1.2785 and 1.2790 with step 0.0001, not 1.2787)."""
    if step <= 0:
        return True
    n = price / step
    return abs(n - round(n)) < 0.02 and round(n) % 5 == 0


def find_walls(book: Book, ref_price: float, min_usd: float, max_distance_percent: float,
               round_five: bool = False) -> list[RawWall]:
    """Groups of levels of at least `min_usd`, within `max_distance_percent` of `ref_price`."""
    if ref_price <= 0 or min_usd <= 0:
        return []
    out: list[RawWall] = []
    step = price_step([p for p, _q in book.bids + book.asks]) if round_five else 0.0
    limit = max(0.0, max_distance_percent) / 100.0
    for side, levels in (("bid", book.bids), ("ask", book.asks)):
        near = sorted(lv for lv in levels if ref_price * (1 - limit) <= lv[0] <= ref_price * (1 + limit)
                      and (not round_five or is_multiple_of_five(lv[0], step)))     # only levels on round prices
        group: list[tuple[float, float]] = []

        def flush() -> None:
            if not group:
                return
            total = sum(p * q for p, q in group)
            if total >= min_usd:
                top = max(group, key=lambda lv: lv[0] * lv[1])
                out.append(RawWall(side, top[0], total, len(group)))

        start = None
        for price, qty in near:
            if start is None or price - start > start * CLUSTER_PERCENT / 100.0:
                flush()
                group = [(price, qty)]
                start = price
            else:
                group.append((price, qty))
        flush()
    return out


@dataclass
class _Record:
    exchange: str
    side: str
    price: float
    first_seen: float
    last_seen: float
    usd: float = 0.0


class DensityTracker:
    """Keeps walls between refreshes to know how long each one has been standing."""

    def __init__(self) -> None:
        self._records: list[_Record] = []
        self._last_update = 0.0

    def update(self, now: float, exchange: str, walls: list[RawWall]) -> None:
        """Call once per successful refresh of one exchange (walls = tracking threshold, not the display one)."""
        if self._last_update and now - self._last_update > RESET_GAP_SEC:
            self._records = []
        self._last_update = now
        others = [r for r in self._records if r.exchange != exchange]
        free = [r for r in self._records if r.exchange == exchange]
        kept: list[_Record] = []
        for wall in sorted(walls, key=lambda w: -w.usd):
            best, best_diff = None, None
            for rec in free:
                if rec.side != wall.side:
                    continue
                diff = abs(rec.price - wall.price) / wall.price * 100.0
                if diff <= MATCH_PERCENT and (best_diff is None or diff < best_diff):
                    best, best_diff = rec, diff
            if best is not None:
                free.remove(best)
                best.price, best.last_seen, best.usd = wall.price, now, wall.usd
            else:
                best = _Record(exchange, wall.side, wall.price, now, now, wall.usd)
            kept.append(best)
        self._records = others + kept      # walls that are not in the new data are gone (pulled or eaten)

    def forget_exchange(self, exchange: str, now: float) -> None:
        """No fresh data: keep the walls for a while, then drop them."""
        self._records = [r for r in self._records if r.exchange != exchange or now - r.last_seen <= FORGET_AFTER_SEC]

    def densities(self, now: float, ref_price: float, min_usd: float, min_age_sec: float = 0.0) -> list[Density]:
        out = []
        for rec in self._records:
            if rec.usd < min_usd or now - rec.last_seen > FORGET_AFTER_SEC:
                continue
            age = now - rec.first_seen
            if age < min_age_sec:
                continue
            out.append(Density(
                exchange=rec.exchange, side=rec.side, price=rec.price, usd=rec.usd,
                distance_percent=abs(rec.price - ref_price) / ref_price * 100.0 if ref_price > 0 else 0.0,
                age_sec=age,
            ))
        out.sort(key=lambda d: -d.usd)
        return out


# --------------------------------------------------------------------------- size threshold

AVERAGE_MINUTES = 60        # the average 1-minute volume is taken over this many closed candles
AVERAGE_TTL_SEC = 300       # ... and refreshed this often


def effective_min_usd(min_usd: float, erosion_minutes: float, avg_minute_usd: float | None) -> float:
    """Smallest wall: `min_usd`, or `erosion_minutes` average 1-minute candles of trading if that is more.
    erosion_minutes = 0 or unknown volume: only `min_usd`."""
    if erosion_minutes > 0 and avg_minute_usd and avg_minute_usd > 0:
        return max(min_usd, erosion_minutes * avg_minute_usd)
    return min_usd


class AverageVolume:
    """Average USDT volume of one 1-minute candle of a coin; cached, thread-safe.
    `fetch(symbol)` returns 1-minute candles (oldest first, the last one still open) with `quote_volume`."""

    def __init__(self, fetch: Callable[[str], list], clock: Callable[[], float] = time.time) -> None:
        self.fetch = fetch
        self.clock = clock
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, float | None]] = {}

    def get(self, symbol: str) -> float | None:
        now = self.clock()
        with self._lock:
            hit = self._cache.get(symbol)
        if hit and now - hit[0] < AVERAGE_TTL_SEC:
            return hit[1]
        try:
            closed = list(self.fetch(symbol))[:-1][-AVERAGE_MINUTES:]
            value = sum(c.quote_volume for c in closed) / len(closed) if closed else None
        except Exception:
            value = hit[1] if hit else None            # keep the old value when the request fails
        with self._lock:
            self._cache[symbol] = (now, value)
        return value


# --------------------------------------------------------------------------- formatting

def fmt_usd(value: float) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}M".replace(".00M", "M")
    if value >= 1_000:
        return f"{value / 1_000:.0f}K"
    return f"{value:.0f}"


def fmt_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}с"
    if seconds < 3600:
        return f"{seconds // 60}м"
    return f"{seconds // 3600}ч{(seconds % 3600) // 60:02d}м"


def density_label(d: Density, exchange_label: str) -> str:
    """'250K $ OKX F · 14м' - the text drawn on the chart (exchange_label already ends with F or S)."""
    return f"{fmt_usd(d.usd)} $ {exchange_label} · {fmt_age(d.age_sec)}"


def describe_feed(result: "FeedResult") -> str:
    """One line for the chart: how many exchanges answered, which have no such coin, which failed."""
    if result.waiting:
        return "Плотности: загрузка стаканов..."
    parts = [f"Плотности: ответили {len(result.books)} из {len(result.checked)} бирж"]
    if result.missing:
        parts.append("нет монеты: " + ", ".join(exchange_label(i) for i in result.missing))
    if result.errors:
        parts.append("ошибки: " + "; ".join(f"{exchange_label(i)} ({text})" for i, text in result.errors.items()))
    text = ". ".join(parts) + f". Обновлено {time.strftime('%H:%M:%S', time.localtime(result.at))}"
    if result.threshold_usd > 0:
        if result.avg_minute_usd and result.erosion_minutes > 0 and result.threshold_usd > result.min_usd:
            text += (f". Порог плотности {fmt_usd(result.threshold_usd)} $ = {result.erosion_minutes:g} мин × "
                     f"средняя минутная свеча {fmt_usd(result.avg_minute_usd)} $")
        else:
            text += f". Порог плотности {fmt_usd(result.threshold_usd)} $"
    return text


# --------------------------------------------------------------------------- background feed

@dataclass
class FeedResult:
    at: float = 0.0
    ref_price: float = 0.0
    densities: list = field(default_factory=list)
    books: dict = field(default_factory=dict)        # exchange id -> Book (latest)
    errors: dict = field(default_factory=dict)       # exchange id -> text
    missing: list = field(default_factory=list)      # exchange ids that do not list the coin
    checked: list = field(default_factory=list)      # exchange ids asked
    waiting: bool = True
    threshold_usd: float = 0.0                       # the smallest wall that was shown
    avg_minute_usd: float | None = None              # average 1-minute volume of the coin (None = unknown)
    min_usd: float = 0.0                             # the minimum from Settings
    erosion_minutes: float = 0.0


class DensityFeed:
    """Polls the enabled exchanges for one coin while its chart is open and publishes `result`."""

    def __init__(self, symbol: str, hub: ExchangeHub, load_settings: Callable, ref_price: Callable[[], float | None],
                 tracker: DensityTracker | None = None, clock: Callable[[], float] = time.time,
                 avg_minute: Callable[[], float | None] | None = None) -> None:
        self.symbol = symbol
        self.hub = hub
        self.load_settings = load_settings
        self.ref_price = ref_price
        self.tracker = tracker or DensityTracker()
        self.clock = clock
        self.avg_minute = avg_minute            # average USDT volume of a 1-minute candle of the coin
        self.result = FeedResult()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"density-{self.symbol}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def refresh_now(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:       # the feed must never die silently
                self.result = FeedResult(at=self.clock(), errors={"feed": f"{type(exc).__name__}: {exc}"}, waiting=False)
            settings = self.load_settings()
            self._wake.wait(max(3.0, float(settings.dens_refresh_sec)))
            self._wake.clear()

    def poll_once(self) -> FeedResult:
        s = self.load_settings()
        ids = enabled_ids(s)
        ref = self.ref_price()
        books, errors, missing = self.hub.fetch_all(ids, self.symbol)
        now = self.clock()
        if not ref:     # the chart has no candles yet: use the middle of any book
            mids = [b.mid for b in books.values() if b.mid]
            ref = sorted(mids)[len(mids) // 2] if mids else 0.0
        avg = None
        if self.avg_minute is not None:
            try:
                avg = self.avg_minute()
            except Exception:
                avg = None
        threshold = effective_min_usd(s.dens_min_usd, s.dens_erosion_minutes, avg)
        track_min = threshold * TRACK_RATIO
        for exchange_id in ids:
            if exchange_id in books and ref > 0:
                self.tracker.update(now, exchange_id, find_walls(books[exchange_id], ref, track_min, s.dens_max_distance_percent,
                                                                     round_five=s.dens_round_five and not EXCHANGE_BY_ID[exchange_id].converted))
            else:
                self.tracker.forget_exchange(exchange_id, now)
        dens = self.tracker.densities(now, ref, threshold, min_age_sec=s.dens_min_age_minutes * 60.0) if ref > 0 else []
        if s.dens_max_lines > 0:
            dens = dens[: s.dens_max_lines]
        self.result = FeedResult(at=now, ref_price=ref, densities=dens, books=books, errors=errors,
                                 missing=missing, checked=ids, waiting=False, threshold_usd=threshold,
                                 avg_minute_usd=avg, min_usd=s.dens_min_usd, erosion_minutes=s.dens_erosion_minutes)
        return self.result


# --------------------------------------------------------------------------- window 2 markers

def marker_info(densities: list) -> tuple[str, str]:
    """-> (kind, tooltip) for the dot in window 2. kind: "ask" (only sell walls), "bid" (only buy walls) or "both"."""
    sides = {d.side for d in densities}
    kind = "both" if len(sides) == 2 else ("ask" if "ask" in sides else "bid")
    lines = [f"{'▼ продажа' if d.side == 'ask' else '▲ покупка'}: {density_label(d, exchange_label(d.exchange))}"
             f" · {d.distance_percent:.2f}% от цены" for d in densities[:8]]
    if len(densities) > 8:
        lines.append(f"и ещё {len(densities) - 8}")
    return kind, "\n".join(lines)


class DensityWatcher:
    """Looks for densities of the coins of window 2 in the background, so that they can be marked in the table.

    One coin = one round of requests to every enabled exchange; the coins are checked one after another."""

    def __init__(self, hub: ExchangeHub, load_settings: Callable, get_symbols: Callable[[], list],
                 clock: Callable[[], float] = time.time, average_volume: Callable[[str], float | None] | None = None) -> None:
        self.hub = hub
        self.load_settings = load_settings
        self.get_symbols = get_symbols
        self.clock = clock
        self.average_volume = average_volume
        self.found: dict[str, list] = {}       # symbol -> densities; replaced as a whole, so readers need no lock
        self.version = 0                       # grows when `found` changes
        self._feeds: dict[str, DensityFeed] = {}
        self._polled: dict[str, float] = {}    # symbol -> time of its last check
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def refresh_now(self) -> None:
        """A new coin appeared in window 2: do not wait for the next round."""
        self._wake.set()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="density-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def cycle(self) -> None:
        """One pass over the coins of window 2."""
        s = self.load_settings()
        symbols = list(self.get_symbols())[: max(0, int(s.dens_marker_max_coins))] \
            if (s.dens_marker_enabled and s.window2_enabled) else []
        found: dict[str, list] = {}
        for symbol in symbols:
            if self._stop.is_set():
                return
            now = self.clock()
            if symbol in self.found and now - self._polled.get(symbol, 0.0) < max(5.0, 0.9 * s.dens_marker_refresh_sec):
                found[symbol] = self.found[symbol]         # checked recently: keep the result
                continue
            self._polled[symbol] = now
            feed = self._feeds.get(symbol)
            if feed is None:
                feed = self._feeds[symbol] = DensityFeed(
                    symbol, self.hub, self.load_settings, lambda: None, clock=self.clock,
                    avg_minute=(lambda sym=symbol: self.average_volume(sym)) if self.average_volume else None)
            try:
                found[symbol] = list(feed.poll_once().densities)
            except Exception:       # one bad coin never stops the others
                found[symbol] = []
        for gone in [k for k in self._feeds if k not in symbols]:
            del self._feeds[gone]
            self._polled.pop(gone, None)
        def signature(data: dict) -> dict:
            return {k: [(x.exchange, round(x.price, 10), round(x.usd, -3)) for x in v] for k, v in data.items()}
        if signature(found) != signature(self.found):
            self.version += 1
        self.found = found

    def _run(self) -> None:
        while not self._stop.is_set():
            started = self.clock()
            try:
                self.cycle()
            except Exception:
                pass
            pause = max(5.0, float(self.load_settings().dens_marker_refresh_sec) - (self.clock() - started))
            self._wake.wait(min(pause, 15.0))      # wakes up early for new coins; coins are re-checked by their own timer
            self._wake.clear()
