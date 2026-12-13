import copy
import threading
import time
import random
import math
import psutil
from datetime import datetime
from typing import Optional

from src.config import DEFAULT_SYMBOLS, INTERVAL, TRADE_QUANTITY, BALANCE_ALLOCATION_PCT
from src.data.binance_client import BinanceDataClient
from src.strategy.ml_strategy import MLStrategy
from src.strategy.enhanced_strategy import EnhancedStrategy, MACrossoverEnhanced
from src.strategy.sentiment import get_analyzer
from src.execution.trade_executor import TradeExecutor
from src.risk.risk_manager import RiskManager, ExitReason
from backend.services.database import add_trade, get_user_by_id, get_user_by_id_with_keys
from backend.services.user_config import load_user_config
from backend.services.metrics import (
    update_bot_status,
    update_pnl,
    update_circuit_breaker,
    record_trade,
    record_signal,
    record_ml_prediction,
    record_ml_error,
    set_binance_connections,
    update_system_metrics,
    update_risk_metrics,
)


class BotRunner:
    def __init__(self, mock_mode: bool = True, dry_run: bool = False):
        self.mock_mode = mock_mode
        self.dry_run = dry_run
        self.running = False
        self.thread = None
        self.user_id = None
        self.config = {}
        self._lock = threading.Lock()
        self.state = {
            "status": "stopped",
            "mock_mode": mock_mode,
            "dry_run": dry_run,
            "symbols": list(DEFAULT_SYMBOLS),
            "current_prices": {},
            "positions": {},
            "signals": {},
            "strategy_details": {},
            "balance": 10000.0,
            "pnl": 0.0,
            "total_pnl": 0.0,
            "total_balance": 10000.0,
            "model_accuracy": None,
            "model_loaded": False,
            "last_update": None,
            "last_trade_id": 0,
            "daily_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "circuit_breaker_triggered": False,
            "max_daily_loss_pct": 5.0,
            "max_total_loss_pct": 10.0,
        }
        self.mock_prices = {}
        self.mock_phases = {}
        self._risk_managers = {}
        self._enhanced_strategies = {}
        self._ma_strategies = {}
        self._ml_strategies = {}
        self._portfolio_manager = None
        self._symbol_weights = {}
        self._price_history = {}

    def set_user(self, user_id: int):
        """Cambia de usuario y recarga la config.

        No destruye el estado si el bot está corriendo con el mismo usuario;
        en ese caso solo recarga la config de forma segura.
        """
        with self._lock:
            same_user = self.user_id == user_id
            self.user_id = user_id
            if not user_id:
                update_bot_status("stopped")
                return

            self.config = load_user_config(user_id)

            if same_user and self.running:
                # Solo refrescar configuración; preservar posiciones y gestores.
                self.state["symbols"] = list(self.config.get("symbols", DEFAULT_SYMBOLS))
                mode = self.config.get("portfolio_allocation_mode", "equal")
                if self._portfolio_manager is not None:
                    self._portfolio_manager.mode = mode
                return

            self._reset_state_for_user()

        update_bot_status("stopped")

    def ensure_user(self, user_id: int):
        """Asocia el usuario sin destrozar el estado si ya es el activo.

        Pensado para endpoints de solo lectura (/status) y el WebSocket.
        """
        with self._lock:
            if user_id and self.user_id == user_id and self.config:
                return
        self.set_user(user_id)

    def prepare_for_start(self):
        """Reinicia el estado del usuario activo antes de arrancar el bot."""
        with self._lock:
            if not self.user_id:
                return
            self.config = load_user_config(self.user_id)
            self._reset_state_for_user()

    def _reset_state_for_user(self):
        """Reinicia estado, gestores y PortfolioManager. Debe llamarse con el lock tomado."""
        self.state["symbols"] = list(self.config.get("symbols", DEFAULT_SYMBOLS))
        alloc_pct = self.config.get("balance_allocation_pct", BALANCE_ALLOCATION_PCT)
        total_balance = 10000.0
        self.state["total_balance"] = total_balance
        self.state["balance"] = total_balance * (alloc_pct / 100.0)
        self.state["initial_balance"] = self.state["balance"]
        self.state["max_daily_loss_pct"] = self.config.get("max_daily_loss_pct", 5.0)
        self.state["max_total_loss_pct"] = self.config.get("max_total_loss_pct", 10.0)
        symbols = self.state["symbols"]
        for s in symbols:
            if s not in self.state["current_prices"]:
                self.state["current_prices"][s] = 0.0
                self.state["positions"][s] = None
                self.state["signals"][s] = {"ma": "HOLD", "ml": "HOLD", "enhanced": "HOLD", "consensus": "HOLD"}
                self.state["strategy_details"][s] = {}
                self.mock_prices[s] = 65000.0 if "BTC" in s else 3500.0 if "ETH" in s else 150.0
                self.mock_phases[s] = random.random() * 6.28
        self._risk_managers.clear()
        self._enhanced_strategies.clear()
        self._ma_strategies.clear()
        self._ml_strategies.clear()
        from src.risk.portfolio_manager import PortfolioManager
        mode = self.config.get("portfolio_allocation_mode", "equal")
        self._portfolio_manager = PortfolioManager(mode=mode)
        self._symbol_weights = {}
        self._price_history = {}

    def _mock_tick(self, symbol: str) -> float:
        phase = self.mock_phases.get(symbol, 0.0)
        price = self.mock_prices.get(symbol, 65000.0)
        phase += 0.1 + random.gauss(0, 0.03)
        noise = random.gauss(0, 50)
        trend = math.sin(phase) * 200
        price += noise + trend * 0.02
        price = max(1000, min(200000, price))
        self.mock_phases[symbol] = phase
        self.mock_prices[symbol] = price
        return round(price, 2)

    def _mock_signal(self):
        ma = random.choices(["BUY", "SELL", "HOLD"], weights=[0.15, 0.1, 0.75])[0]
        ml = random.choices(["BUY", "SELL", "HOLD"], weights=[0.2, 0.15, 0.65])[0]
        enhanced = random.choices(["BUY", "SELL", "HOLD"], weights=[0.18, 0.12, 0.70])[0]
        consensus = ma if ma == ml and ma != "HOLD" else "HOLD"
        return ma, ml, enhanced, consensus

    def _refresh_pnl_and_balance(self):
        unrealized = 0.0
        total_pos_value = 0.0
        for sym, pos in self.state["positions"].items():
            if not pos:
                continue
            price = self.state["current_prices"].get(sym, pos.get("entry", 0))
            qty = pos.get("qty", 0)
            unrealized += (price - pos.get("entry", 0)) * qty
            total_pos_value += price * qty
        self.state["unrealized_pnl"] = unrealized
        self.state["total_pnl"] = self.state["pnl"] + unrealized
        self.state["total_balance"] = self.state["balance"] + total_pos_value

    def _mock_trade_logic(self, symbol: str, price: float, signal: str, qty: float):
        pos = self.state["positions"].get(symbol)
        rm = self._risk_managers.get(symbol)

        if signal == "BUY" and not pos:
            cost = price * qty
            if self.state["balance"] < cost:
                return
            self.state["balance"] -= cost
            self.state["positions"][symbol] = {
                "side": "BUY", "entry": price, "qty": qty,
                "time": datetime.now().isoformat(),
            }
            if rm:
                rm.open_position(price, qty)
            record_trade(symbol, "BUY", "filled")
            if self.user_id:
                tid = add_trade(self.user_id, "BUY", price, qty, "entry", symbol=symbol)
                self.state["last_trade_id"] = tid

        elif signal == "SELL" and pos:
            entry = pos.get("entry", price)
            pnl_pct = (price - entry) / entry * 100
            self.state["balance"] += price * qty
            self.state["pnl"] += (price - entry) * qty
            self.state["daily_pnl"] += (price - entry) * qty
            self.state["positions"][symbol] = None
            if rm:
                rm.close_position(ExitReason.SIGNAL_REVERSAL)
            record_trade(symbol, "SELL", "filled")
            if self.user_id:
                tid = add_trade(self.user_id, "SELL", price, qty, "exit", round(pnl_pct, 2), symbol=symbol)
                self.state["last_trade_id"] = tid

    def _check_circuit_breakers(self) -> bool:
        if self.state["circuit_breaker_triggered"]:
            return True
        
        initial_balance = self.state.get("initial_balance", 10000.0)
        max_daily_loss = self.state.get("max_daily_loss_pct", 5.0) / 100.0
        max_total_loss = self.state.get("max_total_loss_pct", 10.0) / 100.0
        
        daily_loss_pct = abs(self.state["daily_pnl"]) / initial_balance if self.state["daily_pnl"] < 0 else 0
        total_loss_pct = abs(self.state["pnl"]) / initial_balance if self.state["pnl"] < 0 else 0
        
        if daily_loss_pct >= max_daily_loss:
            self.state["circuit_breaker_triggered"] = True
            self.state["status"] = f"circuit_breaker: max daily loss ({max_daily_loss*100:.1f}%) exceeded"
            self._notify_circuit_breaker("max daily loss", daily_loss_pct * 100)
            return True
        
        if total_loss_pct >= max_total_loss:
            self.state["circuit_breaker_triggered"] = True
            self.state["status"] = f"circuit_breaker: max total loss ({max_total_loss*100:.1f}%) exceeded"
            self._notify_circuit_breaker("max total loss", total_loss_pct * 100)
            return True
        
        return False

    def _notify_circuit_breaker(self, reason: str, loss_pct: float):
        email = f"user_{self.user_id}"
        try:
            from backend.workers.tasks import send_circuit_breaker_alert
            send_circuit_breaker_alert.delay(email, reason, round(loss_pct, 2))
        except Exception:
            try:
                from backend.services.notifications import notify_circuit_breaker
                notify_circuit_breaker(email, reason, round(loss_pct, 2))
            except Exception:
                pass

    def _notify_trade(self, symbol: str, side: str, price: float, qty: float, pnl_pct=None):
        email = f"user_{self.user_id}"
        try:
            from backend.workers.tasks import send_trade_notification
            send_trade_notification.delay(email, symbol, side, price, qty, pnl_pct)
        except Exception:
            try:
                from backend.services.notifications import notify_trade
                notify_trade(email, symbol, side, price, qty, pnl_pct)
            except Exception:
                pass

    def _notify_error(self, error: str):
        try:
            from backend.services.notifications import notify_bot_error
            notify_bot_error(f"user_{self.user_id}", error)
        except Exception:
            pass

    def _reconcile_with_exchange(self, data_client: BinanceDataClient):
        """Sincroniza el balance/posiciones reales de Binance (USDT) con el estado.

        Si una posición en estado ya no existe en el exchange, se marca como
        cerrada; si el balance real difiere, se adopta el real. No lanza: si la
        consulta falla, conserva el estado actual.
        """
        try:
            account = data_client.get_account_info()
            balances = account.get("balances") if account else None
            if not balances:
                return

            real = {b["asset"]: float(b["free"]) + float(b["locked"]) for b in balances}

            with self._lock:
                for sym, pos in list(self.state["positions"].items()):
                    if not pos:
                        continue
                    base_asset = sym.replace("USDT", "")
                    held = real.get(base_asset, 0.0)
                    if held <= 0:
                        self.state["positions"][sym] = None

                usdt_balance = real.get("USDT")
                if usdt_balance is not None:
                    self.state["balance"] = usdt_balance
        except Exception as e:
            print(f"Reconciliación con Binance falló: {e}")

    def _portfolio_qty(self, symbol: str, price: float, confidences: dict, base_qty: float) -> float:
        """Cantidad a operar según el modo de asignación de cartera.

        La confianza del modelo escala la cantidad base; el peso de cartera del
        símbolo (volatilidad/confianza) modula la exposición relativa.
        """
        if not self._portfolio_manager or price <= 0:
            return base_qty

        history = self._price_history.get(symbol, [])
        from src.risk.portfolio_manager import PortfolioManager
        volatility = PortfolioManager.compute_volatility(history) if len(history) >= 2 else 0.02

        symbols = list(self.state["symbols"])
        volatilities = {}
        for s in symbols:
            hist = self._price_history.get(s, [])
            volatilities[s] = PortfolioManager.compute_volatility(hist) if len(hist) >= 2 else 0.02

        mode = self._portfolio_manager.mode
        if mode == "equal":
            weight = 1.0 / len(symbols) if symbols else 1.0
        else:
            weights = self._portfolio_manager.compute_weights(symbols, volatilities, confidences)
            self._symbol_weights = weights
            weight = weights.get(symbol, 1.0 / len(symbols) if symbols else 1.0)

        conf = max(float(confidences.get(symbol, 1.0)), 0.1)
        scale = weight * len(symbols) * conf if mode != "equal" else 1.0
        return round(base_qty * max(scale, 0.1), 8)

    def _partial_tp_levels_from_config(self, cfg: dict):
        """Construye los niveles de take-profit parcial desde la config del usuario."""
        levels = []
        for i in (1, 2, 3):
            pct = cfg.get(f"partial_tp{i}_pct")
            frac = cfg.get(f"partial_tp{i}_qty")
            if pct and frac:
                levels.append((float(pct), float(frac)))
        return levels

    def _build_risk_manager(self, symbol: str, cfg: dict, atr: float = None, executor=None) -> RiskManager:
        """Crea un RiskManager con la configuración del usuario (no con defaults)."""
        base_sl = cfg.get("stop_loss_pct", 0.02)
        base_tp = cfg.get("take_profit_pct", 0.03)
        if cfg.get("ai_stop_loss_enabled", False) and atr is not None:
            base_sl = min(max(atr * 1.5, 0.01), 0.05)
            base_tp = min(max(atr * 3, 0.02), 0.08)

        rm = RiskManager(
            trade_executor=executor,
            symbol=symbol,
            stop_loss_pct=base_sl,
            take_profit_pct=base_tp,
            max_position_size=cfg.get("max_position_size", 0.01),
            trailing_stop_pct=cfg.get("trailing_stop_pct", 0.01),
            trailing_activation_pct=cfg.get("trailing_activation_pct", 0.015),
            time_exit_hours=cfg.get("time_exit_hours", 24),
            partial_tp_levels=self._partial_tp_levels_from_config(cfg) or None,
            enable_trailing=cfg.get("enable_trailing", True),
            enable_time_exit=cfg.get("enable_time_exit", True),
            enable_partial_tp=cfg.get("enable_partial_tp", True),
        )
        return rm

    def _refresh_model_metrics(self):
        """Expone en el estado las métricas reales del modelo ML activo."""
        strategy = next(iter(self._ml_strategies.values()), None)
        if strategy is None:
            strategy = MLStrategy()
            default_sym = self.state["symbols"][0] if self.state["symbols"] else "BTCUSDT"
            self._ml_strategies.setdefault(default_sym, strategy)
        metrics = strategy.get_metrics()
        with self._lock:
            self.state["model_loaded"] = metrics["model_loaded"]
            self.state["model_accuracy"] = metrics["model_accuracy"]
            self.state["model_up_recall"] = metrics.get("up_recall")
            self.state["model_up_precision"] = metrics.get("up_precision")
            self.state["model_trained_at"] = metrics.get("trained_at")

    def _round_qty_for(self, executor, symbol: str, qty: float) -> float:
        """Redondea la cantidad al stepSize del símbolo usando los filtros del executor."""
        try:
            filt = executor.filters.ensure(executor.client, symbol)
            if filt is not None:
                return executor.filters.round_quantity(qty, filt.step_size)
        except Exception:
            pass
        return qty

    def _get_or_create_risk_manager(self, symbol: str, cfg: dict, executor, df=None) -> RiskManager:
        """Obtiene el RiskManager del símbolo, creándolo desde la config si falta.

        Aplica stop-loss dinámico si ai_stop_loss_enabled y hay atr_ratio.
        Pasa el executor para stops server-side.
        """
        atr = None
        if df is not None and "atr_ratio" in getattr(df, "columns", []):
            try:
                atr = float(df["atr_ratio"].iloc[-1])
            except (IndexError, TypeError, ValueError):
                atr = None

        rm = self._risk_managers.get(symbol)
        if not rm:
            rm = self._build_risk_manager(symbol, cfg, atr, executor)
            self._risk_managers[symbol] = rm
        elif cfg.get("ai_stop_loss_enabled", False) and atr is not None:
            rm.set_dynamic_levels(min(max(atr * 1.5, 0.01), 0.05), min(max(atr * 3, 0.02), 0.08))
        return rm

    def _close_position_full(self, symbol: str, price: float, reason: ExitReason, qty: float = None):
        """Cierra la posición completa en estado y registra el trade."""
        pos = self.state["positions"].get(symbol)
        if not pos:
            return
        exit_qty = qty if qty is not None else pos.get("qty", 0)
        entry = pos.get("entry", price)
        pnl_pct = (price - entry) / entry * 100
        self.state["balance"] += price * exit_qty
        self.state["pnl"] += (price - entry) * exit_qty
        self.state["daily_pnl"] += (price - entry) * exit_qty
        self.state["positions"][symbol] = None
        if self.user_id:
            tid = add_trade(self.user_id, "SELL", price, exit_qty, reason.value, round(pnl_pct, 2), symbol=symbol)
            self.state["last_trade_id"] = tid

    def _execute_partial_tp(self, symbol: str, price: float, tp_qty: float):
        """Cierra una fracción de la posición (take-profit parcial) manteniendo el resto."""
        pos = self.state["positions"].get(symbol)
        if not pos:
            return
        remaining = pos.get("qty", 0) - tp_qty
        if remaining <= 0:
            return
        entry = pos.get("entry", price)
        pnl_pct = (price - entry) / entry * 100
        self.state["balance"] += price * tp_qty
        self.state["pnl"] += (price - entry) * tp_qty
        self.state["daily_pnl"] += (price - entry) * tp_qty
        self.state["positions"][symbol] = {**pos, "qty": remaining}
        if self.user_id:
            tid = add_trade(self.user_id, "SELL", price, tp_qty, ExitReason.PARTIAL_TP.value, round(pnl_pct, 2), symbol=symbol)
            self.state["last_trade_id"] = tid

    def _process_exits(self, symbol: str, price: float, exits, qty: float, rm: RiskManager):
        """Aplica las salidas devueltas por check_all_exits.

        El cierre completo usa la cantidad real de la posición; el partial TP
        cierra la fracción configurada y mantiene el resto abierto.
        """
        for reason, _msg, frac in exits:
            if reason in (ExitReason.STOP_LOSS, ExitReason.TRAILING_STOP,
                          ExitReason.TAKE_PROFIT, ExitReason.TIME_EXIT):
                pos = self.state["positions"].get(symbol)
                if pos:
                    self._close_position_full(symbol, price, reason)
                    rm.close_position(reason)
            elif reason == ExitReason.PARTIAL_TP:
                pos = self.state["positions"].get(symbol)
                if pos and frac:
                    tp_qty = round(pos.get("qty", 0) * frac, 8)
                    if tp_qty > 0:
                        self._execute_partial_tp(symbol, price, tp_qty)

    def _run_mock(self):
        with self._lock:
            self.state["status"] = "running"
            self.state["circuit_breaker_triggered"] = False
        update_bot_status("running")
        set_binance_connections(True, True)
        self._refresh_model_metrics()
        while self.running:
            with self._lock:
                symbols = list(self.state["symbols"])
            if not symbols:
                time.sleep(2)
                continue
            with self._lock:
                if self._check_circuit_breakers():
                    update_bot_status("circuit_breaker")
                    self.running = False
                    break
                for sym in symbols:
                    price = self._mock_tick(sym)
                    ma_sig, ml_sig, enh_sig, consensus = self._mock_signal()
                    self.state["current_prices"][sym] = price
                    self.state["signals"][sym] = {
                        "ma": ma_sig, "ml": ml_sig, "enhanced": enh_sig, "consensus": consensus
                    }
                    record_signal(sym, ma_sig)
                    record_signal(sym, ml_sig)
                    record_signal(sym, enh_sig)
                    record_ml_prediction(sym, ml_sig)
                    qty = self.config.get("trade_quantity", TRADE_QUANTITY)
                    rm = self._get_or_create_risk_manager(sym, self.config, None)
                    self._mock_trade_logic(sym, price, consensus, qty)

                    if rm and rm.has_position():
                        exits = rm.check_all_exits(price)
                        self._process_exits(sym, price, exits, qty, rm)

                self._refresh_pnl_and_balance()
                pnl_by_symbol = {}
                for sym, pos in self.state["positions"].items():
                    if pos:
                        entry = pos.get("entry", 0)
                        qty = pos.get("qty", 0)
                        current = self.state["current_prices"].get(sym, entry)
                        pnl_by_symbol[sym] = (current - entry) * qty
                update_pnl(self.state["total_pnl"], pnl_by_symbol)
                update_circuit_breaker(
                    (abs(self.state["daily_pnl"]) / self.state.get("initial_balance", 10000.0)) * 100 if self.state["daily_pnl"] < 0 else 0,
                    (abs(self.state["pnl"]) / self.state.get("initial_balance", 10000.0)) * 100 if self.state["pnl"] < 0 else 0
                )
                update_system_metrics(psutil.cpu_percent(), psutil.virtual_memory().percent)
                self.state["last_update"] = datetime.now().isoformat()
            time.sleep(2)
        update_bot_status("stopped")
        set_binance_connections(False, False)

    def _run_live(self):
        try:
            user = get_user_by_id_with_keys(self.user_id) if self.user_id else None
            if not user or not user.binance_api_key or not user.binance_api_secret:
                self.state["status"] = "error: API keys no configuradas"
                update_bot_status("error")
                return

            api_key = user.binance_api_key
            api_secret = user.binance_api_secret

            cfg = self.config
            data_client = BinanceDataClient(api_key=api_key, api_secret=api_secret)

            for sym in self.state["symbols"]:
                if sym not in self._ma_strategies:
                    self._ma_strategies[sym] = MACrossoverEnhanced(
                        fast_period=cfg.get("ma_fast_period", 9),
                        slow_period=cfg.get("ma_slow_period", 21),
                    )
                if sym not in self._ml_strategies:
                    self._ml_strategies[sym] = MLStrategy(
                        confidence_threshold=cfg.get("ml_confidence_threshold", 0.55),
                    )
                if sym not in self._enhanced_strategies:
                    self._enhanced_strategies[sym] = EnhancedStrategy(
                        theil_window=cfg.get("theil_window", 20),
                        ema_fast=cfg.get("ema_fast", 9),
                        ema_slow=cfg.get("ema_slow", 21),
                        rsi_period=cfg.get("rsi_period", 14),
                        atr_period=cfg.get("atr_period", 14),
                    )

            executor = TradeExecutor(api_key=api_key, api_secret=api_secret, dry_run=self.dry_run)
            set_binance_connections(True, True)
            self._refresh_model_metrics()
            self._reconcile_with_exchange(data_client)

            with self._lock:
                self.state["status"] = "running"
                self.state["circuit_breaker_triggered"] = False
            update_bot_status("running")

            loop_count = 0
            while self.running:
                symbols = list(self.state["symbols"])
                if not symbols:
                    time.sleep(10)
                    continue

                with self._lock:
                    if self._check_circuit_breakers():
                        update_bot_status("circuit_breaker")
                        self.running = False
                        break

                for sym in symbols:
                    df = data_client.fetch_klines(sym, cfg.get("interval", "1h"))
                    if df.empty:
                        continue

                    ma_signal = self._ma_strategies[sym].generate_signal(df)
                    ml_signal = self._ml_strategies[sym].generate_signal(df)
                    enhanced_result = self._enhanced_strategies[sym].generate_signal(df)

                    record_signal(sym, ma_signal)
                    record_signal(sym, ml_signal)
                    record_signal(sym, enhanced_result.signal)
                    record_ml_prediction(sym, ml_signal)

                    consensus_signals = [ma_signal, ml_signal, enhanced_result.signal]
                    buy_votes = consensus_signals.count("BUY")
                    sell_votes = consensus_signals.count("SELL")
                    if buy_votes >= 2:
                        consensus = "BUY"
                    elif sell_votes >= 2:
                        consensus = "SELL"
                    else:
                        consensus = "HOLD"

                    sentiment_info = {}
                    if cfg.get("sentiment_enabled", True):
                        try:
                            analyzer = get_analyzer()
                            adjusted, reason = analyzer.filter_signal(sym, consensus)
                            sentiment_info = analyzer.get_sentiment(sym)
                            if adjusted != consensus:
                                sentiment_info["filtered_from"] = consensus
                                sentiment_info["filter_reason"] = reason
                                consensus = adjusted
                        except Exception:
                            pass

                    price = executor.get_symbol_price(sym)
                    if price == 0.0:
                        continue

                    with self._lock:
                        self.state["current_prices"][sym] = price
                        self.state["signals"][sym] = {
                            "ma": ma_signal,
                            "ml": ml_signal,
                            "enhanced": enhanced_result.signal,
                            "consensus": consensus,
                        }
                        self.state["strategy_details"][sym] = enhanced_result.details
                        if sentiment_info:
                            self.state["strategy_details"][sym] = {
                                **enhanced_result.details,
                                "sentiment": sentiment_info,
                            }
                        hist = self._price_history.setdefault(sym, [])
                        hist.append(price)
                        if len(hist) > 60:
                            del hist[:-60]

                    rm = self._get_or_create_risk_manager(sym, cfg, executor, df)

                    base_qty = cfg.get("trade_quantity", TRADE_QUANTITY)
                    confidences = {}
                    for s in symbols:
                        det = self.state["strategy_details"].get(s, {})
                        conf = det.get("confidence")
                        signals = self.state["signals"].get(s, {})
                        if conf is None:
                            conf = 0.6 if signals.get("consensus") == "BUY" else 0.4
                        confidences[s] = float(conf)
                    qty = self._portfolio_qty(sym, price, confidences, base_qty)

                    if rm.has_position():
                        exits = rm.check_all_exits(price)
                        pos = self.state["positions"].get(sym)

                        for reason, msg, frac in exits:
                            if reason in (ExitReason.STOP_LOSS, ExitReason.TRAILING_STOP,
                                          ExitReason.TAKE_PROFIT, ExitReason.TIME_EXIT):
                                if pos:
                                    exit_qty = pos.get("qty", qty)
                                    result = executor.execute_order("SELL", exit_qty, sym)
                                    if not result.ok:
                                        self._notify_error(
                                            f"Venta {sym} rechazada por Binance ({reason.value}): {result.error}. "
                                            f"Posición se mantiene abierta."
                                        )
                                        continue
                                    fill_price = result.avg_price or price
                                    fill_qty = result.filled_qty or exit_qty
                                    pnl_pct = (fill_price - pos.get("entry", fill_price)) / pos.get("entry", fill_price) * 100
                                    with self._lock:
                                        self.state["balance"] += fill_price * fill_qty
                                        self.state["pnl"] += (fill_price - pos.get("entry", fill_price)) * fill_qty
                                        self.state["daily_pnl"] += (fill_price - pos.get("entry", fill_price)) * fill_qty
                                        self.state["positions"][sym] = None
                                    rm.close_position(reason)
                                    if self.user_id:
                                        tid = add_trade(self.user_id, "SELL", fill_price, fill_qty, reason.value, round(pnl_pct, 2), symbol=sym)
                                        self.state["last_trade_id"] = tid

                            elif reason == ExitReason.PARTIAL_TP:
                                if pos and frac:
                                    tp_qty = self._round_qty_for(executor, sym, pos.get("qty", 0) * frac)
                                    if tp_qty > 0:
                                        result = executor.execute_order("SELL", tp_qty, sym)
                                        if not result.ok:
                                            self._notify_error(
                                                f"Venta parcial {sym} rechazada por Binance: {result.error}. "
                                                f"Posición se mantiene abierta."
                                            )
                                            continue
                                        fill_price = result.avg_price or price
                                        fill_qty = result.filled_qty or tp_qty
                                        pnl_pct = (fill_price - pos.get("entry", fill_price)) / pos.get("entry", fill_price) * 100
                                        with self._lock:
                                            self.state["balance"] += fill_price * fill_qty
                                            self.state["pnl"] += (fill_price - pos.get("entry", fill_price)) * fill_qty
                                            self.state["daily_pnl"] += (fill_price - pos.get("entry", fill_price)) * fill_qty
                                            self.state["positions"][sym] = {**pos, "qty": pos.get("qty", 0) - fill_qty}
                                        if self.user_id:
                                            tid = add_trade(self.user_id, "SELL", fill_price, fill_qty, ExitReason.PARTIAL_TP.value, round(pnl_pct, 2), symbol=sym)
                                            self.state["last_trade_id"] = tid

                    elif consensus == "BUY":
                        if not rm.has_position() and rm.open_position(price, qty):
                            result = executor.execute_order("BUY", qty, sym)
                            if not result.ok:
                                rm.close_position(ExitReason.MANUAL)
                                self._notify_error(
                                    f"Compra {sym} rechazada por Binance: {result.error}. "
                                    f"No se abrió posición."
                                )
                                continue
                            fill_price = result.avg_price or price
                            fill_qty = result.filled_qty or qty
                            record_trade(sym, "BUY", "filled")
                            with self._lock:
                                self.state["positions"][sym] = {
                                    "side": "BUY", "entry": fill_price, "qty": fill_qty,
                                    "time": datetime.now().isoformat(),
                                }
                            if self.user_id:
                                tid = add_trade(self.user_id, "BUY", fill_price, fill_qty, "entry", symbol=sym)
                                self.state["last_trade_id"] = tid
                            self._notify_trade(sym, "BUY", fill_price, fill_qty, None)

                    elif consensus == "SELL" and rm.has_position():
                        pos = self.state["positions"].get(sym)
                        if pos:
                            exit_qty = pos.get("qty", qty)
                            result = executor.execute_order("SELL", exit_qty, sym)
                            if not result.ok:
                                self._notify_error(
                                    f"Venta {sym} rechazada por Binance (señal): {result.error}. "
                                    f"Posición se mantiene abierta."
                                )
                                continue
                            fill_price = result.avg_price or price
                            fill_qty = result.filled_qty or exit_qty
                            record_trade(sym, "SELL", "filled")
                            pnl_pct = (fill_price - pos.get("entry", fill_price)) / pos.get("entry", fill_price) * 100
                            self.state["balance"] += fill_price * fill_qty
                            self.state["pnl"] += (fill_price - pos.get("entry", fill_price)) * fill_qty
                            self.state["daily_pnl"] += (fill_price - pos.get("entry", fill_price)) * fill_qty
                            with self._lock:
                                self.state["positions"][sym] = None
                            rm.close_position(ExitReason.SIGNAL_REVERSAL)
                            if self.user_id:
                                tid = add_trade(self.user_id, "SELL", fill_price, fill_qty, "exit", round(pnl_pct, 2), symbol=sym)
                                self.state["last_trade_id"] = tid
                            self._notify_trade(sym, "SELL", fill_price, fill_qty, round(pnl_pct, 2))

                    with self._lock:
                        self._refresh_pnl_and_balance()
                        pnl_by_symbol = {}
                        for s, p in self.state["positions"].items():
                            if p:
                                entry = p.get("entry", 0)
                                q = p.get("qty", 0)
                                current = self.state["current_prices"].get(s, entry)
                                pnl_by_symbol[s] = (current - entry) * q
                        update_pnl(self.state["total_pnl"], pnl_by_symbol)
                        update_circuit_breaker(
                            (abs(self.state["daily_pnl"]) / self.state.get("initial_balance", 10000.0)) * 100 if self.state["daily_pnl"] < 0 else 0,
                            (abs(self.state["pnl"]) / self.state.get("initial_balance", 10000.0)) * 100 if self.state["pnl"] < 0 else 0
                        )
                        update_system_metrics(psutil.cpu_percent(), psutil.virtual_memory().percent)

                with self._lock:
                    self.state["last_update"] = datetime.now().isoformat()
                loop_count += 1
                if loop_count % 5 == 0:
                    self._reconcile_with_exchange(data_client)
                time.sleep(60)
        except Exception as e:
            with self._lock:
                self.state["status"] = f"error: {e}"
            update_bot_status("error")
            self._notify_error(str(e))
        finally:
            set_binance_connections(False, False)
            update_bot_status("stopped")

    def _run_loop(self):
        if self.mock_mode:
            self._run_mock()
        else:
            self._run_live()

    def start(self):
        if self.running:
            return
        self.running = True
        self.thread = threading.Thread(target=self._run_loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        self.state["status"] = "stopped"

    def _update_state(self, **kwargs):
        with self._lock:
            self.state.update(kwargs)

    def _get_state_copy(self):
        with self._lock:
            return copy.deepcopy(self.state)

    def get_state(self):
        s = self._get_state_copy()
        first_sym = s["symbols"][0] if s["symbols"] else "BTCUSDT"
        s["current_price"] = s["current_prices"].get(first_sym, 0.0)
        s["position"] = s["positions"].get(first_sym)
        sig = s["signals"].get(first_sym, {})
        s["ma_signal"] = sig.get("ma", "HOLD")
        s["ml_signal"] = sig.get("ml", "HOLD")
        s["enhanced_signal"] = sig.get("enhanced", "HOLD")
        s["last_signal"] = sig.get("consensus", "HOLD")
        try:
            from backend.core.config import funding_runner
            s["funding"] = funding_runner.get_state()
        except Exception:
            s["funding"] = None
        return s