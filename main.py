import os
import json
import math
import time
import threading
import urllib.request
import urllib.parse
import urllib.error
import socket

from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse


VERSION = "6.0.0"

app = FastAPI(
    title="Trade Signal AI",
    version=VERSION,
    description="Multi-strategy analysis and historical backtesting"
)

TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()

# =====================================
# CACHE AND REQUEST CONTROL
# =====================================

CACHE = {}
CACHE_LOCK = threading.RLock()

TWELVE_CACHE_SECONDS = 300
KRAKEN_CACHE_SECONDS = 60
ERROR_CACHE_SECONDS = 15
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
                "expires": time.monotonic() + ERROR_CACHE_SECONDS,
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

ALL_SYMBOLS = list(CRYPTO_SYMBOLS.keys()) + TWELVE_SYMBOLS


# =====================================
# HTTP JSON WITH RETRIES
# =====================================

def get_json(url, headers=None, timeout=30, retries=3):
    request_headers = headers or {
        "User-Agent": "TradeSignalAI/5.0.0",
        "Connection": "close",
        "Accept": "application/json"
    }

    last_error = None

    for attempt in range(retries):
        request = urllib.request.Request(url, headers=request_headers)

        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()
            return json.loads(body.decode("utf-8"))

        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", errors="replace")

            if error.code in (408, 425, 429, 500, 502, 503, 504):
                last_error = ValueError(
                    "Temporary HTTP " + str(error.code) + ": " + body[:200]
                )
            else:
                try:
                    return json.loads(body)
                except Exception:
                    raise ValueError(
                        "HTTP " + str(error.code) + ": " + body[:200]
                    )

        except (
            urllib.error.URLError,
            TimeoutError,
            socket.timeout,
            ConnectionError,
            OSError
        ) as error:
            last_error = error

        except json.JSONDecodeError as error:
            last_error = ValueError("Invalid JSON response: " + str(error))

        if attempt < retries - 1:
            time.sleep(1.0 * (attempt + 1))

    raise ValueError(
        "Data request failed after "
        + str(retries)
        + " attempts: "
        + str(last_error)
    )


# =====================================
# KRAKEN OHLC
# =====================================

def fetch_crypto_candles(symbol):
    pair = CRYPTO_SYMBOLS[symbol]
    params = urllib.parse.urlencode({
        "pair": pair,
        "interval": 60
    })
    url = "https://api.kraken.com/0/public/OHLC?" + params

    data = get_json(url, timeout=30, retries=3)

    if data.get("error"):
        raise ValueError(str(data["error"]))

    result = data.get("result", {})
    pair_key = next((key for key in result if key != "last"), None)

    if not pair_key:
        raise ValueError("Kraken returned no OHLC candles")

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

    # Kraken's final OHLC candle is the current, incomplete candle.
    if len(candles) > 1:
        candles = candles[:-1]

    if len(candles) < 55:
        raise ValueError("Not enough Kraken OHLC data")

    return candles


def get_crypto_candles(symbol):
    return get_cached_candles(
        symbol, "kraken", lambda: fetch_crypto_candles(symbol)
    )


# =====================================
# TWELVE DATA
# =====================================

def fetch_forex_candles(symbol):
    if not TWELVE_DATA_API_KEY:
        raise ValueError("Twelve Data API key is missing")

    wait_for_twelve_data_slot()

    params = urllib.parse.urlencode({
        "symbol": symbol,
        "interval": "1h",
        "outputsize": 300,
        "timezone": "UTC",
        "apikey": TWELVE_DATA_API_KEY
    })

    url = "https://api.twelvedata.com/time_series?" + params
    data = get_json(url, timeout=30, retries=3)

    if "values" not in data:
        message = data.get(
            "message", data.get("code", "Market data unavailable")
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

    # With timezone=UTC, remove the current hour if it has not closed.
    # The timestamp is the candle's opening time.
    if candles:
        latest_time = candles[-1].get("time")
        try:
            candle_time = datetime.fromisoformat(
                str(latest_time).replace("Z", "+00:00")
            )
            if candle_time.tzinfo is None:
                candle_time = candle_time.replace(tzinfo=timezone.utc)
            else:
                candle_time = candle_time.astimezone(timezone.utc)

            current_hour = datetime.now(timezone.utc).replace(
                minute=0, second=0, microsecond=0
            )
            if candle_time >= current_hour:
                candles = candles[:-1]
        except (TypeError, ValueError):
            # If timestamp parsing is unavailable, keep the provider data
            # rather than silently discarding an unknown candle.
            pass

    if len(candles) < 55:
        raise ValueError("Not enough Twelve Data candle data")

    return candles


def get_forex_candles(symbol):
    return get_cached_candles(
        symbol, "twelve", lambda: fetch_forex_candles(symbol)
    )


def get_candles(symbol):
    if symbol in CRYPTO_SYMBOLS:
        return get_crypto_candles(symbol)
    if symbol in TWELVE_SYMBOLS:
        return get_forex_candles(symbol)
    raise ValueError("Unsupported symbol: " + symbol)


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
        result = value * multiplier + result * (1 - multiplier)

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
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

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
    variance = sum((value - middle) ** 2 for value in recent) / period
    deviation = math.sqrt(variance)

    return (
        middle + 2 * deviation,
        middle,
        middle - 2 * deviation
    )


# =====================================
# ATR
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


def calculate_adx(candles, period=14):
    """Calculate a transparent rolling-window ADX and directional indicators."""
    if len(candles) < (period * 2 + 1):
        return None, None, None

    true_ranges = []
    plus_moves = []
    minus_moves = []

    for i in range(1, len(candles)):
        current = candles[i]
        previous = candles[i - 1]
        up_move = float(current["high"]) - float(previous["high"])
        down_move = float(previous["low"]) - float(current["low"])
        plus_moves.append(max(up_move, 0.0) if up_move > down_move else 0.0)
        minus_moves.append(max(down_move, 0.0) if down_move > up_move else 0.0)
        high = float(current["high"])
        low = float(current["low"])
        previous_close = float(previous["close"])
        true_ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))

    dx_values = []
    plus_di = minus_di = None
    for end in range(period, len(true_ranges) + 1):
        start = end - period
        tr_sum = sum(true_ranges[start:end])
        if tr_sum <= 0:
            continue
        plus_di = 100.0 * sum(plus_moves[start:end]) / tr_sum
        minus_di = 100.0 * sum(minus_moves[start:end]) / tr_sum
        denominator = plus_di + minus_di
        dx_values.append(100.0 * abs(plus_di - minus_di) / denominator if denominator else 0.0)

    if len(dx_values) < period or plus_di is None or minus_di is None:
        return None, None, None
    adx_value = sum(dx_values[-period:]) / period
    return adx_value, plus_di, minus_di


