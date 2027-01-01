
import os
import json
import math
import urllib.request
import urllib.parse
import urllib.error

from fastapi import FastAPI

app = FastAPI(
    title="Trade Signal AI",
    version="3.0.0",
    description="منصة تحليل وإشارات التداول الذكية"
)

TWELVE_DATA_API_KEY = os.getenv(
    "TWELVE_DATA_API_KEY", ""
).strip()

COINGECKO_API_KEY = os.getenv(
    "COINGECKO_API_KEY", ""
).strip()

TWELVE_SYMBOLS = [
    "EUR/USD",
    "GBP/USD",
    "USD/JPY",
    "XAU/USD",
    "XAG/USD"
]

CRYPTO_COINS = {
    "BTCUSDT": "bitcoin",
    "ETHUSDT": "ethereum",
    "BNBUSDT": "binancecoin",
    "SOLUSDT": "solana",
    "XRPUSDT": "ripple"
}


def get_json(url, headers=None):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "TradeSignalAI/3.0",
            **(headers or {})
        }
    )

    try:
        with urllib.request.urlopen(
            request, timeout=25
        ) as response:
            return json.loads(
                response.read().decode("utf-8")
            )

    except urllib.error.HTTPError as error:
        body = error.read().decode(
            "utf-8", errors="replace"
        )
        raise Exception(
            f"HTTP {error.code}: {body[:400]}"
        )


def cg_headers():
    if COINGECKO_API_KEY:
        return {
            "x-cg-demo-api-key": COINGECKO_API_KEY
        }
    return {}


def get_crypto_prices():
    results = []

    if not COINGECKO_API_KEY:
        return [
            {
                "symbol": symbol,
                "price": None,
                "status": "missing_api_key"
            }
            for symbol in CRYPTO_COINS
        ]

    ids = ",".join(CRYPTO_COINS.values())
    params = urllib.parse.urlencode({
        "ids": ids,
        "vs_currencies": "usd"
    })

    try:
        data = get_json(
            "https://api.coingecko.com/api/v3/simple/price?"
            + params,
            cg_headers()
        )

        for symbol, coin_id in CRYPTO_COINS.items():
            value = data.get(coin_id, {}).get("usd")

            results.append({
                "symbol": symbol,
                "price": float(value) if value is not None else None,
                "status": "available" if value is not None else "unavailable",
                "source": "CoinGecko"
            })

    except Exception as error:
        return [
            {
                "symbol": symbol,
                "price": None,
                "status": "unavailable",
                "message": str(error)
            }
            for symbol in CRYPTO_COINS
        ]

    return results


def twelve_data_request(endpoint, symbol, extra=None):
    params = {
        "symbol": symbol,
        "apikey": TWELVE_DATA_API_KEY
    }

    if extra:
        params.update(extra)

    url = (
        f"https://api.twelvedata.com/{endpoint}?"
        + urllib.parse.urlencode(params)
    )

    return get_json(url)


def get_twelve_data_price(symbol):
    if not TWELVE_DATA_API_KEY:
        return {
            "symbol": symbol,
            "price": None,
            "status": "missing_api_key"
        }

    try:
        data = twelve_data_request("price", symbol)

        if "price" in data:
            return {
                "symbol": symbol,
                "price": float(data["price"]),
                "status": "available",
                "source": "Twelve Data"
            }

        return {
            "symbol": symbol,
            "price": None,
            "status": "unavailable",
            "message": data.get("message", "Price unavailable")
        }

    except Exception as error:
        return {
            "symbol": symbol,
            "price": None,
            "status": "unavailable",
            "message": str(error)
        }


def get_candles(symbol):
    """Return chronological closing prices and OHLC candles."""

    if symbol in CRYPTO_COINS:
        coin_id = CRYPTO_COINS[symbol]
        params = urllib.parse.urlencode({
            "vs_currency": "usd",
            "days": "7",
            "interval": "hourly"
        })

        url = (
            f"https://api.coingecko.com/api/v3/coins/"
            f"{coin_id}/market_chart?"
            + params
        )

        data = get_json(url, cg_headers())
        prices = data.get("prices", [])

        candles = [
            {
                "close": float(item[1]),
                "high": float(item[1]),
                "low": float(item[1])
            }
            for item in prices
        ]

        return candles

    if not TWELVE_DATA_API_KEY:
        raise Exception("Twelve Data API key is missing")

    data = twelve_data_request(
        "time_series",
        symbol,
        {
            "interval": "1h",
            "outputsize": "100",
            "format": "JSON"
        }
    )

    values = data.get("values")

    if not values:
        raise Exception(
            data.get("message", "Historical candles unavailable")
        )

    candles = []

    for item in reversed(values):
        candles.append({
            "close": float(item["close"]),
            "high": float(item["high"]),
            "low": float(item["low"])
        })

    return candles


def sma(values, period):
    if len(values) < period:
        return None

    return sum(values[-period:]) / period


