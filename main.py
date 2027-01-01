
import os
import json
import math
import time
import threading
import urllib.request
import urllib.parse
import urllib.error

from datetime import datetime, timezone
from fastapi import FastAPI


VERSION = "4.4.0"

app = FastAPI(
    title="Trade Signal AI",
    version=VERSION,
    description="Multi-strategy market analysis"
)

TWELVE_DATA_API_KEY = os.getenv(
    "TWELVE_DATA_API_KEY", ""
).strip()


# =====================================
# CACHE AND REQUEST CONTROL
# =====================================

CACHE = {}
CACHE_LOCK = threading.RLock()

TWELVE_CACHE_SECONDS = 300
KRAKEN_CACHE_SECONDS = 60
ERROR_CACHE_SECONDS = 30

TWELVE_MIN_REQUEST_INTERVAL = 8
_last_twelve_request = 0.0


def get_cached_candles(symbol, source, fetch_function):
    cache_key = source + ":" + symbol

    with CACHE_LOCK:
        now = time.monotonic()
        cached = CACHE.get(cache_key)

        if cached and now < cached["expires"]:
            if cached.get("error"):
                raise ValueError(cached["error"])

            return cached["candles"], "ohlc"

        try:
            candles = fetch_function()

            if not candles or len(candles) < 55:
                raise ValueError("Not enough candle data")

            ttl = (
                TWELVE_CACHE_SECONDS
                if source == "twelve"
                else KRAKEN_CACHE_SECONDS
            )

            CACHE[cache_key] = {
                "candles": candles,
                "expires": time.monotonic() + ttl,
                "error": None
            }

            return candles, "ohlc"

        except Exception as error:
            message = str(error)

            CACHE[cache_key] = {
                "candles": None,
                "expires": (
                    time.monotonic() + ERROR_CACHE_SECONDS
                ),
                "error": message
            }

            raise ValueError(message)


def wait_for_twelve_data_slot():
    global _last_twelve_request

    with CACHE_LOCK:
        now = time.monotonic()

        wait_seconds = (
            TWELVE_MIN_REQUEST_INTERVAL
            - (now - _last_twelve_request)
        )

        if wait_seconds > 0:
            time.sleep(wait_seconds)

        _last_twelve_request = time.monotonic()


# =====================================
# MARKET SYMBOLS
# =====================================

CRYPTO_SYMBOLS = {
    "BTCUSDT": "XBTUSD",
    "ETHUSDT": "ETHUSD",
    "BNBUSDT": "BNBUSD",
    "SOLUSDT": "SOLUSD",
    "XRPUSDT": "XRPUSD"
}

TWELVE_SYMBOLS = [
    "EUR/USD",
    "GBP/USD",
    "USD/JPY",
    "XAU/USD",
    "XAG/USD"
]

ALL_SYMBOLS = (
    list(CRYPTO_SYMBOLS.keys()) + TWELVE_SYMBOLS
)


# =====================================
# HTTP JSON
# =====================================

def get_json(url, headers=None, timeout=25):
    request = urllib.request.Request(
        url,
        headers=headers or {
            "User-Agent": "TradeSignalAI/4.4"
        }
    )

    try:
        with urllib.request.urlopen(
            request, timeout=timeout
        ) as response:
            return json.loads(
                response.read().decode("utf-8")
            )

    except urllib.error.HTTPError as error:
        body = error.read().decode(
            "utf-8", errors="replace"
        )

        try:
            return json.loads(body)
        except Exception:
            raise ValueError(
                "HTTP " + str(error.code) + ": " + body[:200]
            )


# =====================================
# KRAKEN REAL OHLC
# =====================================

def fetch_crypto_candles(symbol):
    pair = CRYPTO_SYMBOLS[symbol]

    params = urllib.parse.urlencode({
        "pair": pair,
        "interval": 60
    })

    url = (
        "https://api.kraken.com/0/public/OHLC?"
        + params
    )

    data = get_json(url)

    if data.get("error"):
        raise ValueError(str(data["error"]))

    result = data.get("result", {})

    pair_key = next(
        (key for key in result if key != "last"),
        None
    )

    if not pair_key:
        raise ValueError(
            "Kraken returned no OHLC candles"
        )

    candles = []

    for item in result[pair_key]:
        candles.append({
            "time": int(item[0]) * 1000,
            "open": float(item[1]),
            "high": float(item[2]),
            "low": float(item[3]),
            "close": float(item[4]),
            "volume": float(item[6])
        })

    # Exclude the current incomplete candle
    if len(candles) > 1:
        candles = candles[:-1]

    if len(candles) < 55:
        raise ValueError(
            "Not enough Kraken OHLC data"
        )

    return candles


