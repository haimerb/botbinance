from datetime import datetime, timedelta, date
from typing import Optional, List, Tuple
from dataclasses import dataclass, field
from enum import Enum

from src.config import (
    RISK_STOP_LOSS_SERVER,
    RISK_MAX_POSITION_PCT,
    RISK_MAX_DD_DAILY_PCT,
    RISK_MAX_CONSECUTIVE_LOSSES,
    RISK_CAPITAL_TOTAL,
)


class ExitReason(Enum):
    STOP_LOSS = "stop_loss"
    TAKE_PROFIT = "take_profit"
    TRAILING_STOP = "trailing_stop"
    TIME_EXIT = "time_exit"
    PARTIAL_TP = "partial_tp"
    SIGNAL_REVERSAL = "signal_reversal"
    MANUAL = "manual"
    CIRCUIT_BREAKER_DD = "circuit_breaker_dd"
    CIRCUIT_BREAKER_LOSSES = "circuit_breaker_losses"
    POSITION_SIZE_LIMIT = "position_size_limit"


@dataclass
class Position:
    side: str
    entry_price: float
    quantity: float
    entry_time: datetime
    highest_price: float = 0.0
    lowest_price: float = 0.0
    partial_exits: List[Tuple[float, float, ExitReason]] = field(default_factory=list)
    trailing_stop_price: Optional[float] = None
    take_profit_levels: List[Tuple[float, float]] = field(default_factory=list)
    # Server-side order IDs
    stop_loss_order_id: Optional[int] = None
    take_profit_order_id: Optional[int] = None


@dataclass
class RiskState:
    """Estado persistente de riesgo (se resetea al reiniciar)."""
    daily_pnl: float = 0.0
    consecutive_losses: int = 0
    last_reset_date: date = field(default_factory=date.today)
    circuit_breaker_active: bool = False


