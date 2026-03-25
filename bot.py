"""
╔══════════════════════════════════════════════════════════╗
║   LIQUIDITY SWEEP SCALPER BOT — BingX Futures           ║
║   Webhook Flask + Gestión automática SL/TP/Parciales    ║
╚══════════════════════════════════════════════════════════╝
"""

import os
import time
import hmac
import hashlib
import json
import logging
import threading
from datetime import datetime
from flask import Flask, request, jsonify
import requests

# ── LOGGING ──────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("bot.log")
    ]
)
log = logging.getLogger(__name__)

# ── CONFIGURACIÓN (desde variables de entorno) ───────────
API_KEY      = os.environ.get("BINGX_API_KEY", "")
API_SECRET   = os.environ.get("BINGX_API_SECRET", "")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "mi_secreto_seguro_123")

BASE_URL     = "https://open-api.bingx.com"

# ── PARÁMETROS DE TRADING ────────────────────────────────
RISK_PERCENT   = float(os.environ.get("RISK_PERCENT", "1.0"))   # % de la cuenta a arriesgar por trade
LEVERAGE       = int(os.environ.get("LEVERAGE", "5"))            # Apalancamiento
T1_RATIO       = 1.5   # Primer target (1.5R)
T2_RATIO       = 2.5   # Segundo target (2.5R)
T1_CLOSE_PCT   = 0.4   # Cierra 40% en T1
T2_CLOSE_PCT   = 0.4   # Cierra 40% en T2
# El 20% restante (runner) se deja con trailing stop

# Mapeo de símbolos TradingView → BingX
SYMBOL_MAP = {
    "BTCUSDT.P": "BTC-USDT",
    "BTCUSDT":   "BTC-USDT",
    "XAUUSD":    "XAU-USDT",
    "GOLD":      "XAU-USDT",
}

# ── FLASK APP ────────────────────────────────────────────
app = Flask(__name__)

# ── ESTADO GLOBAL DE TRADES ABIERTOS ────────────────────
active_trades = {}   # symbol → trade_info


# ════════════════════════════════════════════════════════
# SECCIÓN 1: BINGX API HELPERS
# ════════════════════════════════════════════════════════

