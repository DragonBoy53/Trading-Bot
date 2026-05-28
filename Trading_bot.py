import csv
import logging
import os
import sys
import time
from datetime import UTC, datetime

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from pybit.unified_trading import HTTP


load_dotenv()

API_KEY = os.getenv("BYBIT_API_KEY")
API_SECRET = os.getenv("BYBIT_API_SECRET")
TESTNET = os.getenv("BYBIT_TESTNET", "true").lower() == "true"
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
DRY_RUN = os.getenv("DRY_RUN", "false").lower() == "true"

SYMBOL = os.getenv("TRADE_SYMBOL", "ETHUSDT").upper()
CATEGORY = os.getenv("BYBIT_CATEGORY", "linear")
QTY = os.getenv("TRADE_QUANTITY", "0.01")
HISTORY = "trade_history.csv"
ALLOWED_SYMBOLS = {"ETHUSDT", "BTCUSDT", "SOLUSDT", "BNBUSDT"}

for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

app = Flask(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("webhook.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)


def get_time_offset():
    try:
        url = (
            "https://api-testnet.bybit.com/v5/market/time"
            if TESTNET
            else "https://api.bybit.com/v5/market/time"
        )
        response = requests.get(url, timeout=5)
        response.raise_for_status()
        server_ms = int(response.json()["result"]["timeSecond"]) * 1000
        local_ms = int(time.time() * 1000)
        offset = server_ms - local_ms
        logger.info(f"Clock offset applied: {offset} ms")
        return offset
    except Exception as exc:
        logger.warning(f"Could not fetch server time, offset=0: {exc}")
        return 0


_original_time = time.time
_offset = get_time_offset()
time.time = lambda: _original_time() + (_offset / 1000.0)

session = HTTP(
    testnet=TESTNET,
    api_key=API_KEY,
    api_secret=API_SECRET,
    recv_window=20000,
)


def normalize_symbol(raw):
    symbol = str(raw or SYMBOL).upper().replace("/", "").replace("PERP", "")
    if ":" in symbol:
        symbol = symbol.split(":")[-1]

    mapping = {
        "ETHUSD": "ETHUSDT",
        "BTCUSD": "BTCUSDT",
        "SOLUSD": "SOLUSDT",
        "BNBUSD": "BNBUSDT",
    }
    return mapping.get(symbol, symbol)


def parse_quantity(data):
    qty = data.get("quantity", QTY)
    try:
        qty_float = float(qty)
    except (TypeError, ValueError):
        return None

    if qty_float <= 0:
        return None
    return str(qty)


def ensure_history_file():
    if not os.path.exists(HISTORY):
        with open(HISTORY, "w", newline="", encoding="utf-8") as file:
            csv.writer(file).writerow(
                ["timestamp", "signal", "symbol", "price", "qty", "order_id", "status"]
            )


def save_trade(signal, symbol, price, qty, order_id, status):
    ensure_history_file()
    with open(HISTORY, "a", newline="", encoding="utf-8") as file:
        csv.writer(file).writerow(
            [datetime.now(UTC).isoformat(), signal, symbol, price, qty, order_id, status]
        )


def execute_trade(signal, symbol, price, qty):
    side = "Buy" if signal == "buy" else "Sell"
    logger.info(
        f"Executing {side} | symbol={symbol} | price={price} | qty={qty} | category={CATEGORY}"
    )

    if DRY_RUN:
        order_id = f"DRYRUN-{int(_original_time() * 1000)}"
        logger.info(f"Dry run enabled. Simulated order id: {order_id}")
        save_trade(signal, symbol, price, qty, order_id, "DRY_RUN")
        return True, order_id

    try:
        response = session.place_order(
            category=CATEGORY,
            symbol=symbol,
            side=side,
            orderType="Market",
            qty=qty,
        )
        logger.info(f"Raw API response: {response}")

        if response.get("retCode") == 0:
            order_id = response["result"]["orderId"]
            logger.info(f"Order placed successfully: {order_id}")
            save_trade(signal, symbol, price, qty, order_id, "SUCCESS")
            return True, order_id

        message = response.get("retMsg", "Unknown error")
        logger.error(f"Order rejected: retCode={response.get('retCode')} msg={message}")
        save_trade(signal, symbol, price, qty, "N/A", f"FAILED: {message}")
        return False, message

    except Exception as exc:
        logger.error(f"Exception during trade execution: {exc}", exc_info=True)
        save_trade(signal, symbol, price, qty, "N/A", f"ERROR: {exc}")
        return False, str(exc)


@app.route("/webhook", methods=["POST"])
def webhook():
    try:
        raw = request.get_data(as_text=True)
        logger.info(f"Raw incoming payload: {raw}")

        data = request.get_json(force=True)
        if not data:
            logger.error("Empty or non-JSON payload received")
            return jsonify({"error": "Empty payload"}), 400

        if WEBHOOK_SECRET and data.get("secret") != WEBHOOK_SECRET:
            logger.warning("Webhook rejected: invalid secret")
            return jsonify({"error": "Invalid secret"}), 403

        signal = str(data.get("signal", "")).lower()
        raw_symbol = data.get("symbol", SYMBOL)
        symbol = normalize_symbol(raw_symbol)
        price = data.get("price", 0)
        qty = parse_quantity(data)

        logger.info(
            f"Parsed -> signal={signal} | raw_symbol={raw_symbol} | "
            f"normalized={symbol} | price={price} | qty={qty}"
        )

        if signal not in ["buy", "sell"]:
            logger.warning(f"Invalid signal received: '{signal}'")
            return jsonify({"error": f"Invalid signal: {signal}"}), 400
        if symbol not in ALLOWED_SYMBOLS:
            logger.warning(f"Unsupported symbol received: '{symbol}'")
            return jsonify({"error": f"Unsupported symbol: {symbol}"}), 400
        if qty is None:
            logger.warning(f"Invalid quantity received: {data.get('quantity')}")
            return jsonify({"error": "Invalid quantity"}), 400

        success, result = execute_trade(signal, symbol, price, qty)
        if success:
            return jsonify({"status": "success", "order_id": result}), 200

        # A valid alert was received, but Bybit rejected it. Return 200 so
        # TradingView does not retry the same alert and duplicate requests.
        return jsonify({"status": "exchange_error", "message": result}), 200

    except Exception as exc:
        logger.error(f"Unhandled webhook error: {exc}", exc_info=True)
        return jsonify({"error": str(exc)}), 500


@app.route("/health", methods=["GET"])
def health():
    return (
        jsonify(
            {
                "status": "running",
                "testnet": TESTNET,
                "symbol": SYMBOL,
                "category": CATEGORY,
                "qty": QTY,
                "dry_run": DRY_RUN,
            }
        ),
        200,
    )


@app.route("/history", methods=["GET"])
def history():
    ensure_history_file()
    with open(HISTORY, "r", encoding="utf-8") as file:
        trades = list(csv.DictReader(file))
    return jsonify({"trades": trades, "count": len(trades)}), 200


if __name__ == "__main__":
    ensure_history_file()
    logger.info(
        f"Starting bot | testnet={TESTNET} | symbol={SYMBOL} | category={CATEGORY} | qty={QTY}"
    )
    app.run(host="0.0.0.0", port=5000, debug=False)