def get_crypto_candles(symbol):
    return get_cached_candles(
        symbol,
        "kraken",
        lambda: fetch_crypto_candles(symbol)
    )


# =====================================
# TWELVE DATA - FOREX AND METALS
# =====================================

def fetch_forex_candles(symbol):
    if not TWELVE_DATA_API_KEY:
        raise ValueError(
            "Twelve Data API key is missing"
        )

    wait_for_twelve_data_slot()

    params = urllib.parse.urlencode({
        "symbol": symbol,
        "interval": "1h",
        "outputsize": 100,
        "apikey": TWELVE_DATA_API_KEY
    })

    url = (
        "https://api.twelvedata.com/time_series?"
        + params
    )

    data = get_json(url)

    if "values" not in data:
        message = data.get(
            "message",
            data.get("code", "Market data unavailable")
        )

        raise ValueError(str(message))

    candles = []

    for item in reversed(data["values"]):
        candles.append({
            "time": item.get("datetime"),
            "open": float(item["open"]),
            "high": float(item["high"]),
            "low": float(item["low"]),
            "close": float(item["close"]),
            "volume": float(
                item.get("volume", 0) or 0
            )
        })

    if len(candles) < 55:
        raise ValueError(
            "Not enough Twelve Data candle data"
        )

    return candles


def get_forex_candles(symbol):
    return get_cached_candles(
        symbol,
        "twelve",
        lambda: fetch_forex_candles(symbol)
    )


def get_candles(symbol):
    if symbol in CRYPTO_SYMBOLS:
        return get_crypto_candles(symbol)

    return get_forex_candles(symbol)


# =====================================
# TECHNICAL INDICATORS
# =====================================

def sma(values, period):
    if len(values) < period:
        return None

    return sum(values[-period:]) / period


def ema(values, period):
    if len(values) < period:
        return None

    multiplier = 2 / (period + 1)
    result = sum(values[:period]) / period

    for value in values[period:]:
        result = (
            value * multiplier
            + result * (1 - multiplier)
        )

    return result


