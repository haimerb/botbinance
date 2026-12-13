#!/usr/bin/env python3
"""
CLI para backtest walk-forward de Funding Arbitrage con datos históricos reales.

Uso:
  python scripts/run_funding_backtest.py --symbols BTCUSDT ETHUSDT SOLUSDT --days 90 --folds 12 --notional 100
"""
import argparse
import json
import sys
import pathlib
from datetime import datetime, timedelta

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

from src.backtest.funding_baseline import walk_forward_funding_validation, summarize_walk_forward
from src.data.binance_futures_client import BinanceFuturesClient
from src.data.funding_history import FundingHistoryClient
from src.strategy.event_calendar import EconomicCalendar
from src.strategy.funding_persistence import FundingPersistenceModel


def fetch_funding_dataset(symbol: str, days: int, use_testnet: bool = True):
    """Descarga dataset completo (funding, basis, OI) de Binance."""
    print(f"  Descargando {days} días de funding data para {symbol}...")
    
    end_ms = int(datetime.now().timestamp() * 1000)
    start_ms = int((datetime.now() - timedelta(days=days)).timestamp() * 1000)
    
    from src.config import BINANCE_FUTURES_BASE_URL
    futures_client = BinanceFuturesClient(base_url=BINANCE_FUTURES_BASE_URL if use_testnet else "https://fapi.binance.com")
    hist_client = FundingHistoryClient(futures_client)
    
    dataset = hist_client.dataset(symbol, start_ms=start_ms, end_ms=end_ms)
    
    print(f"  -> {len(dataset)} filas de funding ({dataset[0]['funding_time'] if dataset else 'N/A'} a {dataset[-1]['funding_time'] if dataset else 'N/A'})")
    return dataset