def clamp(value, minimum=0, maximum=100):
    return max(minimum, min(maximum, value))


# =====================================
# ANALYSIS ENGINE
# =====================================

def analyze_candles(symbol, candles):
    closes = [float(candle["close"]) for candle in candles]

    price = closes[-1]
    sma20 = sma(closes, 20)
    sma50 = sma(closes, 50)
    sma50_previous = sma(closes[:-1], 50)
    rsi = calculate_rsi(closes)
    macd_line, macd_signal, macd_histogram = calculate_macd(closes)
    upper_band, middle_band, lower_band = calculate_bollinger(closes)
    atr = calculate_atr(candles)

    indicators = [
        sma20, sma50, sma50_previous, rsi, macd_line, macd_signal, macd_histogram,
        upper_band, middle_band, lower_band, atr
    ]
    if any(value is None for value in indicators):
        raise ValueError("Indicator calculation incomplete")

    net_score = 0
    strategies = {}

    if sma20 > sma50:
        net_score += 15
        strategies["SMA trend"] = "bullish"
    elif sma20 < sma50:
        net_score -= 15
        strategies["SMA trend"] = "bearish"
    else:
        strategies["SMA trend"] = "neutral"

    if price > sma20:
        net_score += 10
        strategies["Price position"] = "bullish"
    elif price < sma20:
        net_score -= 10
        strategies["Price position"] = "bearish"
    else:
        strategies["Price position"] = "neutral"

    if 55 <= rsi < 70:
        net_score += 10
        strategies["RSI momentum"] = "bullish"
    elif 30 < rsi <= 45:
        net_score -= 10
        strategies["RSI momentum"] = "bearish"
    else:
        strategies["RSI momentum"] = "neutral"

    if macd_line > 0 and macd_histogram > 0:
        net_score += 10
        strategies["MACD momentum"] = "bullish"
    elif macd_line < 0 and macd_histogram < 0:
        net_score -= 10
        strategies["MACD momentum"] = "bearish"
    else:
        strategies["MACD momentum"] = "neutral"

    if price < lower_band:
        net_score += 5
        strategies["Bollinger Bands"] = "bullish"
    elif price > upper_band:
        net_score -= 5
        strategies["Bollinger Bands"] = "bearish"
    else:
        strategies["Bollinger Bands"] = "neutral"

    direction_score = clamp(50 + net_score)

    bullish_votes = sum(1 for value in strategies.values() if value == "bullish")
    bearish_votes = sum(1 for value in strategies.values() if value == "bearish")
    neutral_votes = sum(1 for value in strategies.values() if value == "neutral")
    directional_votes = bullish_votes + bearish_votes

    if directional_votes:
        agreement = max(bullish_votes, bearish_votes) / directional_votes
        participation = directional_votes / 5
        quality_score = round(agreement * participation * 100, 1)
    else:
        quality_score = 0

    sma50_rising = sma50 > sma50_previous
    sma50_falling = sma50 < sma50_previous

    if price > sma50 and sma50_rising:
        trend_filter = "bullish_confirmed"
    elif price < sma50 and sma50_falling:
        trend_filter = "bearish_confirmed"
    elif price > sma50:
        trend_filter = "price_above_sma50_but_slope_not_rising"
    elif price < sma50:
        trend_filter = "price_below_sma50_but_slope_not_falling"
    else:
        trend_filter = "not_confirmed"

    signal = "HOLD"
    signal_reason = "لا يوجد توافق كافٍ بين الاستراتيجيات"

    if (
        bullish_votes >= 4 and net_score >= 30
        and sma20 > sma50 and price > sma50 and sma50_rising and rsi < 70
    ):
        signal = "BUY"
        signal_reason = "توافق الاستراتيجيات مع ميل SMA50 الصاعد وتأكيد الاتجاه"
    elif (
        bearish_votes >= 4 and net_score <= -30
        and sma20 < sma50 and price < sma50 and sma50_falling and rsi > 30
    ):
        signal = "SELL"
        signal_reason = "توافق الاستراتيجيات مع ميل SMA50 الهابط وتأكيد الاتجاه"
    elif bullish_votes >= 4:
        signal_reason = "الاتجاه الصاعد يحتاج إلى تأكيد ميل SMA50"
    elif bearish_votes >= 4:
        signal_reason = "الاتجاه الهابط يحتاج إلى تأكيد ميل SMA50"

    stop_loss = None
    take_profit = None

    if atr > 0 and signal == "BUY":
        stop_loss = price - (1.5 * atr)
        take_profit = price + (3 * atr)
    elif atr > 0 and signal == "SELL":
        stop_loss = price + (1.5 * atr)
        take_profit = price - (3 * atr)

    adx_value, plus_di, minus_di = calculate_adx(candles, 14)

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
            "SMA50_previous": round(sma50_previous, 8),
            "SMA50_slope_percent": (
                round(((sma50 - sma50_previous) / sma50_previous) * 100, 6)
                if sma50_previous != 0 else None
            ),
            "RSI14": round(rsi, 2),
            "MACD": round(macd_line, 8),
            "MACD_signal": round(macd_signal, 8),
            "MACD_histogram": round(macd_histogram, 8),
            "Bollinger_upper": round(upper_band, 8),
            "Bollinger_middle": round(middle_band, 8),
            "Bollinger_lower": round(lower_band, 8),
            "ATR14": round(atr, 8),
            "ATR_percent": round((atr / price) * 100, 4) if price > 0 else None,
            "ADX14": round(adx_value, 4) if adx_value is not None else None,
            "plus_DI14": round(plus_di, 4) if plus_di is not None else None,
            "minus_DI14": round(minus_di, 4) if minus_di is not None else None,
            "minimum_ADX": None
        },
        "entry": round(price, 8),
        "stop_loss": round(stop_loss, 8) if stop_loss is not None else None,
        "take_profit": round(take_profit, 8) if take_profit is not None else None,
        "risk_reward_ratio": 2.0 if signal in ["BUY", "SELL"] else None,
        "data_quality": {
            "type": "ohlc",
            "ohlc_available": True,
            "atr_method": "true_range",
            "warning": "OHLC candle analysis; not a live tick price."
        }
    }


