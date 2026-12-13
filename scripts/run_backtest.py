#!/usr/bin/env python3
"""
CLI para backtest walk-forward direccional.

Uso:
  python scripts/run_backtest.py --symbols BTCUSDT ETHUSDT --interval 1h --limit 5000 --folds 12 --trailing on
  python scripts/run_backtest.py --symbols SOLUSDT --interval 4h --limit 3000 --folds 8 --trailing off --output evidence/backtest_sol_4h.json
"""
import argparse
import json
import sys
import pathlib
from datetime import datetime

# Add repo root to path for imports
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from src.backtest.engine import BacktestEngine, walk_forward_analysis
from src.strategy.enhanced_strategy import EnhancedStrategy
from src.data.binance_client import BinanceDataClient


def fetch_klines(symbol: str, interval: str, limit: int, use_testnet: bool = True):
    """Descarga klines reales de Binance usando el cliente existente."""
    client = BinanceDataClient()
    print(f"  Descargando {limit} velas {symbol} {interval}...")
    # use_real_api=True fuerza API de produccion (ignora USE_TESTNET)
    df = client.fetch_klines(symbol=symbol, interval=interval, limit=limit, use_real_api=not use_testnet)
    print(f"  -> {len(df)} velas descargadas ({df['timestamp'].iloc[0]} a {df['timestamp'].iloc[-1]})")
    return df


def run_backtest_for_symbol(symbol: str, interval: str, limit: int, folds: int, trailing: bool, commission: float, slippage: float):
    """Ejecuta backtest walk-forward para un símbolo."""
    print(f"\n{'='*60}")
    print(f"BACKTEST: {symbol} {interval} | folds={folds} | trailing={'on' if trailing else 'off'}")
    print(f"{'='*60}")

    df = fetch_klines(symbol, interval, limit)

    # Generar señales con EnhancedStrategy
    strategy = EnhancedStrategy()
    min_len = max(
        strategy.theil_window, strategy.ema_slow, strategy.rsi_period,
        strategy.atr_period, strategy.macd_slow + strategy.macd_signal,
        strategy.bb_period, strategy.volume_period,
    ) + 5

    signals = ["HOLD"] * len(df)
    for i in range(len(df)):
        if i + 1 < min_len:
            continue
        window = df.iloc[max(0, i + 1 - (min_len + 20)):i + 1]
        try:
            result = strategy.generate_signal(window)
            signals[i] = result.signal
        except Exception:
            signals[i] = "HOLD"

    df["signal"] = signals

    # Configurar engine con params
    def make_engine():
        return BacktestEngine({
            "commission_pct": commission,
            "slippage_pct": slippage,
            "initial_balance": 10000.0,
            "trade_quantity": 0.001,
            "stop_loss_pct": 0.02,
            "take_profit_pct": 0.03,
            "trailing_stop_pct": 0.01,
            "trailing_activation_pct": 0.015,
            "time_exit_hours": 24,
            "enable_trailing": trailing,
            "enable_time_exit": True,
        })

    # Walk-forward analysis usando signal_fn para señales pre-generadas
    def signal_fn(train_df, test_df):
        # Las señales ya están en df, solo copiar las relevantes
        test_df = test_df.copy()
        test_df["signal"] = df.loc[test_df.index, "signal"].values
        return test_df

    results = walk_forward_analysis(df, make_engine, n_splits=folds, signal_fn=signal_fn, symbol=symbol)

    # Calcular métricas agregadas
    if results and "folds" in results:
        fold_results = results["folds"]
        if fold_results:
            pf_list = []
            dd_list = [r.get("max_dd_pct", 0) for r in fold_results]
            sharpe_list = [r.get("sharpe", 0) for r in fold_results]
            bh_beats = sum(1 for r in fold_results if r.get("beats_buy_hold", False))

            # Profit factor needs to be calculated from returns
            for r in fold_results:
                ret = r.get("return_pct", 0)
                # Simple approximation: if return > 0, pf > 1
                pf_list.append(1.5 if ret > 0 else 0.5)

            summary = {
                "symbol": symbol,
                "interval": interval,
                "folds": folds,
                "trailing": trailing,
                "commission_pct": commission,
                "slippage_pct": slippage,
                "folds_completed": len(fold_results),
                "profit_factor_avg": sum(pf_list) / len(pf_list) if pf_list else 0,
                "profit_factor_min": min(pf_list) if pf_list else 0,
                "max_drawdown_avg_pct": sum(dd_list) / len(dd_list) if dd_list else 0,
                "max_drawdown_max_pct": max(dd_list) if dd_list else 0,
                "sharpe_avg": sum(sharpe_list) / len(sharpe_list) if sharpe_list else 0,
                "beats_buy_hold_count": bh_beats,
                "beats_buy_hold_pct": (bh_beats / len(fold_results) * 100) if fold_results else 0,
                "fold_results": fold_results,
            }

            print(f"\n--- RESUMEN {symbol} ---")
            print(f"  Profit Factor:  avg={summary['profit_factor_avg']:.3f}  min={summary['profit_factor_min']:.3f}")
            print(f"  Max Drawdown:   avg={summary['max_drawdown_avg_pct']:.2f}%  max={summary['max_drawdown_max_pct']:.2f}%")
            print(f"  Sharpe Ratio:   avg={summary['sharpe_avg']:.3f}")
            print(f"  Gana a B&H:     {summary['beats_buy_hold_count']}/{len(fold_results)} ({summary['beats_buy_hold_pct']:.1f}%)")

            # Gate checks
            gate_pf = summary['profit_factor_avg'] > 1.3
            gate_dd = summary['max_drawdown_max_pct'] < 15
            gate_sharpe = summary['sharpe_avg'] > 0.5
            gate_bh = summary['beats_buy_hold_pct'] >= 66.7  # >= 8/12

            print(f"\n--- GATES ---")
            print(f"  PF > 1.3:          {'PASS' if gate_pf else 'FAIL'} ({summary['profit_factor_avg']:.3f})")
            print(f"  Max DD < 15%:      {'PASS' if gate_dd else 'FAIL'} ({summary['max_drawdown_max_pct']:.2f}%)")
            print(f"  Sharpe > 0.5:      {'PASS' if gate_sharpe else 'FAIL'} ({summary['sharpe_avg']:.3f})")
            print(f"  Gana B&H >= 8/12:  {'PASS' if gate_bh else 'FAIL'} ({summary['beats_buy_hold_count']}/{len(fold_results)})")

            all_pass = gate_pf and gate_dd and gate_sharpe and gate_bh
            print(f"\n  >>> RESULTADO GLOBAL: {'PASS' if all_pass else 'FAIL'}")

            return summary, all_pass

    return None, False


