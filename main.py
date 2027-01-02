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
    # Compare the current SMA50 with the previous candle's SMA50.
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

    # Bollinger confirmation is based only on outer-band extremes.
    # The middle band is the 20-period SMA, so using it as a directional
    # vote would duplicate the Price Position strategy above.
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
        signal_reason = (
            "توافق الاستراتيجيات مع ميل SMA50 الصاعد وتأكيد الاتجاه"
        )
    elif (
        bearish_votes >= 4 and net_score <= -30
        and sma20 < sma50 and price < sma50 and sma50_falling and rsi > 30
    ):
        signal = "SELL"
        signal_reason = (
            "توافق الاستراتيجيات مع ميل SMA50 الهابط وتأكيد الاتجاه"
        )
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

            # Stop is checked before updating the trailing level, so no
            # information from the current candle is used to move its stop.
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

        # Keep full precision internally. Round only values sent in the API.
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

    # Compound returns using unrounded values.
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

    # Remove private precision fields from the public trade list.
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
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#101827"><link rel="manifest" href="/manifest.json"><title>Trade Signal AI</title>
<style>
:root{color-scheme:dark;--bg:#0b1220;--panel:#121d30;--line:#26364d;--muted:#9aabc1;--white:#f4f7fb;--green:#25c58a;--red:#ff6577;--gold:#f2bd55}
*{box-sizing:border-box}body{margin:0;background:linear-gradient(160deg,#111d31,#09111e 55%);color:var(--white);font-family:Arial,Tahoma,sans-serif;min-height:100vh}
.wrap{width:min(100%,760px);margin:auto;padding:18px 14px 36px}.top{display:flex;align-items:center;justify-content:space-between;gap:12px}.brand{font-size:21px;font-weight:800;letter-spacing:.2px}.sub{color:var(--muted);font-size:12px;margin-top:5px}.btn{background:#1b2b43;color:white;border:1px solid #3a506d;border-radius:12px;padding:10px 14px;font-weight:700}
.hero{margin:20px 0 14px;padding:20px;border:1px solid var(--line);border-radius:20px;background:linear-gradient(130deg,#172b45,#142033)}.hero h1{font-size:23px;margin:0 0 8px}.hero p{color:#bdcadd;margin:0;font-size:13px;line-height:1.7}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:9px;margin:12px 0}.stat{background:var(--panel);border:1px solid var(--line);border-radius:15px;padding:14px 8px;text-align:center}.num{font-size:25px;font-weight:800}.cap{font-size:12px;color:var(--muted);margin-top:5px}
.section{font-size:17px;font-weight:800;margin:22px 2px 10px}.list{display:grid;gap:9px}.item{background:var(--panel);border:1px solid var(--line);border-radius:15px;padding:14px;display:flex;justify-content:space-between;align-items:center;gap:10px}.symbol{font-weight:800;font-size:15px}.reason{font-size:12px;color:var(--muted);margin-top:6px;line-height:1.5}.pill{font-size:12px;font-weight:800;border-radius:999px;padding:7px 11px;white-space:nowrap}.hold{background:#3b3425;color:#ffd27c}.buy{background:#123d32;color:#66e2b3}.sell{background:#48232e;color:#ff9baa}.notice{margin-top:18px;padding:13px;border-radius:13px;background:#1c293b;color:#b7c5d8;font-size:12px;line-height:1.7}.foot{color:#73859d;text-align:center;font-size:11px;margin-top:18px}.loading,.error{padding:18px;text-align:center;color:var(--muted);background:var(--panel);border-radius:14px}
@media(min-width:600px){.wrap{padding-top:28px}.hero{padding:26px}.hero h1{font-size:28px}}
</style></head>
<body><main class="wrap">
<header class="top"><div><div class="brand">Trade Signal AI</div><div class="sub" id="version">Version 6.0.0</div></div><button class="btn" id="lang" type="button">English</button></header>
<section class="hero"><h1 id="welcome">لوحة التداول الذكية</h1><p id="intro">تحليل الأسواق وإشارات التداول في مكان واحد. الإشارات تحليلية ولا تنفذ صفقات تلقائياً.</p></section>
<div class="stats"><div class="stat"><div class="num" id="buys">—</div><div class="cap" id="buyLabel">شراء</div></div><div class="stat"><div class="num" id="sells">—</div><div class="cap" id="sellLabel">بيع</div></div><div class="stat"><div class="num" id="holds">—</div><div class="cap" id="holdLabel">انتظار</div></div></div>
<div class="top"><div class="section" id="signalsTitle">إشارات الأسواق</div><button class="btn" id="refresh" type="button">تحديث</button></div>
<div id="results" class="list"><div class="loading" id="loading">جارٍ تحميل الإشارات...</div></div>
<div class="notice" id="notice">تنبيه: لا تضمن الإشارات أو نتائج الاختبار تحقيق أرباح. تحقّق من البيانات وإدارة المخاطر قبل اتخاذ أي قرار.</div>
<div class="foot">Trade Signal AI · <span id="footVersion">6.0.0</span></div>
</main>
<script>
const words={ar:{version:'الإصدار',welcome:'لوحة التداول الذكية',intro:'تحليل الأسواق وإشارات التداول في مكان واحد. الإشارات تحليلية ولا تنفذ صفقات تلقائياً.',buy:'شراء',sell:'بيع',hold:'انتظار',title:'إشارات الأسواق',refresh:'تحديث',loading:'جارٍ تحميل الإشارات...',empty:'لا توجد تحركات مؤكدة حالياً. جميع الإشارات في حالة انتظار.',error:'تعذر تحميل الإشارات. حاول التحديث بعد قليل.',reason:'السبب',notice:'تنبيه: لا تضمن الإشارات أو نتائج الاختبار تحقيق أرباح. تحقّق من البيانات وإدارة المخاطر قبل اتخاذ أي قرار.',status:'حالة الإشارة'},en:{version:'Version',welcome:'Smart Trading Dashboard',intro:'Market analysis and trading signals in one place. Signals are analytical and do not execute trades automatically.',buy:'BUY',sell:'SELL',hold:'HOLD',title:'Market Signals',refresh:'Refresh',loading:'Loading signals...',empty:'No confirmed setups right now. All signals are on hold.',error:'Could not load signals. Please refresh shortly.',reason:'Reason',notice:'Notice: Signals and backtests do not guarantee profits. Check data and manage risk before making decisions.',status:'Signal'}};
const reasonTranslations={
'No confirmed trend and Donchian breakout':'لا يوجد اتجاه مؤكد ولا اختراق دونشيان',
'ADX/DI strength filter not met or no confirmed Donchian breakout':'شروط قوة ADX وDI غير مكتملة، أو لا يوجد اختراق مؤكد لقناة دونشيان',
'EMA50 above rising EMA200 trend filter and close above prior Donchian high':'المتوسط EMA50 أعلى من EMA200 الصاعد، والسعر أغلق فوق أعلى مستوى سابق لقناة دونشيان',
'EMA50 below falling EMA200 trend filter and close below prior Donchian low':'المتوسط EMA50 أسفل EMA200 الهابط، والسعر أغلق دون أدنى مستوى سابق لقناة دونشيان'
};
function translateReason(reason){return language==='ar'?(reasonTranslations[reason]||reason):reason;}
let language='ar';let latest=null;
function setLanguage(lang){language=lang;document.documentElement.lang=lang;document.documentElement.dir=lang==='ar'?'rtl':'ltr';const t=words[lang];document.getElementById('lang').textContent=lang==='ar'?'English':'العربية';document.getElementById('version').textContent=t.version+' '+(latest&&latest.version?latest.version:'6.0.0');document.getElementById('welcome').textContent=t.welcome;document.getElementById('intro').textContent=t.intro;document.getElementById('buyLabel').textContent=t.buy;document.getElementById('sellLabel').textContent=t.sell;document.getElementById('holdLabel').textContent=t.hold;document.getElementById('signalsTitle').textContent=t.title;document.getElementById('refresh').textContent=t.refresh;document.getElementById('notice').textContent=t.notice;if(latest)render(latest);}
function render(data){latest=data;const t=words[language];document.getElementById('version').textContent=t.version+' '+(data.version||'6.0.0');document.getElementById('footVersion').textContent=data.version||'6.0.0';document.getElementById('buys').textContent=data.buy_count??0;document.getElementById('sells').textContent=data.sell_count??0;document.getElementById('holds').textContent=data.hold_count??0;const box=document.getElementById('results');const rows=data.all_analyses||[];if(!rows.length){box.innerHTML='<div class="loading">'+t.empty+'</div>';return;}box.innerHTML=rows.map(x=>{const sig=(x.signal||'HOLD').toUpperCase();const cls=sig==='BUY'?'buy':sig==='SELL'?'sell':'hold';const label=sig==='BUY'?t.buy:sig==='SELL'?t.sell:t.hold;const reason=x.signal_reason||x.reason||'';return '<article class="item"><div><div class="symbol">'+escapeHtml(x.symbol||'')+'</div><div class="reason">'+t.reason+': '+escapeHtml(translateReason(reason))+'</div></div><span class="pill '+cls+'">'+label+'</span></article>';}).join('');}
function escapeHtml(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
async function load(){const box=document.getElementById('results');box.innerHTML='<div class="loading">'+words[language].loading+'</div>';try{const response=await fetch('/signals',{cache:'no-store'});if(!response.ok)throw new Error('HTTP '+response.status);render(await response.json());}catch(e){box.innerHTML='<div class="error">'+words[language].error+'</div>';}}
document.getElementById('lang').addEventListener('click',()=>setLanguage(language==='ar'?'en':'ar'));document.getElementById('refresh').addEventListener('click',load);setLanguage('ar');load();
</script></body></html>"""

@app.get("/manifest.json")
def manifest():
    return {
        "name": "Trade Signal AI",
        "short_name": "Trade Signal AI",
        "description": "Market analysis and trading signals for crypto, forex, and gold. Analytical signals only; no automatic trades.",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "any",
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