def _sign(params: dict) -> str:
    """Genera firma HMAC-SHA256 para BingX API."""
    query = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    return hmac.new(
        API_SECRET.encode("utf-8"),
        query.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()


def _headers() -> dict:
    return {
        "X-BX-APIKEY": API_KEY,
        "Content-Type": "application/json"
    }


def _get(endpoint: str, params: dict = None) -> dict:
    """GET firmado a BingX."""
    params = params or {}
    params["timestamp"] = int(time.time() * 1000)
    params["signature"] = _sign(params)
    try:
        r = requests.get(BASE_URL + endpoint, params=params, headers=_headers(), timeout=10)
        return r.json()
    except Exception as e:
        log.error(f"GET {endpoint} error: {e}")
        return {}


def _post(endpoint: str, data: dict) -> dict:
    """POST firmado a BingX."""
    data["timestamp"] = int(time.time() * 1000)
    data["signature"] = _sign(data)
    try:
        r = requests.post(BASE_URL + endpoint, data=data, headers=_headers(), timeout=10)
        return r.json()
    except Exception as e:
        log.error(f"POST {endpoint} error: {e}")
        return {}


def get_balance() -> float:
    """Obtiene el balance USDT disponible en futuros."""
    res = _get("/openApi/swap/v2/user/balance")
    try:
        for asset in res["data"]["balance"]:
            if asset["asset"] == "USDT":
                return float(asset["availableMargin"])
    except Exception:
        pass
    return 0.0


def get_price(symbol: str) -> float:
    """Precio mark price actual del símbolo."""
    res = _get("/openApi/swap/v2/quote/price", {"symbol": symbol})
    try:
        return float(res["data"]["price"])
    except Exception:
        return 0.0


def set_leverage(symbol: str, leverage: int):
    """Configura el apalancamiento del par."""
    _post("/openApi/swap/v2/trade/leverage", {
        "symbol": symbol,
        "side": "LONG",
        "leverage": str(leverage)
    })
    _post("/openApi/swap/v2/trade/leverage", {
        "symbol": symbol,
        "side": "SHORT",
        "leverage": str(leverage)
    })
    log.info(f"Apalancamiento {leverage}x configurado para {symbol}")


def place_order(symbol: str, side: str, qty: float,
                order_type: str = "MARKET",
                stop_price: float = None,
                take_profit: float = None) -> dict:
    """
    Coloca una orden en BingX Futures.
    side: BUY o SELL
    """
    data = {
        "symbol":     symbol,
        "side":       side,
        "positionSide": "LONG" if side == "BUY" else "SHORT",
        "type":       order_type,
        "quantity":   str(round(qty, 4)),
    }

    if stop_price:
        data["stopPrice"] = str(round(stop_price, 2))

    if take_profit:
        data["price"] = str(round(take_profit, 2))

    res = _post("/openApi/swap/v2/trade/order", data)
    log.info(f"Orden {side} {symbol} qty={qty}: {res}")
    return res


def place_sl_tp(symbol: str, side: str, qty: float,
                sl_price: float, tp_price: float):
    """Coloca SL y TP como órdenes separadas."""
    close_side = "SELL" if side == "BUY" else "BUY"

    # Stop Loss
    _post("/openApi/swap/v2/trade/order", {
        "symbol":       symbol,
        "side":         close_side,
        "positionSide": "LONG" if side == "BUY" else "SHORT",
        "type":         "STOP_MARKET",
        "quantity":     str(round(qty, 4)),
        "stopPrice":    str(round(sl_price, 2)),
        "workingType":  "MARK_PRICE",
    })

    # Take Profit
    _post("/openApi/swap/v2/trade/order", {
        "symbol":       symbol,
        "side":         close_side,
        "positionSide": "LONG" if side == "BUY" else "SHORT",
        "type":         "TAKE_PROFIT_MARKET",
        "quantity":     str(round(qty, 4)),
        "stopPrice":    str(round(tp_price, 2)),
        "workingType":  "MARK_PRICE",
    })

    log.info(f"SL={sl_price} TP={tp_price} colocados para {symbol}")


def cancel_all_orders(symbol: str):
    """Cancela todas las órdenes abiertas del símbolo."""
    _post("/openApi/swap/v2/trade/allOpenOrders", {"symbol": symbol})
    log.info(f"Órdenes canceladas para {symbol}")


def close_position(symbol: str, side: str, qty: float):
    """Cierra una posición parcial o total a mercado."""
    close_side = "SELL" if side == "BUY" else "BUY"
    place_order(symbol, close_side, qty)


# ════════════════════════════════════════════════════════
# SECCIÓN 2: LÓGICA DE TRADING
# ════════════════════════════════════════════════════════

def calculate_quantity(symbol: str, entry_price: float, sl_price: float) -> float:
    """
    Calcula el tamaño de posición basado en riesgo fijo.
    Riesgo = RISK_PERCENT % del balance.
    Qty = (Balance * Risk%) / (|entry - sl| * leverage)
    """
    balance = get_balance()
    risk_usd = balance * (RISK_PERCENT / 100)
    risk_per_unit = abs(entry_price - sl_price)

    if risk_per_unit == 0:
        log.warning("SL igual al precio de entrada — operación cancelada")
        return 0.0

    qty = (risk_usd * LEVERAGE) / (risk_per_unit * entry_price)
    log.info(f"Balance: ${balance:.2f} | Riesgo: ${risk_usd:.2f} | Qty: {qty:.4f}")
    return round(qty, 4)


def execute_trade(signal: dict):
    """
    Ejecuta el trade completo:
    1. Calcula qty con gestión de riesgo
    2. Entra a mercado
    3. Coloca SL completo
    4. Programa cierres parciales en T1 y T2
    5. Activa trailing stop en el runner
    """
    symbol    = signal.get("symbol")
    direction = signal.get("direction")   # LONG o SHORT
    sl_price  = float(signal.get("sl", 0))
    price     = float(signal.get("price", 0))

    if not all([symbol, direction, sl_price, price]):
        log.error(f"Señal incompleta: {signal}")
        return

    # Verificar que no hay trade activo en el mismo símbolo
    if symbol in active_trades:
        log.warning(f"Ya hay un trade activo en {symbol} — señal ignorada")
        return

    bingx_symbol = SYMBOL_MAP.get(symbol, symbol)
    side = "BUY" if direction == "LONG" else "SELL"

    # Precio real de entrada (mark price)
    entry = get_price(bingx_symbol)
    if entry == 0:
        log.error(f"No se pudo obtener precio para {bingx_symbol}")
        return

    # Calcular targets
    risk      = abs(entry - sl_price)
    t1_price  = entry + risk * T1_RATIO  if direction == "LONG" else entry - risk * T1_RATIO
    t2_price  = entry + risk * T2_RATIO  if direction == "LONG" else entry - risk * T2_RATIO

    # Calcular cantidad
    qty = calculate_quantity(bingx_symbol, entry, sl_price)
    if qty <= 0:
        return

    qty_t1     = round(qty * T1_CLOSE_PCT, 4)
    qty_t2     = round(qty * T2_CLOSE_PCT, 4)
    qty_runner = round(qty - qty_t1 - qty_t2, 4)

    log.info(f"""
    ══════════════════════════════════════
    🚀 EJECUTANDO TRADE
    Símbolo:   {bingx_symbol}
    Dirección: {direction}
    Entrada:   ${entry:.2f}
    SL:        ${sl_price:.2f}
    T1:        ${t1_price:.2f} ({qty_t1} contratos)
    T2:        ${t2_price:.2f} ({qty_t2} contratos)
    Runner:    {qty_runner} contratos
    ══════════════════════════════════════
    """)

    # 1. Configurar apalancamiento
    set_leverage(bingx_symbol, LEVERAGE)

    # 2. Entrar a mercado
    res = place_order(bingx_symbol, side, qty)
    if "error" in str(res).lower():
        log.error(f"Error en orden de entrada: {res}")
        return

    # 3. Stop Loss total
    place_sl_tp(bingx_symbol, side, qty, sl_price, t2_price)

    # Guardar estado
    active_trades[symbol] = {
        "symbol":     bingx_symbol,
        "direction":  direction,
        "side":       side,
        "entry":      entry,
        "sl":         sl_price,
        "t1":         t1_price,
        "t2":         t2_price,
        "qty":        qty,
        "qty_t1":     qty_t1,
        "qty_t2":     qty_t2,
        "qty_runner": qty_runner,
        "t1_hit":     False,
        "t2_hit":     False,
        "open_time":  datetime.utcnow().isoformat()
    }

    # 4. Monitoreo en hilo separado
    thread = threading.Thread(
        target=monitor_trade,
        args=(symbol,),
        daemon=True
    )
    thread.start()

    log.info(f"✅ Trade abierto y monitoreo iniciado para {symbol}")


def monitor_trade(symbol: str):
    """
    Monitorea el trade activo cada 5 segundos.
    Gestiona cierres parciales en T1 y T2.
    Activa trailing stop en el runner.
    """
    log.info(f"📡 Monitor iniciado para {symbol}")

    while symbol in active_trades:
        trade = active_trades[symbol]
        bingx_symbol = trade["symbol"]
        direction    = trade["direction"]
        side         = trade["side"]

        try:
            current = get_price(bingx_symbol)
            if current == 0:
                time.sleep(5)
                continue

            # ── T1: Cierre parcial 40% ──
            if not trade["t1_hit"]:
                hit = (direction == "LONG"  and current >= trade["t1"]) or \
                      (direction == "SHORT" and current <= trade["t1"])
                if hit:
                    log.info(f"🎯 T1 alcanzado en {symbol} @ ${current:.2f}")
                    close_position(bingx_symbol, side, trade["qty_t1"])
                    # Mover SL a break-even
                    cancel_all_orders(bingx_symbol)
                    remaining = trade["qty_t2"] + trade["qty_runner"]
                    place_sl_tp(bingx_symbol, side, remaining,
                                trade["entry"],   # BE
                                trade["t2"])
                    active_trades[symbol]["t1_hit"] = True
                    log.info(f"✅ 40% cerrado en T1, SL movido a break-even")

            # ── T2: Cierre parcial 40% ──
            elif not trade["t2_hit"]:
                hit = (direction == "LONG"  and current >= trade["t2"]) or \
                      (direction == "SHORT" and current <= trade["t2"])
                if hit:
                    log.info(f"🎯 T2 alcanzado en {symbol} @ ${current:.2f}")
                    close_position(bingx_symbol, side, trade["qty_t2"])
                    # Trailing stop en el runner (1R por detrás del precio)
                    cancel_all_orders(bingx_symbol)
                    risk = abs(trade["entry"] - trade["sl"])
                    trail_sl = current - risk if direction == "LONG" else current + risk
                    place_sl_tp(bingx_symbol, side, trade["qty_runner"],
                                trail_sl, 9999 if direction == "LONG" else 0.01)
                    active_trades[symbol]["t2_hit"] = True
                    active_trades[symbol]["trail_sl"] = trail_sl
                    log.info(f"✅ 40% cerrado en T2, trailing stop activado @ ${trail_sl:.2f}")

            # ── RUNNER: Trailing Stop dinámico ──
            elif trade.get("trail_sl"):
                risk      = abs(trade["entry"] - trade["sl"])
                new_trail = current - risk if direction == "LONG" else current + risk

                if direction == "LONG"  and new_trail > trade["trail_sl"]:
                    cancel_all_orders(bingx_symbol)
                    place_sl_tp(bingx_symbol, side, trade["qty_runner"],
                                new_trail, 9999)
                    active_trades[symbol]["trail_sl"] = new_trail
                    log.info(f"📈 Trailing SL actualizado a ${new_trail:.2f}")

                elif direction == "SHORT" and new_trail < trade["trail_sl"]:
                    cancel_all_orders(bingx_symbol)
                    place_sl_tp(bingx_symbol, side, trade["qty_runner"],
                                new_trail, 0.01)
                    active_trades[symbol]["trail_sl"] = new_trail
                    log.info(f"📉 Trailing SL actualizado a ${new_trail:.2f}")

            # ── STOP HIT: Verificar si el trade fue cerrado ──
            hit_sl = (direction == "LONG"  and current <= trade["sl"]) or \
                     (direction == "SHORT" and current >= trade["sl"])
            if hit_sl and not trade["t1_hit"]:
                log.info(f"🛑 SL tocado en {symbol} @ ${current:.2f} — Trade cerrado")
                active_trades.pop(symbol, None)
                break

        except Exception as e:
            log.error(f"Error en monitor de {symbol}: {e}")

        time.sleep(5)   # Verificar cada 5 segundos

    log.info(f"📴 Monitor finalizado para {symbol}")


# ════════════════════════════════════════════════════════
# SECCIÓN 3: WEBHOOK ENDPOINTS
# ════════════════════════════════════════════════════════

@app.route("/webhook", methods=["POST"])
def webhook():
    """
    Recibe alertas de TradingView.
    Formato esperado del mensaje de alerta:
    {
      "secret": "mi_secreto_seguro_123",
      "symbol": "BTCUSDT.P",
      "direction": "LONG",
      "price": "95000",
      "sl": "94500"
    }
    """
    try:
        data = request.get_json(force=True)
        log.info(f"📨 Webhook recibido: {data}")

        # Verificar secreto
        if data.get("secret") != WEBHOOK_SECRET:
            log.warning("❌ Webhook con secreto incorrecto — ignorado")
            return jsonify({"status": "error", "msg": "unauthorized"}), 401

        # Verificar campos mínimos
        required = ["symbol", "direction", "price", "sl"]
        for field in required:
            if field not in data:
                return jsonify({"status": "error", "msg": f"Missing: {field}"}), 400

        # Ejecutar en hilo separado para no bloquear el webhook
        thread = threading.Thread(
            target=execute_trade,
            args=(data,),
            daemon=True
        )
        thread.start()

        return jsonify({"status": "ok", "msg": "Trade iniciado"}), 200

    except Exception as e:
        log.error(f"Error en webhook: {e}")
        return jsonify({"status": "error", "msg": str(e)}), 500


@app.route("/status", methods=["GET"])
def status():
    """Endpoint para ver el estado del bot y trades activos."""
    balance = get_balance()
    return jsonify({
        "status":        "online",
        "balance_usdt":  balance,
        "active_trades": active_trades,
        "timestamp":     datetime.utcnow().isoformat()
    })


@app.route("/close/<symbol>", methods=["POST"])
def close_trade_manual(symbol):
    """Cierre manual de emergencia de un trade."""
    if symbol not in active_trades:
        return jsonify({"status": "error", "msg": "Trade no encontrado"}), 404

    trade = active_trades[symbol]
    cancel_all_orders(trade["symbol"])
    close_position(trade["symbol"], trade["side"], trade["qty"])
    active_trades.pop(symbol, None)

    log.info(f"🚨 Trade {symbol} cerrado manualmente")
    return jsonify({"status": "ok", "msg": f"{symbol} cerrado"})


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "alive"}), 200


# ════════════════════════════════════════════════════════
# MAIN
# ════════════════════════════════════════════════════════

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    log.info(f"""
    ╔══════════════════════════════════════════╗
    ║  LSS Bot iniciado en puerto {port}          ║
    ║  Webhook: POST /webhook                  ║
    ║  Status:  GET  /status                   ║
    ║  Health:  GET  /health                   ║
    ╚══════════════════════════════════════════╝
    """)
    app.run(host="0.0.0.0", port=port, debug=False)