def calculate_rsi(values, period=14):
    if len(values) <= period:
        return None

    changes = [
        values[i] - values[i - 1]
        for i in range(1, len(values))
    ]

    recent = changes[-period:]

    gains = [
        change if change > 0 else 0
        for change in recent
    ]

    losses = [
        -change if change < 0 else 0
        for change in recent
    ]

    average_gain = sum(gains) / period
    average_loss = sum(losses) / period

    if average_loss == 0:
        return 100.0 if average_gain > 0 else 50.0

    rs = average_gain / average_loss

    return 100 - (100 / (1 + rs))


def calculate_atr(candles, period=14):
    if len(candles) < period + 1:
        return None

    ranges = []

    for index in range(1, len(candles)):
        current = candles[index]
        previous_close = candles[index - 1]["close"]

        true_range = max(
            current["high"] - current["low"],
            abs(current["high"] - previous_close),
            abs(current["low"] - previous_close)
        )

        ranges.append(true_range)

    recent = ranges[-period:]

    return sum(recent) / len(recent)


def analyze_symbol(symbol):
    try:
        candles = get_candles(symbol)

        if len(candles) < 55:
            raise Exception("Not enough historical candles")

        closes = [item["close"] for item in candles]

        price = closes[-1]
        fast_sma = sma(closes, 20)
        slow_sma = sma(closes, 50)
        rsi = calculate_rsi(closes, 14)
        atr = calculate_atr(candles, 14)

        if (
            fast_sma is None
            or slow_sma is None
            or rsi is None
            or atr is None
            or atr <= 0
        ):
            raise Exception("Indicators could not be calculated")

        score = 50
        reasons = []

        if fast_sma > slow_sma:
            score += 20
            reasons.append("الاتجاه العام صاعد")
        else:
            score -= 20
            reasons.append("الاتجاه العام هابط")

        if price > fast_sma:
            score += 10
            reasons.append("السعر فوق متوسط 20")
        else:
            score -= 10
            reasons.append("السعر تحت متوسط 20")

        if 50 <= rsi <= 65:
            score += 15
            reasons.append("RSI يدعم الصعود")
        elif 35 <= rsi < 50:
            score -= 15
            reasons.append("RSI يميل للضعف")
        elif rsi > 70:
            score -= 10
            reasons.append("السوق قد يكون في تشبع شرائي")
        elif rsi < 30:
            score += 5
            reasons.append("السوق قد يكون في تشبع بيعي")

        score = max(0, min(100, score))

        signal = "HOLD"
        entry = price
        stop_loss = None
        take_profit = None

        if score >= 70 and rsi < 70:
            signal = "BUY"
            stop_loss = price - (1.5 * atr)
            take_profit = price + (3 * atr)

        elif score <= 30 and rsi > 30:
            signal = "SELL"
            stop_loss = price + (1.5 * atr)
            take_profit = price - (3 * atr)

        return {
            "symbol": symbol,
            "status": "analyzed",
            "signal": signal,
            "quality_score": round(score, 1),
            "price": round(price, 8),
            "entry": round(entry, 8),
            "stop_loss": (
                round(stop_loss, 8)
                if stop_loss is not None else None
            ),
            "take_profit": (
                round(take_profit, 8)
                if take_profit is not None else None
            ),
            "indicators": {
                "SMA20": round(fast_sma, 8),
                "SMA50": round(slow_sma, 8),
                "RSI14": round(rsi, 2),
                "ATR14": round(atr, 8)
            },
            "reasons": reasons,
            "timeframe": "1h",
            "source": (
                "CoinGecko"
                if symbol in CRYPTO_COINS
                else "Twelve Data"
            )
        }

    except Exception as error:
        return {
            "symbol": symbol,
            "status": "unavailable",
            "signal": "NO_DATA",
            "message": str(error)
        }


@app.get("/")
def home():
    return {
        "app": "Trade Signal AI",
        "status": "running",
        "version": "3.0.0",
        "message": "Technical analysis engine enabled"
    }


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/markets")
def markets():
    return {
        "markets": [
            "gold",
            "silver",
            "forex",
            "crypto"
        ]
    }


@app.get("/prices")
def prices():
    all_prices = (
        get_crypto_prices()
        + [
            get_twelve_data_price(symbol)
            for symbol in TWELVE_SYMBOLS
        ]
    )

    return {
        "status": "success",
        "prices": all_prices,
        "available_count": sum(
            1 for item in all_prices
            if item.get("status") == "available"
        ),
        "total_count": len(all_prices)
    }


@app.get("/signals")
def signals():
    symbols = (
        list(CRYPTO_COINS.keys())
        + TWELVE_SYMBOLS
    )

    results = [
        analyze_symbol(symbol)
        for symbol in symbols
    ]

    active = [
        item for item in results
        if item.get("signal") in ["BUY", "SELL"]
    ]

    return {
        "status": "technical_analysis",
        "timeframe": "1h",
        "signals": active,
        "all_analyses": results,
        "analyzed_count": sum(
            1 for item in results
            if item.get("status") == "analyzed"
        ),
        "active_signals_count": len(active),
        "message": (
            "Technical analysis only. "
            "Signals are not guaranteed profitable. "
            "No automatic trading is enabled."
        )
    }


@app.get("/backtest")
def backtest():
    return {
        "status": "not_ready",
        "message": (
            "Historical backtesting engine "
            "requires a separate validation module."
        )
    }