def calculate_rsi(values, period=14):
    if len(values) <= period:
        return None

    gains = []
    losses = []

    for i in range(1, len(values)):
        change = values[i] - values[i - 1]
        gains.append(max(change, 0))
        losses.append(max(-change, 0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):
        avg_gain = (
            avg_gain * (period - 1) + gains[i]
        ) / period

        avg_loss = (
            avg_loss * (period - 1) + losses[i]
        ) / period

    if avg_loss == 0:
        return 100.0

    rs = avg_gain / avg_loss

    return 100 - (100 / (1 + rs))


def calculate_macd(values):
    if len(values) < 35:
        return None, None, None

    macd_values = []

    for i in range(26, len(values) + 1):
        subset = values[:i]

        fast = ema(subset, 12)
        slow = ema(subset, 26)

        if fast is not None and slow is not None:
            macd_values.append(fast - slow)

    if len(macd_values) < 9:
        return None, None, None

    macd_line = macd_values[-1]
    signal_line = ema(macd_values, 9)
    histogram = macd_line - signal_line

    return macd_line, signal_line, histogram


def calculate_bollinger(values, period=20):
    if len(values) < period:
        return None, None, None

    recent = values[-period:]
    middle = sum(recent) / period

    variance = sum(
        (x - middle) ** 2 for x in recent
    ) / period

    deviation = math.sqrt(variance)

    return (
        middle + 2 * deviation,
        middle,
        middle - 2 * deviation
    )


# =====================================
# ATR - TRUE RANGE
# =====================================

def calculate_atr(candles, period=14):
    if len(candles) <= period:
        return None

    ranges = []

    for i in range(1, len(candles)):
        current = candles[i]
        previous = candles[i - 1]

        high = current["high"]
        low = current["low"]
        previous_close = previous["close"]

        true_range = max(
            high - low,
            abs(high - previous_close),
            abs(low - previous_close)
        )

        ranges.append(true_range)

    if len(ranges) < period:
        return None

    return sum(ranges[-period:]) / period


def clamp(value, minimum=0, maximum=100):
    return max(minimum, min(maximum, value))


# =====================================
# MULTI-STRATEGY ANALYSIS
# =====================================

def analyze_symbol(symbol):
    candles, data_type = get_candles(symbol)

    closes = [
        float(candle["close"])
        for candle in candles
    ]

    price = closes[-1]

    sma20 = sma(closes, 20)
    sma50 = sma(closes, 50)
    rsi = calculate_rsi(closes)

    (
        macd_line,
        macd_signal,
        macd_histogram
    ) = calculate_macd(closes)

    (
        upper_band,
        middle_band,
        lower_band
    ) = calculate_bollinger(closes)

    atr = calculate_atr(candles)

    indicators = [
        sma20, sma50, rsi,
        macd_line, macd_signal, macd_histogram,
        upper_band, middle_band, lower_band, atr
    ]

    if any(value is None for value in indicators):
        raise ValueError(
            "Indicator calculation incomplete"
        )

    net_score = 0
    strategies = {}

    # 1. SMA trend
    if sma20 > sma50:
        net_score += 15
        strategies["SMA trend"] = "bullish"
    elif sma20 < sma50:
        net_score -= 15
        strategies["SMA trend"] = "bearish"
    else:
        strategies["SMA trend"] = "neutral"

    # 2. Price position
    if price > sma20:
        net_score += 10
        strategies["Price position"] = "bullish"
    elif price < sma20:
        net_score -= 10
        strategies["Price position"] = "bearish"
    else:
        strategies["Price position"] = "neutral"

    # 3. RSI momentum
    if 55 <= rsi < 70:
        net_score += 10
        strategies["RSI momentum"] = "bullish"
    elif 30 < rsi <= 45:
        net_score -= 10
        strategies["RSI momentum"] = "bearish"
    else:
        strategies["RSI momentum"] = "neutral"

    # 4. MACD confirmation
    if macd_line > 0 and macd_histogram > 0:
        net_score += 10
        strategies["MACD momentum"] = "bullish"
    elif macd_line < 0 and macd_histogram < 0:
        net_score -= 10
        strategies["MACD momentum"] = "bearish"
    else:
        strategies["MACD momentum"] = "neutral"

    # 5. Bollinger Bands
    if price > middle_band:
        net_score += 5
        strategies["Bollinger Bands"] = "bullish"
    elif price < middle_band:
        net_score -= 5
        strategies["Bollinger Bands"] = "bearish"
    else:
        strategies["Bollinger Bands"] = "neutral"

    direction_score = clamp(50 + net_score)

    bullish_votes = sum(
        1 for value in strategies.values()
        if value == "bullish"
    )

    bearish_votes = sum(
        1 for value in strategies.values()
        if value == "bearish"
    )

    neutral_votes = sum(
        1 for value in strategies.values()
        if value == "neutral"
    )

    directional_votes = bullish_votes + bearish_votes

    if directional_votes:
        agreement = (
            max(bullish_votes, bearish_votes)
            / directional_votes
        )

        participation = directional_votes / 5

        quality_score = round(
            agreement * participation * 100, 1
        )
    else:
        quality_score = 0

    if price > sma50:
        trend_filter = "bullish_confirmed"
    elif price < sma50:
        trend_filter = "bearish_confirmed"
    else:
        trend_filter = "not_confirmed"

    signal = "HOLD"
    signal_reason = (
        "لا يوجد توافق كافٍ بين الاستراتيجيات"
    )

    # BUY confirmation
    if (
        bullish_votes >= 4
        and net_score >= 30
        and sma20 > sma50
        and price > sma50
        and rsi < 70
    ):
        signal = "BUY"
        signal_reason = (
            "توافق 4 استراتيجيات أو أكثر "
            "مع تأكيد الاتجاه الصاعد"
        )

    # SELL confirmation
    elif (
        bearish_votes >= 4
        and net_score <= -30
        and sma20 < sma50
        and price < sma50
        and rsi > 30
    ):
        signal = "SELL"
        signal_reason = (
            "توافق 4 استراتيجيات أو أكثر "
            "مع تأكيد الاتجاه الهابط"
        )

    elif bullish_votes >= 4:
        signal_reason = (
            "الاتجاه الصاعد يحتاج إلى تأكيد إضافي"
        )

    elif bearish_votes >= 4:
        signal_reason = (
            "الاتجاه الهابط يحتاج إلى تأكيد إضافي"
        )

    # Risk levels
    stop_loss = None
    take_profit = None

    if atr > 0 and signal == "BUY":
        stop_loss = price - (1.5 * atr)
        take_profit = price + (3 * atr)

    elif atr > 0 and signal == "SELL":
        stop_loss = price + (1.5 * atr)
        take_profit = price - (3 * atr)

    data_quality = {
        "type": data_type,
        "ohlc_available": True,
        "atr_method": "true_range",
        "warning": None
    }

    return {
        "symbol": symbol,
        "status": "analyzed",
        "signal": signal,
        "signal_reason": signal_reason,
        "price": round(price, 8),
        "direction_score": round(direction_score, 1),
        "quality_score": quality_score,

        "strategy_votes": {
            "bullish": bullish_votes,
            "bearish": bearish_votes,
            "neutral": neutral_votes
        },

        "strategies": strategies,
        "trend_filter": trend_filter,

        "indicators": {
            "SMA20": round(sma20, 8),
            "SMA50": round(sma50, 8),
            "RSI14": round(rsi, 2),
            "MACD": round(macd_line, 8),
            "MACD_signal": round(macd_signal, 8),
            "MACD_histogram": round(macd_histogram, 8),
            "Bollinger_upper": round(upper_band, 8),
            "Bollinger_middle": round(middle_band, 8),
            "Bollinger_lower": round(lower_band, 8),
            "ATR14": round(atr, 8)
        },

        "entry": round(price, 8),

        "stop_loss": (
            round(stop_loss, 8)
            if stop_loss is not None else None
        ),

        "take_profit": (
            round(take_profit, 8)
            if take_profit is not None else None
        ),

        "risk_reward_ratio": (
            2.0 if signal in ["BUY", "SELL"] else None
        ),

        "data_quality": data_quality
    }


# =====================================
# API ENDPOINTS
# =====================================

@app.get("/")
def home():
    return {
        "app": "Trade Signal AI",
        "version": VERSION,
        "status": "running"
    }


@app.get("/health")
def health():
    return {
        "status": "healthy",
        "version": VERSION,
        "time": datetime.now(
            timezone.utc
        ).isoformat()
    }


@app.get("/markets")
def markets():
    return {
        "count": len(ALL_SYMBOLS),
        "symbols": ALL_SYMBOLS,
        "crypto": list(CRYPTO_SYMBOLS.keys()),
        "forex_and_metals": TWELVE_SYMBOLS
    }


@app.get("/prices")
def prices():
    results = []

    for symbol in ALL_SYMBOLS:
        try:
            candles, source_type = get_candles(symbol)

            results.append({
                "symbol": symbol,
                "price": round(candles[-1]["close"], 8),
                "status": "available",
                "data_type": source_type
            })

        except Exception as error:
            results.append({
                "symbol": symbol,
                "status": "unavailable",
                "error": str(error)
            })

    available = sum(
        1 for item in results
        if item["status"] == "available"
    )

    return {
        "status": "market_prices",
        "version": VERSION,
        "available_count": available,
        "total_count": len(ALL_SYMBOLS),
        "prices": results
    }


@app.get("/signals")
def signals():
    analyses = []
    errors = []

    for symbol in ALL_SYMBOLS:
        try:
            analyses.append(analyze_symbol(symbol))

        except Exception as error:
            errors.append({
                "symbol": symbol,
                "error": str(error)
            })

    active_signals = [
        item for item in analyses
        if item["signal"] in ["BUY", "SELL"]
    ]

    buy_count = sum(
        1 for item in active_signals
        if item["signal"] == "BUY"
    )

    sell_count = sum(
        1 for item in active_signals
        if item["signal"] == "SELL"
    )

    hold_count = sum(
        1 for item in analyses
        if item["signal"] == "HOLD"
    )

    return {
        "status": "multi_strategy_analysis",
        "version": VERSION,
        "timeframe": "1h",

        "strategies": [
            "SMA trend",
            "Price position",
            "RSI momentum",
            "MACD confirmation",
            "Bollinger Bands",
            "ATR risk management"
        ],

        "analyzed_count": len(analyses),
        "active_signals_count": len(active_signals),
        "buy_count": buy_count,
        "sell_count": sell_count,
        "hold_count": hold_count,

        "signals": active_signals,
        "all_analyses": analyses,
        "errors": errors,

        "notice": (
            "Quality score measures strategy agreement, "
            "not probability of profit. "
            "Signals are analytical and do not execute trades. "
            "Crypto and forex use OHLC candle data."
        )
    }


@app.get("/backtest")
def backtest():
    return {
        "status": "not_ready",
        "version": VERSION,
        "message": (
            "Historical backtesting is not implemented yet."
        )
    }
