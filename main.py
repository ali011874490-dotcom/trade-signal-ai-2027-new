import os
import json
import math
import urllib.request
import urllib.parse
import urllib.error

from datetime import datetime, timezone
from fastapi import FastAPI
from fastapi.responses import JSONResponse


app = FastAPI(
    title="Trade Signal AI",
    version="4.1.0",
    description="Multi-strategy market analysis and trading signals"
)


TWELVE_DATA_API_KEY = os.getenv(
    "TWELVE_DATA_API_KEY", ""
).strip()

COINGECKO_API_KEY = os.getenv(
    "COINGECKO_API_KEY", ""
).strip()


CRYPTO_SYMBOLS = {
    "BTCUSDT": "bitcoin",
    "ETHUSDT": "ethereum",
    "BNBUSDT": "binancecoin",
    "SOLUSDT": "solana",
    "XRPUSDT": "ripple",
}

TWELVE_SYMBOLS = [
    "EUR/USD",
    "GBP/USD",
    "USD/JPY",
    "XAU/USD",
    "XAG/USD",
]

ALL_SYMBOLS = list(CRYPTO_SYMBOLS.keys()) + TWELVE_SYMBOLS


def get_json(url, headers=None, timeout=20):
    request = urllib.request.Request(
        url,
        headers=headers or {
            "User-Agent": "TradeSignalAI/4.1"
        }
    )

    with urllib.request.urlopen(
        request, timeout=timeout
    ) as response:
        return json.loads(response.read().decode("utf-8"))


def cg_headers():
    headers = {
        "User-Agent": "TradeSignalAI/4.1"
    }

    if COINGECKO_API_KEY:
        headers["x-cg-demo-api-key"] = COINGECKO_API_KEY

    return headers


def get_crypto_candles(symbol):
    coin_id = CRYPTO_SYMBOLS[symbol]

    url = (
        "https://api.coingecko.com/api/v3/coins/"
        + coin_id
        + "/market_chart?vs_currency=usd&days=7&interval=hourly"
    )

    data = get_json(url, headers=cg_headers())

    prices = data.get("prices", [])

    candles = []

    for item in prices:
        if len(item) < 2:
            continue

        price = float(item[1])

        if price <= 0:
            continue

        candles.append({
            "time": item[0],
            "open": price,
            "high": price,
            "low": price,
            "close": price,
            "volume": 0
        })

    if len(candles) < 55:
        raise ValueError("Not enough crypto price data")

    return candles


def get_forex_candles(symbol):
    if not TWELVE_DATA_API_KEY:
        raise ValueError("Twelve Data API key is missing")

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
            data.get("status", "Market data unavailable")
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
            "volume": float(item.get("volume", 0) or 0)
        })

    if len(candles) < 55:
        raise ValueError("Not enough candle data")

    return candles


def get_candles(symbol):
    if symbol in CRYPTO_SYMBOLS:
        return get_crypto_candles(symbol), "price_series_proxy"

    return get_forex_candles(symbol), "ohlc"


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

    upper = middle + (2 * deviation)
    lower = middle - (2 * deviation)

    return upper, middle, lower


def calculate_atr(candles, period=14):
    if len(candles) <= period:
        return None

    true_ranges = []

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

        true_ranges.append(true_range)

    if len(true_ranges) < period:
        return None

    return sum(true_ranges[-period:]) / period