# =====================================
# TREND-FOLLOWING BREAKOUT STRATEGY
# =====================================

def analyze_trend_candles(symbol, candles, donchian_period=20, min_adx=25.0, min_di_gap=5.0):
    """EMA + ADX directional-strength filter and close-confirmed breakout."""
    if len(candles) < 201 or len(candles) <= donchian_period:
        raise ValueError("Not enough candles for trend-following analysis")

    closes = [float(candle["close"]) for candle in candles]
    price = closes[-1]
    ema50 = ema(closes, 50)
    ema200 = ema(closes, 200)
    ema50_previous = ema(closes[:-1], 50)
    atr = calculate_atr(candles, 14)
    adx_value, plus_di, minus_di = calculate_adx(candles, 14)

    prior_candles = candles[-(donchian_period + 1):-1]
    donchian_high = max(float(candle["high"]) for candle in prior_candles)
    donchian_low = min(float(candle["low"]) for candle in prior_candles)

    if any(value is None for value in (ema50, ema200, ema50_previous, atr)):
        raise ValueError("Trend indicator calculation incomplete")
    if min_adx is not None and any(value is None for value in (adx_value, plus_di, minus_di)):
        raise ValueError("ADX calculation incomplete")

    di_gap = abs(plus_di - minus_di) if plus_di is not None and minus_di is not None else None
    strength_ok = (
        min_adx is None
        or (adx_value >= min_adx and di_gap is not None and di_gap >= min_di_gap)
    )
    bullish_trend = (
        ema50 > ema200 and ema50 > ema50_previous
        and (min_adx is None or (strength_ok and plus_di > minus_di))
    )
    bearish_trend = (
        ema50 < ema200 and ema50 < ema50_previous
        and (min_adx is None or (strength_ok and minus_di > plus_di))
    )

    signal = "HOLD"
    reason = "ADX/DI strength filter not met or no confirmed Donchian breakout" if min_adx is not None and not strength_ok else "No confirmed trend and Donchian breakout"
    if bullish_trend and price > donchian_high:
        signal = "BUY"
        reason = "EMA50 above rising EMA200 trend filter and close above prior Donchian high"
    elif bearish_trend and price < donchian_low:
        signal = "SELL"
        reason = "EMA50 below falling EMA200 trend filter and close below prior Donchian low"

    stop_loss = None
    if atr > 0 and signal == "BUY":
        stop_loss = price - (2.0 * atr)
    elif atr > 0 and signal == "SELL":
        stop_loss = price + (2.0 * atr)

    return {
        "symbol": symbol,
        "status": "analyzed",
        "signal": signal,
        "signal_reason": reason,
        "price": round(price, 8),
        "strategy": "EMA50/EMA200 + ADX25 + minimum 5-point DI separation + Donchian20 close breakout",
        "indicators": {
            "EMA50": round(ema50, 8),
            "EMA200": round(ema200, 8),
            "EMA50_previous": round(ema50_previous, 8),
            "Donchian20_high_previous": round(donchian_high, 8),
            "Donchian20_low_previous": round(donchian_low, 8),
            "ATR14": round(atr, 8),
            "ATR_percent": round((atr / price) * 100, 4) if price > 0 else None,
            "ADX14": round(adx_value, 4) if adx_value is not None else None,
            "plus_DI14": round(plus_di, 4) if plus_di is not None else None,
            "minus_DI14": round(minus_di, 4) if minus_di is not None else None,
            "DI_gap": round(di_gap, 4) if di_gap is not None else None,
            "minimum_ADX": min_adx,
            "minimum_DI_gap": min_di_gap
        },
        "entry": round(price, 8),
        "stop_loss": round(stop_loss, 8) if stop_loss is not None else None,
        "take_profit": None,
        "risk_management": "2 ATR initial stop with trailing stop; no fixed take-profit"
    }