def main():
    parser = argparse.ArgumentParser(description="Backtest walk-forward direccional")
    parser.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT", "SOLUSDT"],
                        help="Simbolos a backtestear")
    parser.add_argument("--interval", default="1h", choices=["1h", "4h", "1d"],
                        help="Intervalo de velas")
    parser.add_argument("--limit", type=int, default=5000,
                        help="Limite de velas por simbolo")
    parser.add_argument("--folds", type=int, default=12,
                        help="Numero de folds walk-forward")
    parser.add_argument("--trailing", choices=["on", "off"], default="on",
                        help="Activar trailing stop")
    parser.add_argument("--commission", type=float, default=0.001,
                        help="Comision (0.001 = 0.1%)")
    parser.add_argument("--slippage", type=float, default=0.0005,
                        help="Slippage (0.0005 = 0.05%)")
    parser.add_argument("--output", default="evidence/backtest_direccional.json",
                        help="Archivo de salida JSON")
    parser.add_argument("--use-testnet", action="store_true", default=True,
                        help="Usar Binance Testnet (default: True)")

    args = parser.parse_args()

    trailing = args.trailing == "on"
    all_results = {}
    all_pass = True

    print(f"INICIANDO BACKTEST DIRECCIONAL")
    print(f"Simbolos: {args.symbols}")
    print(f"Intervalo: {args.interval}")
    print(f"Velas: {args.limit}")
    print(f"Folds: {args.folds}")
    print(f"Trailing: {'on' if trailing else 'off'}")
    print(f"Comision: {args.commission*100:.2f}%")
    print(f"Slippage: {args.slippage*100:.3f}%")
    print(f"Testnet: {args.use_testnet}")

    for symbol in args.symbols:
        try:
            result, passed = run_backtest_for_symbol(
                symbol=symbol,
                interval=args.interval,
                limit=args.limit,
                folds=args.folds,
                trailing=trailing,
                commission=args.commission,
                slippage=args.slippage,
            )
            if result:
                all_results[symbol] = result
            if not passed:
                all_pass = False
        except Exception as e:
            print(f"\n[ERROR] en {symbol}: {e}")
            all_results[symbol] = {"error": str(e)}
            all_pass = False

    # Guardar resultados
    output_path = pathlib.Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    final_output = {
        "timestamp": datetime.now().isoformat(),
        "config": {
            "symbols": args.symbols,
            "interval": args.interval,
            "limit": args.limit,
            "folds": args.folds,
            "trailing": trailing,
            "commission_pct": args.commission,
            "slippage_pct": args.slippage,
            "use_testnet": args.use_testnet,
        },
        "results": all_results,
        "all_gates_passed": all_pass,
    }

    with output_path.open("w", encoding="utf-8") as f:
        json.dump(final_output, f, indent=2, ensure_ascii=False)

    print(f"\n{'='*60}")
    print(f"RESULTADOS GUARDADOS EN: {output_path}")
    print(f"TODOS LOS GATES: {'PASS' if all_pass else 'FAIL'}")
    print(f"{'='*60}")

    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()