def clamp(value, minimum=0, maximum=100):
    return max(minimum, min(maximum, value))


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

    macd_line, macd_signal, macd_histogram = (
        calculate_macd(closes)
    )

    upper_band, middle_band, lower_band = (
        calculate_bollinger(closes)
    )

    atr = calculate_atr(candles)

    if any(value is None for value in [
        sma20,
        sma50,
        rsi,
        macd_line,
        macd_signal,
        macd_histogram,
        upper_band,
        middle_band,
        lower_band,
        atr
    ]):
        raise ValueError("Indicator calculation incomplete")

    # Weighted strategy scoring.
    # Maximum positive or negative score = 50.

    net_score = 0
    strategies = {}

    # 1. SMA trend: weight 15

    if sma20 > sma50:
        trend_score = 15
        strategies["SMA trend"] = "bullish"

    elif sma20 < sma50:
        trend_score = -15
        strategies["SMA trend"] = "bearish"

    else:
        trend_score = 0
        strategies["SMA trend"] = "neutral"

    net_score += trend_score

    # 2. Price position: weight 10

    if price > sma20:
        price_score = 10
        strategies["Price position"] = "bullish"

    elif price < sma20:
        price_score = -10
        strategies["Price position"] = "bearish"

    else:
        price_score = 0
        strategies["Price position"] = "neutral"

    net_score += price_score

    # 3. RSI momentum: weight 10

    if 55 <= rsi < 70:
        rsi_score = 10
        strategies["RSI momentum"] = "bullish"

    elif 30 < rsi <= 45:
        rsi_score = -10
        strategies["RSI momentum"] = "bearish"

    else:
        rsi_score = 0
        strategies["RSI momentum"] = "neutral"

    net_score += rsi_score

    # 4. MACD momentum: weight 10

    if macd_histogram > 0:
        macd_score = 10
        strategies["MACD momentum"] = "bullish"

    elif macd_histogram < 0:
        macd_score = -10
        strategies["MACD momentum"] = "bearish"

    else:
        macd_score = 0
        strategies["MACD momentum"] = "neutral"

    net_score += macd_score

    # 5. Bollinger position: weight 5

    if price > middle_band:
        bollinger_score = 5
        strategies["Bollinger Bands"] = "bullish"

    elif price < middle_band:
        bollinger_score = -5
        strategies["Bollinger Bands"] = "bearish"

    else:
        bollinger_score = 0
        strategies["Bollinger Bands"] = "neutral"

    net_score += bollinger_score

    # Direction and agreement are separate measurements.

    direction_score = clamp(
        50 + net_score
    )

    quality_score = clamp(
        abs(net_score) * 2
    )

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

    # SMA50 price confirmation filter.

    if price > sma50:
        trend_filter = "bullish_confirmed"

    elif price < sma50:
        trend_filter = "bearish_confirmed"

    else:
        trend_filter = "not_confirmed"

    signal = "HOLD"
    signal_reason = "الاستراتيجيات لا تعطي تأكيداً كافياً"

    if (
        direction_score >= 70
        and price > sma50
        and rsi < 70
    ):
        signal = "BUY"
        signal_reason = "توافق صعودي مع تأكيد السعر فوق SMA50"

    elif (
        direction_score <= 30
        and price < sma50
        and rsi > 30
    ):
        signal = "SELL"
        signal_reason = "توافق هبوطي مع تأكيد السعر تحت SMA50"

    elif direction_score >= 70 and price <= sma50:
        signal_reason = "الصعود لم يتأكد بالنسبة إلى SMA50"

    elif direction_score <= 30 and price >= sma50:
        signal_reason = "الهبوط لم يتأكد بالنسبة إلى SMA50"

    elif signal == "HOLD":
        signal_reason = "الاتجاه أو الزخم يحتاج إلى تأكيد إضافي"

    # Risk levels are estimates, not guaranteed execution prices.

    stop_loss = None
    take_profit = None

    if atr > 0 and signal == "BUY":
        stop_loss = price - (1.5 * atr)
        take_profit = price + (3 * atr)

    elif atr > 0 and signal == "SELL":
        stop_loss = price + (1.5 * atr)
        take_profit = price - (3 * atr)

    if data_type == "price_series_proxy":
        data_quality = {
            "type": "price_series_proxy",
            "ohlc_available": False,
            "atr_method": "close_to_close_proxy",
            "warning": (
                "البيانات لا تحتوي على شموع OHLC حقيقية؛ "
                "ATR تقديري مبني على تغيرات الإغلاق"
            )
        }

    else:
        data_quality = {
            "type": "ohlc",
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

        "direction_score": round(
            direction_score, 1
        ),

        "quality_score": round(
            quality_score, 1
        ),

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
            "MACD_histogram": round(
                macd_histogram, 8
            ),
            "Bollinger_upper": round(
                upper_band, 8
            ),
            "Bollinger_middle": round(
                middle_band, 8
            ),
            "Bollinger_lower": round(
                lower_band, 8
            ),
            "ATR14": round(atr, 8)
        },

        "entry": round(price, 8),

        "stop_loss": (
            round(stop_loss, 8)
            if stop_loss is not None
            else None
        ),

        "take_profit": (
            round(take_profit, 8)
            if take_profit is not None
            else None
        ),

        "risk_reward_ratio": (
            2.0 if signal in ["BUY", "SELL"] else None
        ),

        "data_quality": data_quality
    }


@app.get("/")
def home():
    return {
        "app": "Trade Signal AI",
        "version": "4.1.0",
        "status": "running",
        "message": "Market analysis service is online"
    }


@app.get("/health")
def health():
    return {
        "status": "healthy",
        "version": "4.1.0",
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
                "price": round(
                    candles[-1]["close"], 8
                ),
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
        "version": "4.1.0",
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
            result = analyze_symbol(symbol)
            analyses.append(result)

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

    return {
        "status": "multi_strategy_analysis",
        "version": "4.1.0",
        "timeframe": "1h",

        "strategies": [
            "SMA trend",
            "Price position",
            "RSI momentum",
            "MACD momentum",
            "Bollinger Bands",
            "ATR risk management"
        ],

        "analyzed_count": len(analyses),

        "active_signals_count": len(active_signals),

        "buy_count": buy_count,

        "sell_count": sell_count,

        "hold_count": sum(
            1 for item in analyses
            if item["signal"] == "HOLD"
        ),

        "signals": active_signals,

        "all_analyses": analyses,

        "errors": errors,

        "notice": (
            "Quality score measures strategy agreement, "
            "not probability of profit. "
            "Signals are analytical and do not execute trades."
        )
    }


@app.get("/backtest")
def backtest():
    return {
        "status": "not_ready",
        "version": "4.1.0",
        "message": (
            "Historical backtesting is not yet implemented. "
            "Do not interpret signal scores as tested performance."
        )
    }