def run_trend_backtest(symbol, candles, max_holding=72, donchian_period=20, min_adx=25.0, min_di_gap=5.0):
    """Backtest with next-open entries and a non-lookahead 2 ATR trailing stop."""
    if len(candles) < 220:
        raise ValueError("Not enough candles for trend backtesting (need at least 220)")

    trades = []
    index = 200

    while index < len(candles) - 1:
        history = candles[:index + 1]
        try:
            analysis = analyze_trend_candles(symbol, history, donchian_period, min_adx, min_di_gap)
        except Exception:
            index += 1
            continue

        signal = analysis["signal"]
        if signal not in ("BUY", "SELL"):
            index += 1
            continue

        entry_index = index + 1
        entry_price = float(candles[entry_index]["open"])
        atr_at_entry = float(analysis["indicators"]["ATR14"])
        if entry_price <= 0 or atr_at_entry <= 0:
            index += 1
            continue

        if signal == "BUY":
            stop_loss = entry_price - 2.0 * atr_at_entry
            extreme = float(candles[entry_index]["high"])
        else:
            stop_loss = entry_price + 2.0 * atr_at_entry
            extreme = float(candles[entry_index]["low"])

        last_index = min(entry_index + max_holding - 1, len(candles) - 1)
        exit_price = None
        exit_reason = "time_limit"
        actual_exit_index = last_index

        for j in range(entry_index, last_index + 1):
            candle = candles[j]
            high = float(candle["high"])
            low = float(candle["low"])

            if signal == "BUY" and low <= stop_loss:
                exit_price = stop_loss
                exit_reason = "trailing_stop" if j > entry_index else "initial_stop"
                actual_exit_index = j
                break
            if signal == "SELL" and high >= stop_loss:
                exit_price = stop_loss
                exit_reason = "trailing_stop" if j > entry_index else "initial_stop"
                actual_exit_index = j
                break

            history_to_close = candles[:j + 1]
            current_atr = calculate_atr(history_to_close, 14)
            if current_atr is not None and current_atr > 0:
                if signal == "BUY":
                    extreme = max(extreme, high)
                    stop_loss = max(stop_loss, extreme - 2.0 * current_atr)
                else:
                    extreme = min(extreme, low)
                    stop_loss = min(stop_loss, extreme + 2.0 * current_atr)

        if exit_price is None:
            exit_price = float(candles[actual_exit_index]["close"])

        if signal == "BUY":
            gross_return = (exit_price - entry_price) / entry_price
        else:
            gross_return = (entry_price - exit_price) / entry_price
        net_return = gross_return - (2 * BACKTEST_FEE_RATE)

        trades.append({
            "symbol": symbol,
            "signal": signal,
            "entry": round(entry_price, 8),
            "exit": round(exit_price, 8),
            "gross_return_percent": round(gross_return * 100, 4),
            "net_return_percent": round(net_return * 100, 4),
            "exit_reason": exit_reason,
            "bars_held": actual_exit_index - entry_index + 1,
            "_gross_return": gross_return,
            "_net_return": net_return
        })
        index = actual_exit_index + 1

    total = len(trades)
    winners = sum(1 for trade in trades if trade["_net_return"] > 0)
    buy_trades = [trade for trade in trades if trade["signal"] == "BUY"]
    sell_trades = [trade for trade in trades if trade["signal"] == "SELL"]

    equity = 1.0
    peak = 1.0
    max_drawdown = 0.0
    for trade in trades:
        equity *= (1 + trade["_net_return"])
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak)

    exit_reasons = {}
    for trade in trades:
        exit_reasons[trade["exit_reason"]] = exit_reasons.get(trade["exit_reason"], 0) + 1

    public_trades = [
        {key: value for key, value in trade.items() if not key.startswith("_")}
        for trade in trades
    ]
    gross_sum = sum(trade["_gross_return"] for trade in trades) * 100
    net_sum = sum(trade["_net_return"] for trade in trades) * 100

    return {
        "symbol": symbol,
        "status": "completed",
        "strategy": "trend_following_adx_breakout" if min_adx is not None else "trend_following_breakout",
        "timeframe": "1h",
        "candles_used": len(candles),
        "trades_count": total,
        "winning_trades": winners,
        "losing_trades": total - winners,
        "win_rate_percent": round(winners / total * 100, 2) if total else 0,
        "total_return_percent": round((equity - 1) * 100, 4),
        "average_trade_return_percent": round(sum(t["_net_return"] for t in trades) / total * 100, 4) if total else 0,
        "max_drawdown_percent": round(max_drawdown * 100, 4),
        "drawdown_method": "Closed-trade compounded equity; intratrade drawdown is not included.",
        "buy_trades": len(buy_trades),
        "sell_trades": len(sell_trades),
        "buy_performance": summarize_trade_group(buy_trades),
        "sell_performance": summarize_trade_group(sell_trades),
        "overall_trade_statistics": summarize_trade_group(trades),
        "gross_return_sum_percent": round(gross_sum, 4),
        "net_return_sum_percent": round(net_sum, 4),
        "estimated_total_fees_percent": round(total * 2 * BACKTEST_FEE_RATE * 100, 4),
        "exit_reasons": exit_reasons,
        "fee_per_side_percent": BACKTEST_FEE_RATE * 100,
        "max_holding_candles": max_holding,
        "donchian_period": donchian_period,
        "initial_stop_atr_multiple": 2.0,
        "trailing_stop_atr_multiple": 2.0,
        "minimum_adx": min_adx,
        "minimum_di_gap": min_di_gap if min_adx is not None else None,
        "trades": public_trades
    }


def analyze_symbol(symbol):
    candles, data_type = get_candles(symbol)
    return analyze_candles(symbol, candles)


# =====================================
# HISTORICAL BACKTEST ENGINE
# =====================================

BACKTEST_FEE_RATE = 0.0005
DEFAULT_MAX_HOLDING = 24


def summarize_trade_group(trades):
    count = len(trades)
    wins = [trade for trade in trades if trade["_net_return"] > 0]
    losses = [trade for trade in trades if trade["_net_return"] <= 0]

    gross_profit = sum(trade["_net_return"] for trade in wins)
    gross_loss = abs(sum(trade["_net_return"] for trade in losses))

    if gross_loss > 0:
        profit_factor = round(gross_profit / gross_loss, 4)
    elif gross_profit == 0:
        profit_factor = None
    else:
        profit_factor = "infinite"

    return {
        "trades": count,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_percent": round(len(wins) / count * 100, 2) if count else 0,
        "net_return_sum_percent": round(
            sum(trade["_net_return"] for trade in trades) * 100, 4
        ),
        "average_net_return_percent": round(
            sum(trade["_net_return"] for trade in trades) / count * 100, 4
        ) if count else 0,
        "average_win_percent": round(
            sum(trade["_net_return"] for trade in wins) / len(wins) * 100, 4
        ) if wins else 0,
        "average_loss_percent": round(
            sum(trade["_net_return"] for trade in losses) / len(losses) * 100, 4
        ) if losses else 0,
        "profit_factor": profit_factor
    }


