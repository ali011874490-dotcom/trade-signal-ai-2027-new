from fastapi import FastAPI

app = FastAPI(title="Trade Signal AI", version="1.0.0")


@app.get("/")
def home():
    return {
        "app": "Trade Signal AI",
        "status": "running",
        "message": "Welcome to Trade Signal AI"
    }


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/markets")
def markets():
    return {
        "markets": ["gold", "silver", "forex", "crypto"]
    }


@app.get("/signals")
def signals():
    return {
        "status": "demo",
        "signals": [],
        "message": "Market data will be connected after deployment."
    }