class RiskManager:
    def __init__(
        self,
        trade_executor=None,
        symbol: str = "BTCUSDT",
        stop_loss_pct: float = 0.02,
        take_profit_pct: float = 0.03,
        max_position_size: float = 0.01,
        trailing_stop_pct: float = 0.01,
        trailing_activation_pct: float = 0.015,
        time_exit_hours: int = 24,
        partial_tp_levels: List[Tuple[float, float]] = None,
        enable_trailing: bool = True,
        enable_time_exit: bool = True,
        enable_partial_tp: bool = True,
        # Strict params from env
        stop_loss_server: bool = RISK_STOP_LOSS_SERVER,
        max_position_pct: float = RISK_MAX_POSITION_PCT,
        max_dd_daily_pct: float = RISK_MAX_DD_DAILY_PCT,
        max_consecutive_losses: int = RISK_MAX_CONSECUTIVE_LOSSES,
        capital_total: float = RISK_CAPITAL_TOTAL,
    ):
        self.executor = trade_executor
        self.symbol = symbol

        # Base params
        self.base_stop_loss_pct = stop_loss_pct
        self.base_take_profit_pct = take_profit_pct
        self.max_position_size = max_position_size

        self.trailing_stop_pct = trailing_stop_pct
        self.trailing_activation_pct = trailing_activation_pct
        self.time_exit_hours = time_exit_hours
        self.partial_tp_levels = partial_tp_levels or [
            (0.01, 0.3),
            (0.02, 0.3),
            (0.03, 0.4),
        ]
        self.enable_trailing = enable_trailing
        self.enable_time_exit = enable_time_exit
        self.enable_partial_tp = enable_partial_tp

        # Strict risk params
        self.stop_loss_server = stop_loss_server
        self.max_position_pct = max_position_pct / 100.0  # convert % to decimal
        self.max_dd_daily_pct = max_dd_daily_pct / 100.0
        self.max_consecutive_losses = max_consecutive_losses
        self.capital_total = capital_total

        # Dynamic levels
        self.stop_loss_pct = stop_loss_pct
        self.take_profit_pct = take_profit_pct

        # State
        self.position: Optional[Position] = None
        self.state = RiskState()

    def _reset_daily_if_needed(self):
        """Resetea contadores diarios si cambió el día."""
        today = date.today()
        if self.state.last_reset_date != today:
            self.state.daily_pnl = 0.0
            self.state.consecutive_losses = 0
            self.state.last_reset_date = today
            self.state.circuit_breaker_active = False
            print(f"[RISK] Daily reset: nuevo día {today}")

    def _check_circuit_breakers(self) -> Optional[ExitReason]:
        """Verifica circuit breakers. Returns ExitReason si activo, None si no."""
        self._reset_daily_if_needed()

        # Daily DD circuit breaker
        if self.state.daily_pnl <= -self.capital_total * self.max_dd_daily_pct:
            self.state.circuit_breaker_active = True
            print(f"[RISK] CIRCUIT BREAKER: Daily DD limit hit ({self.state.daily_pnl:.4f} USD <= -{self.capital_total * self.max_dd_daily_pct:.4f} USD)")
            return ExitReason.CIRCUIT_BREAKER_DD

        # Consecutive losses circuit breaker
        if self.state.consecutive_losses >= self.max_consecutive_losses:
            self.state.circuit_breaker_active = True
            print(f"[RISK] CIRCUIT BREAKER: Max consecutive losses ({self.state.consecutive_losses} >= {self.max_consecutive_losses})")
            return ExitReason.CIRCUIT_BREAKER_LOSSES

        return None

    def can_open_position(self, quantity: float, entry_price: float) -> Tuple[bool, Optional[ExitReason]]:
        """Verifica si se puede abrir una posición nueva."""
        # Circuit breakers
        cb = self._check_circuit_breakers()
        if cb:
            return False, cb

        # Position size limit: both absolute max_position_size and % of capital
        max_qty_abs = self.max_position_size
        max_qty_pct = (self.capital_total * self.max_position_pct) / entry_price
        max_qty = min(max_qty_abs, max_qty_pct)

        if quantity > max_qty:
            print(f"[RISK] Position size limit: {quantity:.6f} > {max_qty:.6f} (abs={max_qty_abs:.6f}, pct={max_qty_pct:.6f})")
            return False, ExitReason.POSITION_SIZE_LIMIT

        return True, None

    def open_position(self, price: float, quantity: float) -> bool:
        """Abre posición y coloca stops server-side si habilitado."""
        if self.position is not None:
            return False

        can_open, reason = self.can_open_position(quantity, price)
        if not can_open:
            return False

        self.position = Position(
            side="BUY",
            entry_price=price,
            quantity=quantity,
            entry_time=datetime.now(),
            highest_price=price,
            lowest_price=price,
        )

        # Partial TP levels
        if self.enable_partial_tp:
            self.position.take_profit_levels = [
                (price * (1 + pct), qty_pct)
                for pct, qty_pct in self.partial_tp_levels
            ]

        # Place server-side stops if enabled
        if self.stop_loss_server and self.executor:
            self._place_server_stops(price, quantity)

        print(f"[RISK] Position opened: {quantity:.6f} @ {price:.2f} (SL server: {self.stop_loss_server})")
        return True

    def _place_server_stops(self, entry_price: float, quantity: float):
        """Coloca STOP_LOSS_LIMIT y TAKE_PROFIT_LIMIT en el exchange."""
        if not self.executor:
            print("[RISK] WARNING: No executor available for server-side stops")
            return

        # Stop loss: SELL cuando precio cae
        sl_price = entry_price * (1 - self.stop_loss_pct)
        sl_limit = sl_price * 0.999  # límite ligeramente peor para asegurar fill

        # Take profit: SELL cuando precio sube
        tp_price = entry_price * (1 + self.take_profit_pct)
        tp_limit = tp_price * 1.001

        print(f"[RISK] Placing server-side stops: SL={sl_price:.2f} (limit={sl_limit:.2f}), TP={tp_price:.2f} (limit={tp_limit:.2f})")

        # Place stop loss
        sl_result = self.executor.place_stop_loss(
            side="SELL",
            quantity=quantity,
            stop_price=sl_price,
            limit_price=sl_limit,
            symbol=self.symbol,
        )
        if sl_result.ok:
            self.position.stop_loss_order_id = sl_result.order_id
            print(f"[RISK] Stop loss order placed: ID={sl_result.order_id}")
        else:
            print(f"[RISK] ERROR placing stop loss: {sl_result.error}")

        # Place take profit
        tp_result = self.executor.place_take_profit(
            side="SELL",
            quantity=quantity,
            stop_price=tp_price,
            limit_price=tp_limit,
            symbol=self.symbol,
        )
        if tp_result.ok:
            self.position.take_profit_order_id = tp_result.order_id
            print(f"[RISK] Take profit order placed: ID={tp_result.order_id}")
        else:
            print(f"[RISK] ERROR placing take profit: {tp_result.error}")

    def _cancel_server_stops(self):
        """Cancela stops server-side pendientes."""
        if self.executor and self.position:
            if self.position.stop_loss_order_id or self.position.take_profit_order_id:
                self.executor.cancel_all_open_orders(self.symbol)
                print(f"[RISK] Cancelled server-side stops for {self.symbol}")

    def close_position(self, reason: ExitReason = ExitReason.MANUAL) -> Optional[Position]:
        """Cierra posición y cancela stops server-side."""
        closed = self.position
        if closed:
            self._cancel_server_stops()

            # Record PnL for circuit breaker
            if self.executor:
                # Approximate PnL based on current price vs entry
                current_price = self.executor.get_symbol_price(self.symbol)
                if current_price > 0:
                    pnl = (current_price - closed.entry_price) * closed.quantity
                    self.state.daily_pnl += pnl
                    if pnl < 0:
                        self.state.consecutive_losses += 1
                        print(f"[RISK] Loss recorded: {pnl:.4f} USD (consecutive: {self.state.consecutive_losses})")
                    else:
                        self.state.consecutive_losses = 0
                        print(f"[RISK] Profit recorded: {pnl:.4f} USD (consecutive reset)")

        self.position = None
        return closed

    def check_stop_loss(self, current_price: float) -> bool:
        if self.position is None:
            return False
        loss_pct = (self.position.entry_price - current_price) / self.position.entry_price
        if loss_pct >= self.stop_loss_pct:
            return True
        return False

    def check_take_profit(self, current_price: float) -> bool:
        if self.position is None:
            return False
        gain_pct = (current_price - self.position.entry_price) / self.position.entry_price
        if gain_pct >= self.take_profit_pct:
            return True
        return False

    def check_trailing_stop(self, current_price: float) -> bool:
        if self.position is None or not self.enable_trailing:
            return False

        self.position.highest_price = max(self.position.highest_price, current_price)
        self.position.lowest_price = min(self.position.lowest_price, current_price)

        gain_pct = (current_price - self.position.entry_price) / self.position.entry_price

        if gain_pct >= self.trailing_activation_pct:
            new_trailing = current_price * (1 - self.trailing_stop_pct)
            if (self.position.trailing_stop_price is None or
                    new_trailing > self.position.trailing_stop_price):
                self.position.trailing_stop_price = new_trailing

            if current_price <= self.position.trailing_stop_price:
                return True

        return False

    def check_time_exit(self) -> bool:
        if self.position is None or not self.enable_time_exit:
            return False
        elapsed = datetime.now() - self.position.entry_time
        return elapsed >= timedelta(hours=self.time_exit_hours)

    def check_partial_take_profit(self, current_price: float) -> List[Tuple[float, float, ExitReason]]:
        if self.position is None or not self.enable_partial_tp:
            return []

        executed = []
        remaining_levels = []

        for tp_price, tp_frac in self.position.take_profit_levels:
            if current_price >= tp_price:
                executed.append((tp_price, tp_frac, ExitReason.PARTIAL_TP))
            else:
                remaining_levels.append((tp_price, tp_frac))

        self.position.take_profit_levels = remaining_levels
        return executed

    def check_all_exits(self, current_price: float) -> List[Tuple[ExitReason, str, Optional[float]]]:
        """Lista de salidas como (reason, mensaje, fracción)."""
        exits = []

        # Circuit breakers first
        cb = self._check_circuit_breakers()
        if cb:
            exits.append((cb, f"Circuit breaker: {cb.value}", None))

        if self.check_stop_loss(current_price):
            exits.append((ExitReason.STOP_LOSS, f"Stop loss hit at {current_price:.2f}", None))

        if self.check_trailing_stop(current_price):
            exits.append((ExitReason.TRAILING_STOP, f"Trailing stop hit at {current_price:.2f}", None))

        if self.check_time_exit():
            exits.append((ExitReason.TIME_EXIT, f"Time exit after {self.time_exit_hours}h", None))

        if self.check_take_profit(current_price):
            exits.append((ExitReason.TAKE_PROFIT, f"Take profit hit at {current_price:.2f}", None))

        partials = self.check_partial_take_profit(current_price)
        for tp_price, tp_frac, reason in partials:
            exits.append((reason, f"Partial TP at {tp_price:.2f} for {tp_frac:.0%}", tp_frac))

        return exits

    def set_dynamic_levels(self, stop_loss_pct: float, take_profit_pct: float):
        self.stop_loss_pct = stop_loss_pct
        self.take_profit_pct = take_profit_pct

    def has_position(self) -> bool:
        return self.position is not None

    def get_position_info(self) -> Optional[dict]:
        if self.position is None:
            return None
        return {
            "side": self.position.side,
            "entry_price": self.position.entry_price,
            "quantity": self.position.quantity,
            "entry_time": self.position.entry_time.isoformat(),
            "highest_price": self.position.highest_price,
            "lowest_price": self.position.lowest_price,
            "trailing_stop": self.position.trailing_stop_price,
            "remaining_tp_levels": len(self.position.take_profit_levels),
            "stop_loss_order_id": self.position.stop_loss_order_id,
            "take_profit_order_id": self.position.take_profit_order_id,
            "daily_pnl": self.state.daily_pnl,
            "consecutive_losses": self.state.consecutive_losses,
            "circuit_breaker": self.state.circuit_breaker_active,
        }

    def get_risk_summary(self) -> dict:
        """Resumen completo de estado de riesgo."""
        return {
            "has_position": self.has_position(),
            "capital_total": self.capital_total,
            "max_position_pct": self.max_position_pct * 100,
            "max_dd_daily_pct": self.max_dd_daily_pct * 100,
            "max_consecutive_losses": self.max_consecutive_losses,
            "stop_loss_server": self.stop_loss_server,
            "state": {
                "daily_pnl": self.state.daily_pnl,
                "consecutive_losses": self.state.consecutive_losses,
                "circuit_breaker_active": self.state.circuit_breaker_active,
            },
            "position": self.get_position_info(),
        }