def run_backtest(symbol, candles, max_holding=24):
    if len(candles) < 60:
        raise ValueError("Not enough candles for backtesting")

    trades = []
    index = 55

    while index < len(candles) - 1:
        history = candles[:index + 1]

        try:
            analysis = analyze_candles(symbol, history)
        except Exception:
            index += 1
            continue

        signal = analysis["signal"]
        if signal not in ["BUY", "SELL"]:
            index += 1
            continue

        entry_index = index + 1
        entry_candle = candles[entry_index]
        entry_price = float(entry_candle["open"])
        atr = float(analysis["indicators"]["ATR14"])

        if atr <= 0 or entry_price <= 0:
            index += 1
            continue

        if signal == "BUY":
            stop_loss = entry_price - (1.5 * atr)
            take_profit = entry_price + (3 * atr)
        else:
            stop_loss = entry_price + (1.5 * atr)
            take_profit = entry_price - (3 * atr)

        exit_index = min(
            entry_index + max_holding - 1,
            len(candles) - 1
        )
        exit_price = None
        exit_reason = "time_limit"
        actual_exit_index = exit_index

        for j in range(entry_index, exit_index + 1):
            candle = candles[j]
            high = float(candle["high"])
            low = float(candle["low"])

            if signal == "BUY":
                stop_hit = low <= stop_loss
                target_hit = high >= take_profit
                if stop_hit:
                    exit_price = stop_loss
                    exit_reason = "stop_loss"
                    actual_exit_index = j
                    break
                if target_hit:
                    exit_price = take_profit
                    exit_reason = "take_profit"
                    actual_exit_index = j
                    break
            else:
                stop_hit = high >= stop_loss
                target_hit = low <= take_profit
                if stop_hit:
                    exit_price = stop_loss
                    exit_reason = "stop_loss"
                    actual_exit_index = j
                    break
                if target_hit:
                    exit_price = take_profit
                    exit_reason = "take_profit"
                    actual_exit_index = j
                    break

        if exit_price is None:
            exit_price = float(candles[actual_exit_index]["close"])

        if signal == "BUY":
            gross_return = (exit_price - entry_price) / entry_price
        else:
            gross_return = (entry_price - exit_price) / entry_price

        net_return = gross_return - (2 * BACKTEST_FEE_RATE)

        trades.append({
            "symbol": symbol,
            "signal": signal,
            "entry": round(entry_price, 8),
            "exit": round(exit_price, 8),
            "gross_return_percent": round(gross_return * 100, 4),
            "net_return_percent": round(net_return * 100, 4),
            "exit_reason": exit_reason,
            "bars_held": actual_exit_index - entry_index + 1,
            "_gross_return": gross_return,
            "_net_return": net_return
        })

        index = actual_exit_index + 1

    total = len(trades)
    winners = sum(1 for trade in trades if trade["_net_return"] > 0)
    losers = total - winners

    buy_trades = [trade for trade in trades if trade["signal"] == "BUY"]
    sell_trades = [trade for trade in trades if trade["signal"] == "SELL"]

    equity = 1.0
    peak = 1.0
    max_drawdown = 0.0

    for trade in trades:
        equity *= (1 + trade["_net_return"])
        peak = max(peak, equity)
        if peak > 0:
            drawdown = (peak - equity) / peak
            max_drawdown = max(max_drawdown, drawdown)

    total_return = (equity - 1) * 100
    average_return = (
        sum(trade["_net_return"] for trade in trades) / total * 100
        if total else 0
    )
    win_rate = winners / total * 100 if total else 0

    exit_reasons = {}
    for trade in trades:
        reason = trade["exit_reason"]
        exit_reasons[reason] = exit_reasons.get(reason, 0) + 1

    gross_return_sum = sum(trade["_gross_return"] for trade in trades) * 100
    net_return_sum = sum(trade["_net_return"] for trade in trades) * 100

    public_trades = []
    for trade in trades:
        public_trades.append({
            key: value for key, value in trade.items()
            if not key.startswith("_")
        })

    return {
        "symbol": symbol,
        "status": "completed",
        "timeframe": "1h",
        "candles_used": len(candles),
        "trades_count": total,
        "winning_trades": winners,
        "losing_trades": losers,
        "win_rate_percent": round(win_rate, 2),
        "total_return_percent": round(total_return, 4),
        "average_trade_return_percent": round(average_return, 4),
        "max_drawdown_percent": round(max_drawdown * 100, 4),
        "drawdown_method": "Closed-trade compounded equity; intratrade drawdown is not included.",
        "buy_trades": len(buy_trades),
        "sell_trades": len(sell_trades),
        "buy_performance": summarize_trade_group(buy_trades),
        "sell_performance": summarize_trade_group(sell_trades),
        "overall_trade_statistics": summarize_trade_group(trades),
        "gross_return_sum_percent": round(gross_return_sum, 4),
        "net_return_sum_percent": round(net_return_sum, 4),
        "estimated_total_fees_percent": round(
            total * 2 * BACKTEST_FEE_RATE * 100, 4
        ),
        "exit_reasons": exit_reasons,
        "fee_per_side_percent": BACKTEST_FEE_RATE * 100,
        "max_holding_candles": max_holding,
        "trades": public_trades
    }


# =====================================
# API ENDPOINTS
# =====================================