def run_funding_backtest(symbols, days, folds, notional, entry_fee, exit_fee, min_hold_days, max_hold_days, use_testnet):
    """Ejecuta walk-forward funding validation para múltiples símbolos."""
    print(f"\n{'='*60}")
    print(f"FUNDING BACKTEST: {symbols} | {days}d | folds={folds} | notional=${notional}")
    print(f"{'='*60}")
    
    all_rows = {}
    for symbol in symbols:
        try:
            rows = fetch_funding_dataset(symbol, days, use_testnet)
            if rows:
                all_rows[symbol] = rows
        except Exception as e:
            print(f"  [ERROR] {symbol}: {e}")
    
    if not all_rows:
        print("  [ERROR] No se pudo descargar datos para ningún símbolo")
        return None, False
    
    # Configurar gate y persistence
    gate_kwargs = {
        "min_intervals": 3,
        "min_net_annual_pct": 8.0,
        "max_zscore": 2.5,
        "max_abs_basis_pct": 0.5,
        "history_window": 30,
        "calendar": EconomicCalendar(),
        "min_persistence_prob": 0.6,
        "liquidation_enabled": True,
        "max_liquidation_pressure": 0.85,
        "liquidation_target_rate": 0.00005,
    }
    
    persistence_kwargs = {
        "target_rate": 0.00005,
        "min_samples": 20,
    }
    
    simulation = {
        "notional": notional,
        "entry_fee": entry_fee,
        "exit_fee": exit_fee,
        "min_hold_days": min_hold_days,
        "max_hold_days": max_hold_days,
    }
    
    # Walk-forward validation - ajustar train/test size a datos disponibles
    min_rows = min(len(rows) for rows in all_rows.values())
    train_size = min(200, max(10, min_rows // 3))
    test_size = min(90, max(5, min_rows // 6))
    
    print(f"  Train size: {train_size}, Test size: {test_size} (min rows: {min_rows})")
    
    result = walk_forward_funding_validation(
        all_rows,
        folds=folds,
        train_size=train_size,
        test_size=test_size,
        gate_kwargs=gate_kwargs,
        persistence_kwargs=persistence_kwargs,
        **simulation
    )
    
    summary = result.get("summary", {})
    folds_data = result.get("folds", [])
    
    print(f"\n--- RESUMEN FUNDING ---")
    print(f"  Folds completados: {summary.get('folds', 0)}")
    print(f"  Net PnL (gate):     ${summary.get('gate_net_pnl', 0):.4f}")
    print(f"  Net PnL (simple):   ${summary.get('simple_net_pnl', 0):.4f}")
    print(f"  Net PnL (classic):  ${summary.get('classic_net_pnl', 0):.4f}")
    print(f"  Delta vs simple:    ${summary.get('delta_net_pnl', 0):.4f}")
    print(f"  Trades (gate):      {summary.get('gate_trades', 0)}")
    print(f"  Folds ganadores:    {summary.get('winning_folds', 0)}/{summary.get('folds', 0)}")
    print(f"  Gana a classic:     {summary.get('beats_classic_folds', 0)}/{summary.get('folds', 0)}")
    print(f"  Aceptado:           {'SI' if summary.get('accepted') else 'NO'}")
    
    # Gates específicos funding
    gate_pnl_pos = summary.get('gate_net_pnl', 0) > 0
    gate_beats_simple = summary.get('delta_net_pnl', 0) > 0
    gate_beats_classic = summary.get('beats_classic_folds', 0) >= summary.get('folds', 0) // 2
    gate_min_trades = summary.get('gate_trades', 0) >= 3
    
    print(f"\n--- GATES FUNDING ---")
    print(f"  Gate PnL > 0:       {'PASS' if gate_pnl_pos else 'FAIL'} (${summary.get('gate_net_pnl', 0):.4f})")
    print(f"  Gana a simple:      {'PASS' if gate_beats_simple else 'FAIL'} (Delta${summary.get('delta_net_pnl', 0):.4f})")
    print(f"  Gana a classic:     {'PASS' if gate_beats_classic else 'FAIL'} ({summary.get('beats_classic_folds', 0)}/{summary.get('folds', 0)})")
    print(f"  Trades >= 3:        {'PASS' if gate_min_trades else 'FAIL'} ({summary.get('gate_trades', 0)})")
    
    all_pass = gate_pnl_pos and gate_beats_simple and gate_beats_classic and gate_min_trades
    print(f"\n  >>> RESULTADO GLOBAL: {'PASS' if all_pass else 'FAIL'}")
    
    return {
        "summary": summary,
        "folds": folds_data,
        "config": {
            "symbols": symbols,
            "days": days,
            "folds": folds,
            "notional": notional,
            "entry_fee": entry_fee,
            "exit_fee": exit_fee,
            "min_hold_days": min_hold_days,
            "max_hold_days": max_hold_days,
            "use_testnet": use_testnet,
        },
        "gates": {
            "pnl_positive": gate_pnl_pos,
            "beats_simple": gate_beats_simple,
            "beats_classic": gate_beats_classic,
            "min_trades": gate_min_trades,
        },
        "all_pass": all_pass,
    }, all_pass


def main():
    parser = argparse.ArgumentParser(description="Funding arbitrage walk-forward backtest")
    parser.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT", "SOLUSDT"],
                        help="Simbolos a backtestear")
    parser.add_argument("--days", type=int, default=90,
                        help="Días de histórico a descargar")
    parser.add_argument("--folds", type=int, default=12,
                        help="Numero de folds walk-forward")
    parser.add_argument("--notional", type=float, default=100.0,
                        help="Notional por trade (USDT)")
    parser.add_argument("--entry-fee", type=float, default=0.0004,
                        help="Fee entrada (0.0004 = 0.04%%)")
    parser.add_argument("--exit-fee", type=float, default=0.0004,
                        help="Fee salida (0.0004 = 0.04%%)")
    parser.add_argument("--min-hold", type=float, default=7.0,
                        help="Dias minimos hold")
    parser.add_argument("--max-hold", type=float, default=30.0,
                        help="Dias maximos hold")
    parser.add_argument("--output", default="evidence/backtest_funding.json",
                        help="Archivo de salida JSON")
    parser.add_argument("--use-testnet", action="store_true", default=True,
                        help="Usar Binance Testnet")
    
    args = parser.parse_args()
    
    print(f"INICIANDO FUNDING BACKTEST")
    print(f"Simbolos: {args.symbols}")
    print(f"Dias historico: {args.days}")
    print(f"Folds: {args.folds}")
    print(f"Notional: ${args.notional}")
    print(f"Fees: entry={args.entry_fee*100:.3f}% exit={args.exit_fee*100:.3f}%")
    print(f"Hold: {args.min_hold}-{args.max_hold} dias")
    print(f"Testnet: {args.use_testnet}")
    
    result, all_pass = run_funding_backtest(
        symbols=args.symbols,
        days=args.days,
        folds=args.folds,
        notional=args.notional,
        entry_fee=args.entry_fee,
        exit_fee=args.exit_fee,
        min_hold_days=args.min_hold,
        max_hold_days=args.max_hold,
        use_testnet=args.use_testnet,
    )
    
    if result is None:
        sys.exit(1)
    
    # Guardar resultados
    output_path = pathlib.Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    
    final_output = {
        "timestamp": datetime.now().isoformat(),
        "result": result,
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