from dataclasses import dataclass
from typing import Optional

from binance.spot import Spot
from src.config import (
    BINANCE_API_KEY, BINANCE_API_SECRET, BINANCE_BASE_URL, DRY_RUN,
    RISK_STOP_LOSS_SERVER, RISK_MAX_POSITION_PCT, RISK_MAX_DD_DAILY_PCT,
    RISK_MAX_CONSECUTIVE_LOSSES,
)
from src.execution.exchange_filters import ExchangeFilters


@dataclass
class OrderResult:
    ok: bool
    side: str
    symbol: str
    quantity: float
    order_id: Optional[int] = None
    status: Optional[str] = None
    filled_qty: float = 0.0
    avg_price: float = 0.0
    error: Optional[str] = None
    stop_price: Optional[float] = None

    @staticmethod
    def failure(side: str, symbol: str, quantity: float, error: str) -> "OrderResult":
        return OrderResult(ok=False, side=side, symbol=symbol, quantity=quantity, error=error)


class TradeExecutor:
    def __init__(
        self,
        api_key: str = None,
        api_secret: str = None,
        dry_run: bool = None,
        symbol: str = "BTCUSDT",
    ):
        key = api_key if api_key is not None else BINANCE_API_KEY
        secret = api_secret if api_secret is not None else BINANCE_API_SECRET
        self.client = Spot(api_key=key, api_secret=secret, base_url=BINANCE_BASE_URL)
        self.last_order = None
        self.filters = ExchangeFilters()
        self.dry_run = DRY_RUN if dry_run is None else dry_run
        self.symbol = symbol

        # Risk config from env (strict params)
        self.stop_loss_server = RISK_STOP_LOSS_SERVER
        self.max_position_pct = RISK_MAX_POSITION_PCT
        self.max_dd_daily_pct = RISK_MAX_DD_DAILY_PCT
        self.max_consecutive_losses = RISK_MAX_CONSECUTIVE_LOSSES

    def execute_order(
        self,
        side: str,
        quantity: float,
        symbol: str = None,
        order_type: str = "MARKET",
        price: float = None,
        time_in_force: str = None,
        stop_price: float = None,
    ) -> OrderResult:
        """
        Ejecuta orden en Binance Spot.

        Order types soportados:
        - MARKET: orden de mercado inmediata
        - LIMIT: orden limitada (requiere price, timeInForce=GTC)
        - STOP_LOSS_LIMIT: stop loss server-side (requiere stop_price y price=limit_price)
        - TAKE_PROFIT_LIMIT: take profit server-side (requiere stop_price y price=limit_price)
        """
        sym = symbol or self.symbol
        qty = quantity
        ref_price = float(price) if price is not None else 0.0

        if order_type in ("MARKET", "LIMIT") or price is not None:
            if not ref_price:
                ref_price = self.get_symbol_price(sym)
            qty, _price, error = self.filters.normalize_order(
                self.client, sym, quantity, ref_price
            )
            if error:
                print(f"Orden rechazada localmente ({sym} {side}): {error}")
                return OrderResult.failure(side, sym, quantity, error)

        if self.dry_run:
            return self._simulate_order(side, sym, qty, ref_price, order_type, stop_price)

        try:
            extra = {}
            if price is not None:
                extra["price"] = price
            if time_in_force:
                extra["timeInForce"] = time_in_force
            if stop_price is not None:
                extra["stopPrice"] = stop_price

            # Binance Spot requiere type en mayusculas
            order = self.client.new_order(
                symbol=sym,
                side=side,
                type=order_type,
                quantity=qty,
                **extra,
            )
            self.last_order = order
            filled_qty = float(order.get("executedQty", 0) or 0)
            avg_price = self._avg_fill_price(order, fallback_qty=filled_qty)
            print(f"Orden ejecutada: {side} {filled_qty} {sym} @ {avg_price} (type={order_type})")
            return OrderResult(
                ok=True,
                side=side,
                symbol=sym,
                quantity=qty,
                order_id=order.get("orderId"),
                status=order.get("status"),
                filled_qty=filled_qty,
                avg_price=avg_price,
                stop_price=stop_price,
            )
        except Exception as e:
            message = getattr(e, "error_message", None) or str(e)
            print(f"Error ejecutando orden: {message}")
            return OrderResult.failure(side, sym, quantity, message)

    def place_stop_loss(self, side: str, quantity: float, stop_price: float, limit_price: float, symbol: str = None) -> OrderResult:
        """
        Coloca STOP_LOSS_LIMIT server-side en Spot.

        Para posición LONG: side=SELL, stop_price < current_price
        """
        sym = symbol or self.symbol
        # Para stop loss, el limit price debe ser <= stop_price (más agresivo)
        limit = min(limit_price, stop_price * 0.999)
        return self.execute_order(
            side=side,
            quantity=quantity,
            symbol=sym,
            order_type="STOP_LOSS_LIMIT",
            price=limit,
            stop_price=stop_price,
            time_in_force="GTC",
        )

    def place_take_profit(self, side: str, quantity: float, stop_price: float, limit_price: float, symbol: str = None) -> OrderResult:
        """
        Coloca TAKE_PROFIT_LIMIT server-side en Spot.

        Para posición LONG: side=SELL, stop_price > current_price
        """
        sym = symbol or self.symbol
        # Para take profit, el limit price debe ser >= stop_price
        limit = max(limit_price, stop_price * 1.001)
        return self.execute_order(
            side=side,
            quantity=quantity,
            symbol=sym,
            order_type="TAKE_PROFIT_LIMIT",
            price=limit,
            stop_price=stop_price,
            time_in_force="GTC",
        )

    def _simulate_order(self, side: str, symbol: str, qty: float, ref_price: float, order_type: str = "MARKET", stop_price: float = None) -> OrderResult:
        """Simula el fill al precio real sin enviar la orden a Binance."""
        price = ref_price or self.get_symbol_price(symbol)
        print(f"DRY-RUN: {side} {qty} {symbol} @ {price} (type={order_type}, stop={stop_price})")
        return OrderResult(
            ok=True,
            side=side,
            symbol=symbol,
            quantity=qty,
            order_id=None,
            status="DRY_RUN",
            filled_qty=qty,
            avg_price=price,
            stop_price=stop_price,
        )

    @staticmethod
    def _avg_fill_price(order: dict, fallback_qty: float) -> float:
        fills = order.get("fills") or []
        total_qty = sum(float(f.get("qty", 0) or 0) for f in fills)
        if total_qty > 0:
            notional = sum(float(f.get("price", 0) or 0) * float(f.get("qty", 0) or 0) for f in fills)
            return notional / total_qty
        cump = order.get("cummulativeQuoteQty")
        if cump is not None and fallback_qty > 0:
            return float(cump) / fallback_qty
        return 0.0

    def get_symbol_price(self, symbol: str = None) -> float:
        sym = symbol or self.symbol
        try:
            ticker = self.client.ticker_price(symbol=sym)
            return float(ticker["price"])
        except Exception as e:
            print(f"Error obteniendo precio: {e}")
            return 0.0

    def query_order(self, symbol: str, order_id: int) -> dict:
        if self.dry_run:
            return {"orderId": order_id, "status": "FILLED"}
        return self.client.get_order(symbol=symbol, orderId=order_id)

    def cancel_order(self, symbol: str, order_id: int) -> dict:
        if self.dry_run:
            return {"orderId": order_id, "status": "CANCELED"}
        return self.client.cancel_order(symbol=symbol, orderId=order_id)

    def cancel_all_open_orders(self, symbol: str = None) -> list:
        """Cancela todas las órdenes abiertas del símbolo."""
        sym = symbol or self.symbol
        if self.dry_run:
            return []
        try:
            open_orders = self.client.get_open_orders(symbol=sym)
            results = []
            for order in open_orders:
                try:
                    result = self.client.cancel_order(symbol=sym, orderId=order["orderId"])
                    results.append(result)
                except Exception as e:
                    print(f"Error cancelando orden {order['orderId']}: {e}")
            return results
        except Exception as e:
            print(f"Error obteniendo órdenes abiertas: {e}")
            return []


# Alias para compatibilidad
BinanceDataClient = None  # se importa desde src.data si se necesita