DASHBOARD_HTML = r"""<!doctype html>
DASHBOARD_HTML = r"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#08111f">
<link rel="manifest" href="/manifest.json">
<title>Trade Signal AI</title>
<style>
:root{color-scheme:dark;--bg:#08111f;--panel:#101d30;--panel2:#14243a;--line:#263951;--muted:#91a4bb;--text:#edf4ff;--cyan:#42c7d9;--green:#29c58a;--red:#ff6878;--gold:#e7b85c}
*{box-sizing:border-box}
body{margin:0;background:radial-gradient(ellipse at top,#142943 0,#08111f 52%);color:var(--text);font-family:system-ui,-apple-system,"Segoe UI",sans-serif;min-height:100vh}
.wrap{width:min(1120px,100%);margin:auto;padding:18px 14px 36px}
header{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:18px}
.brand{display:flex;align-items:center;gap:11px}
.logo{width:44px;height:44px;border-radius:14px;background:linear-gradient(135deg,#1a8da5,#2452a2);display:grid;place-items:center;font-size:23px;box-shadow:0 8px 25px #0005}
h1{font-size:18px;margin:0;font-weight:800;letter-spacing:.2px}
.sub{font-size:12px;color:var(--muted);margin-top:4px}
.actions{display:flex;align-items:center;gap:8px}
button,.filter{border:1px solid var(--line);background:#13243a;color:var(--text);border-radius:11px;padding:9px 12px;font:inherit;font-size:13px;cursor:pointer}
button.primary{background:#176b83;border-color:#278da5}
button:disabled{opacity:.55;cursor:wait}
.market-strip{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:9px;margin:14px 0}
.market{background:#0e1b2c;border:1px solid var(--line);border-radius:13px;padding:11px;min-width:0}
.market .name{font-size:11px;color:var(--muted)}
.market .value{font-size:15px;font-weight:750;margin-top:5px;overflow-wrap:anywhere}
.market .hint{font-size:10px;color:var(--muted);margin-top:4px}
.stats{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:14px 0 20px}
.stat{background:linear-gradient(145deg,#13243a,#0d1929);border:1px solid var(--line);border-radius:15px;padding:14px}
.stat .label{color:var(--muted);font-size:12px}
.stat .num{font-size:27px;font-weight:800;margin-top:5px}
.stat.buy .num{color:var(--green)}.stat.sell .num{color:var(--red)}.stat.hold .num{color:var(--gold)}
.section-head{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin:18px 0 12px}
.section-head h2{font-size:16px;margin:0}
.filters{display:flex;gap:7px;overflow:auto;padding:2px 0 8px}
.filter{white-space:nowrap;padding:7px 11px;font-size:12px}
.filter.active{background:#1c536d;border-color:#328ca4;color:#fff}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:11px}
.signal{background:linear-gradient(145deg,#13243a,#0d1929);border:1px solid var(--line);border-radius:16px;padding:14px;min-width:0}
.signal-top{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.symbol{font-size:15px;font-weight:800;direction:ltr;text-align:right}
.market-type{font-size:10px;color:var(--muted);margin-top:4px}
.pill{font-size:11px;font-weight:800;border-radius:20px;padding:6px 10px;white-space:nowrap}
.pill.BUY{background:#123e35;color:#62e5b1}.pill.SELL{background:#49232e;color:#ff9aa5}.pill.HOLD{background:#493b20;color:#f2ce78}
.price{font-size:22px;font-weight:800;margin:15px 0 12px;direction:ltr;text-align:right;overflow-wrap:anywhere}
.details{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
.detail{background:#0a1625;border:1px solid #1d3047;border-radius:10px;padding:9px}
.detail .k{font-size:10px;color:var(--muted)}
.detail .v{font-size:13px;font-weight:700;margin-top:4px;direction:ltr;text-align:right;overflow-wrap:anywhere}
.reason{font-size:12px;line-height:1.7;color:#b7c7d9;margin-top:11px;padding-top:10px;border-top:1px solid #24364c}
.empty,.loading,.error{background:#101d30;border:1px dashed #344a63;border-radius:14px;padding:22px;text-align:center;color:var(--muted);font-size:13px;grid-column:1/-1}
footer{font-size:11px;line-height:1.7;color:#8094ab;text-align:center;margin-top:24px}
.ltr{direction:ltr;unicode-bidi:plaintext}
@media(max-width:620px){.wrap{padding:14px 11px 28px}.market-strip{grid-template-columns:repeat(2,minmax(0,1fr))}.grid{grid-template-columns:1fr}.stats{gap:7px}.stat{padding:11px}.stat .num{font-size:23px}.actions button{padding:8px 10px}}
</style>
</head>
<body>
<div class="wrap">
<header>
 <div class="brand"><div class="logo">↗</div><div><h1>Trade Signal AI</h1><div class="sub" id="version">الإصدار 6.0.0 · تحليل الأسواق</div></div></div>
 <div class="actions"><button id="langBtn" type="button">English</button><button class="primary" id="refreshBtn" type="button" onclick="loadAll()">تحديث البيانات</button></div>
</header>
<section class="market-strip" id="marketStrip">
 <div class="market"><div class="name">BTC / USD</div><div class="value">—</div><div class="hint">...</div></div>
 <div class="market"><div class="name">ETH / USD</div><div class="value">—</div><div class="hint">...</div></div>
 <div class="market"><div class="name">EUR / USD</div><div class="value">—</div><div class="hint">...</div></div>
 <div class="market"><div class="name">XAU / USD</div><div class="value">—</div><div class="hint">...</div></div>
</section>
<section class="stats">
 <div class="stat buy"><div class="label" id="buyLabel">شراء</div><div class="num" id="buyCount">—</div></div>
 <div class="stat sell"><div class="label" id="sellLabel">بيع</div><div class="num" id="sellCount">—</div></div>
 <div class="stat hold"><div class="label" id="holdLabel">انتظار</div><div class="num" id="holdCount">—</div></div>
</section>
<div class="section-head"><h2 id="signalsTitle">تحليلات الأسواق</h2><span class="sub" id="updatedAt">—</span></div>
<nav class="filters" aria-label="Market filters">
 <button class="filter active" data-filter="all">الكل</button>
 <button class="filter" data-filter="crypto">العملات الرقمية</button>
 <button class="filter" data-filter="forex">الفوركس</button>
 <button class="filter" data-filter="metals">المعادن</button>
</nav>
<section class="grid" id="signalsBox"><div class="loading" id="loadingText">جارٍ تحميل الإشارات...</div></section>
<footer id="disclaimer">تنبيه: هذه الإشارات تحليلية وتعليمية فقط، ولا تضمن الأرباح ولا تنفذ صفقات تلقائياً. بيانات الأسعار قد تكون مبنية على شموع OHLC وليست أسعاراً لحظية لكل حركة.</footer>
</div>
<script>
const $=id=>document.getElementById(id);
let language='ar',currentFilter='all',allRows=[],priceRows=[];
const words={
 ar:{buy:'شراء',sell:'بيع',hold:'انتظار',all:'الكل',crypto:'العملات الرقمية',forex:'الفوركس',metals:'المعادن',title:'تحليلات الأسواق',loading:'جارٍ تحميل الإشارات...',empty:'لا توجد بيانات متاحة لهذا التصنيف حالياً.',failed:'تعذر تحميل البيانات. اضغط تحديث للمحاولة مرة أخرى.',entry:'سعر الدخول',stop:'وقف الخسارة',adx:'قوة الاتجاه ADX',reason:'سبب الإشارة',updated:'آخر تحديث',available:'متاح',unavailable:'غير متاح',price:'السعر',disclaimer:'تنبيه: هذه الإشارات تحليلية وتعليمية فقط، ولا تضمن الأرباح ولا تنفذ صفقات تلقائياً. بيانات الأسعار قد تكون مبنية على شموع OHLC وليست أسعاراً لحظية لكل حركة.',refresh:'تحديث البيانات',version:'الإصدار'},
 en:{buy:'Buy',sell:'Sell',hold:'Hold',all:'All',crypto:'Crypto',forex:'Forex',metals:'Metals',title:'Market analysis',loading:'Loading signals...',empty:'No data available for this filter right now.',failed:'Could not load data. Tap refresh to try again.',entry:'Entry',stop:'Stop loss',adx:'Trend strength ADX',reason:'Signal reason',updated:'Last update',available:'Available',unavailable:'Unavailable',price:'Price',disclaimer:'Notice: Signals are analytical and educational only. They do not guarantee profits or execute trades automatically. Prices may be based on OHLC candles, not tick-by-tick live quotes.',refresh:'Refresh data',version:'Version'}
};
function t(k){return words[language][k]||k}
function marketType(s){s=String(s||'').toUpperCase();if(s.includes('XAU')||s.includes('XAG')||s.includes('GOLD')||s.includes('SILVER'))return 'metals';if(['BTCUSDT','ETHUSDT','BNBUSDT','SOLUSDT','XRPUSDT','BTC/USD','ETH/USD'].includes(s)||s.endsWith('USDT'))return 'crypto';return 'forex'}
function fmt(v){if(v===null||v===undefined||v==='')return '—';let n=Number(v);return Number.isFinite(n)?n.toLocaleString(language==='ar'?'en-US':'en-US',{maximumFractionDigits:8}):String(v)}
function translatedReason(reason){
 if(!reason)return '—';
 if(language==='en')return reason;
 const map={
  'EMA50 above rising EMA200 trend filter and close above prior Donchian high':'اتجاه صاعد: متوسط EMA50 أعلى من EMA200 الصاعد والسعر تجاوز أعلى نطاق Donchian السابق',
  'EMA50 below falling EMA200 trend filter and close below prior Donchian low':'اتجاه هابط: متوسط EMA50 أسفل EMA200 الهابط والسعر كسر أدنى نطاق Donchian السابق',
  'ADX below minimum trend strength':'قوة الاتجاه ADX أقل من الحد المطلوب',
  'Insufficient candle data':'بيانات الشموع غير كافية',
  'No clear trend-following setup':'لا توجد فرصة اتجاه واضحة حالياً'
 };
 return map[reason]||reason;
}
function renderMarkets(){
 const chosen=['BTCUSDT','ETHUSDT','EUR/USD','XAU/USD'];
 const labels={'BTCUSDT':'BTC / USD','ETHUSDT':'ETH / USD','EUR/USD':'EUR / USD','XAU/USD':'XAU / USD'};
 $('marketStrip').innerHTML=chosen.map(s=>{
  const x=priceRows.find(p=>p.symbol===s);
  const ok=x&&x.status==='available';
  return `<div class="market"><div class="name">${labels[s]}</div><div class="value">${ok?fmt(x.price):'—'}</div><div class="hint">${ok?t('available'):t('unavailable')}</div></div>`;
 }).join('');
}
function renderSignals(){
 const box=$('signalsBox');
 const rows=allRows.filter(x=>currentFilter==='all'||marketType(x.symbol)===currentFilter);
 if(!rows.length){box.innerHTML='<div class="empty">'+t('empty')+'</div>';return}
 box.innerHTML=rows.map(x=>{
  const sig=String(x.signal||'HOLD').toUpperCase();
  const cls=['BUY','SELL','HOLD'].includes(sig)?sig:'HOLD';
  const ind=x.indicators||{};
  return `<article class="signal">
   <div class="signal-top"><div><div class="symbol">${x.symbol||'—'}</div><div class="market-type">${t(marketType(x.symbol))}</div></div><span class="pill ${cls}">${t(cls.toLowerCase())}</span></div>
   <div class="price">${fmt(x.price)}</div>
   <div class="details">
    <div class="detail"><div class="k">${t('entry')}</div><div class="v">${fmt(x.entry)}</div></div>
    <div class="detail"><div class="k">${t('stop')}</div><div class="v">${fmt(x.stop_loss)}</div></div>
    <div class="detail"><div class="k">${t('adx')}</div><div class="v">${fmt(ind.ADX14)}</div></div>
    <div class="detail"><div class="k">${t('reason')}</div><div class="v">${cls}</div></div>
   </div>
   <div class="reason">${translatedReason(x.signal_reason)}</div>
  </article>`;
 }).join('');
}
function updateLanguage(){
 document.documentElement.lang=language;document.documentElement.dir=language==='ar'?'rtl':'ltr';
 $('langBtn').textContent=language==='ar'?'English':'العربية';
 $('buyLabel').textContent=t('buy');$('sellLabel').textContent=t('sell');$('holdLabel').textContent=t('hold');
 $('signalsTitle').textContent=t('title');$('disclaimer').textContent=t('disclaimer');$('refreshBtn').textContent=t('refresh');
 document.querySelectorAll('.filter').forEach(b=>{b.textContent=t(b.dataset.filter);b.classList.toggle('active',b.dataset.filter===currentFilter)});
 renderMarkets();renderSignals();
}
async function loadAll(){
 const btn=$('refreshBtn');btn.disabled=true;
 $('signalsBox').innerHTML='<div class="loading">'+t('loading')+'</div>';
 try{
  const results=await Promise.allSettled([fetch('/signals',{cache:'no-store'}),fetch('/prices',{cache:'no-store'})]);
  if(results[0].status==='fulfilled'&&results[0].value.ok){
   const data=await results[0].value.json();
   allRows=Array.isArray(data.all_analyses)?data.all_analyses:[];
   $('buyCount').textContent=data.buy_count??0;$('sellCount').textContent=data.sell_count??0;$('holdCount').textContent=data.hold_count??0;
   if(data.version)$('version').textContent='Trade Signal AI · '+t('version')+' '+data.version;
  }else{throw new Error('signals')}
  if(results[1].status==='fulfilled'&&results[1].value.ok){
   const p=await results[1].value.json();priceRows=Array.isArray(p.prices)?p.prices:[];
  }else{priceRows=[]}
  $('updatedAt').textContent=t('updated')+': '+new Date().toLocaleTimeString();
  renderMarkets();renderSignals();
 }catch(e){
  $('signalsBox').innerHTML='<div class="error">'+t('failed')+'</div>';
 }finally{btn.disabled=false}
}
document.querySelectorAll('.filter').forEach(b=>b.addEventListener('click',()=>{currentFilter=b.dataset.filter;updateLanguage()}));
$('langBtn').addEventListener('click',()=>{language=language==='ar'?'en':'ar';updateLanguage()});
updateLanguage();loadAll();
</script>
</body>
</html>"""


