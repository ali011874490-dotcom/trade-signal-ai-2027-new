
import os
import json
import urllib.request
import urllib.parse
import urllib.error

from fastapi import FastAPI

app = FastAPI(
    title="Trade Signal AI",
    version="2.2.0",
    description="منصة تحليل وإشارات التداول الذكية"
)

TWELVE_DATA_API_KEY = os.getenv(
    "TWELVE_DATA_API_KEY", ""
).strip()

TWELVE_SYMBOLS = [
    "EUR/USD",
    "GBP/USD",
    "USD/JPY",
    "XAU/USD",
    "XAG/USD"
]

CRYPTO_SYMBOLS = [
    "BTCUSDT",
    "ETHUSDT",
    "BNBUSDT",
    "SOLUSDT",
    "XRPUSDT"
]


def get_json(url):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "TradeSignalAI/2.2"}
    )

    try:
        with urllib.request.urlopen(
            request, timeout=15
        ) as response:
            return json.loads(
                response.read().decode("utf-8")
            )

    except urllib.error.HTTPError as error:
        body = error.read().decode(
            "utf-8", errors="replace"
        )
        raise Exception(
            f"HTTP {error.code}: {body[:500]}"
        )


def get_crypto_price(symbol):
    url = (
        "https://api.binance.com/api/v3/ticker/price?"
        + urllib.parse.urlencode({"symbol": symbol})
    )

    try:
        data = get_json(url)

        return {
            "symbol": symbol,
            "price": float(data["price"]),
            "status": "available",
            "source": "Binance"
        }

    except Exception as error:
        return {
            "symbol": symbol,
            "price": None,
            "status": "unavailable",
            "message": str(error)
        }


def twelve_data_request(endpoint, symbol):
    params = urllib.parse.urlencode({
        "symbol": symbol,
        "apikey": TWELVE_DATA_API_KEY
    })

    url = (
        f"https://api.twelvedata.com/{endpoint}?"
        + params
    )

    return get_json(url)


def get_twelve_data_price(symbol):
    if not TWELVE_DATA_API_KEY:
        return {
            "symbol": symbol,
            "price": None,
            "status": "missing_api_key",
            "message": "Twelve Data API key is not configured"
        }

    # First attempt: standard price endpoint
    try:
        data = twelve_data_request("price", symbol)

        if "price" in data:
            return {
                "symbol": symbol,
                "price": float(data["price"]),
                "status": "available",
                "source": "Twelve Data"
            }

        last_error = data.get(
            "message",
            data.get("code", "Price unavailable")
        )

    except Exception as error:
        last_error = str(error)

    # Second attempt for silver: quote endpoint
    if symbol == "XAG/USD":
        try:
            data = twelve_data_request(
                "quote", "XAG/USD"
            )

            value = data.get("close")

            if value is None:
                value = data.get("price")

            if value is not None:
                return {
                    "symbol": symbol,
                    "price": float(value),
                    "status": "available",
                    "source": "Twelve Data Quote"
                }

            last_error = data.get(
                "message",
                "Silver quote did not contain a price"
            )

        except Exception as error:
            last_error = str(error)

    return {
        "symbol": symbol,
        "price": None,
        "status": "unavailable",
        "message": str(last_error)
    }


@app.get("/")
def home():
    return {
        "app": "Trade Signal AI",
        "status": "running",
        "version": "2.2.0",
        "message": "Welcome to Trade Signal AI"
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
    crypto = [
        get_crypto_price(symbol)
        for symbol in CRYPTO_SYMBOLS
    ]

    other_markets = [
        get_twelve_data_price(symbol)
        for symbol in TWELVE_SYMBOLS
    ]

    all_prices = crypto + other_markets

    return {
        "status": "success",
        "prices": all_prices,
        "available_count": sum(
            1 for item in all_prices
            if item["status"] == "available"
        ),
        "total_count": len(all_prices)
    }


@app.get("/signals")
def signals():
    return {
        "status": "demo",
        "signals": [],
        "message": (
            "Live prices are being connected. "
            "Trading signals are not active yet."
        )
    }


@app.get("/backtest")
def backtest():
    return {
        "status": "demo",
        "message": (
            "Backtesting engine is not activated yet."
        )
    }