@app.get("/manifest.json")
def manifest():
    return {
        "id": "/",
        "name": "Trade Signal AI",
        "short_name": "Trade Signal AI",
        "description": "Market analysis and trading signals for crypto, forex, and gold. Analytical signals only; no automatic trades.",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "any",
        "dir": "ltr",
        "background_color": "#ffffff",
        "theme_color": "#101827"
    }


@app.get("/", response_class=HTMLResponse)
def home():
    return HTMLResponse(content=DASHBOARD_HTML)


@app.get("/health")
def health():
    return {
        "status": "healthy",
        "version": VERSION,
        "time": datetime.now(timezone.utc).isoformat()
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

    available = sum(1 for item in results if item["status"] == "available")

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
            candles, _ = get_candles(symbol)
            analyses.append(analyze_trend_candles(symbol, candles))
        except Exception as error:
            errors.append({
                "symbol": symbol,
                "error": str(error)
            })

    active_signals = [
        item for item in analyses
        if item["signal"] in ["BUY", "SELL"]
    ]

    buy_count = sum(1 for item in active_signals if item["signal"] == "BUY")
    sell_count = sum(1 for item in active_signals if item["signal"] == "SELL")
    hold_count = sum(1 for item in analyses if item["signal"] == "HOLD")

    return {
        "status": "trend_following_adx_breakout_analysis",
        "version": VERSION,
        "timeframe": "1h",
        "strategies": [
            "EMA50/EMA200 trend filter",
            "ADX14 >= 25 with +DI/-DI directional confirmation",
            "Minimum 5-point separation between +DI and -DI",
            "Donchian20 close breakout",
            "2 ATR initial and trailing stop"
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
            "Trend-following breakout signals are analytical and do not execute trades. "
            "A breakout can fail; OHLC candles are not live ticks. "
            "No signal or backtest guarantees future profit."
        )
    }


@app.get("/backtest")
def backtest(
    symbol: str = None,
    max_holding: int = 72,
    strategy: str = "trend_following"
):
    if strategy not in ("trend_following", "trend_following_v411", "legacy"):
        raise HTTPException(
            status_code=400,
            detail="strategy must be trend_following, trend_following_v411, or legacy"
        )

    if max_holding < 1 or max_holding > 200:
        raise HTTPException(
            status_code=400,
            detail="max_holding must be between 1 and 200"
        )

    if symbol:
        symbol = symbol.upper()
        if symbol not in ALL_SYMBOLS:
            raise HTTPException(
                status_code=400,
                detail="Unsupported symbol"
            )
        symbols_to_test = [symbol]
    else:
        symbols_to_test = ALL_SYMBOLS

    results = []
    errors = []

    for current_symbol in symbols_to_test:
        try:
            candles, _ = get_candles(current_symbol)
            if strategy == "trend_following":
                result = run_trend_backtest(current_symbol, candles, max_holding, min_adx=25.0, min_di_gap=5.0)
            elif strategy == "trend_following_v411":
                result = run_trend_backtest(current_symbol, candles, max_holding, min_adx=None)
            else:
                result = run_backtest(current_symbol, candles, max_holding)
            results.append(result)
        except Exception as error:
            errors.append({
                "symbol": current_symbol,
                "error": str(error)
            })

    return {
        "status": "historical_backtest",
        "version": VERSION,
        "timeframe": "1h",
        "results_count": len(results),
        "results": results,
        "errors": errors,
        "method": {
            "strategy": strategy,
            "adx_filter": "ADX14 >= 25 with +DI/-DI directional confirmation and at least 5-point DI separation" if strategy == "trend_following" else "Not used",
            "entry": "Next candle open after a confirmed close breakout",
            "trend_filter": "EMA50 above EMA200 and rising for BUY; below EMA200 and falling for SELL",
            "breakout": "Close above the previous 20-candle high for BUY; below the previous 20-candle low for SELL",
            "stop_loss": "Initial 2 ATR stop, then 2 ATR trailing stop updated only after each candle closes",
            "take_profit": "No fixed take-profit; trailing stop lets trends run",
            "fee_per_side_percent": BACKTEST_FEE_RATE * 100,
            "stop_execution_rule": (
                "The active stop is checked against each candle; the trailing level is updated only after that candle closes"
            ),
            "overlapping_trades": "Disabled per symbol",
            "performance_metrics": [
                "profit factor",
                "average win and loss",
                "buy and sell breakdown",
                "exit reason counts",
                "estimated fees"
            ],
            "previous_strategy_available": "Use strategy=trend_following_v411 to reproduce the 4.11.0 EMA/Donchian strategy without ADX",
            "legacy_strategy_available": "Use strategy=legacy to reproduce the 4.10.0 multi-strategy backtest",
            "return_calculation": (
                "Compounded total return uses full-precision trade returns; "
                "trade summary values are rounded for display."
            ),
            "drawdown_method": (
                "Closed-trade compounded equity; intratrade drawdown is not included."
            )
        },
        "notice": (
            "Backtest uses available historical OHLC candles. Results are "
            "hypothetical and do not guarantee future performance. Fees are "
            "estimated; spread, slippage, funding, and broker execution "
            "differences are not fully modeled. Historical data is limited "
            "by provider. Additional statistics describe this same historical "
            "sample and do not prove future profitability."
        )
    }
