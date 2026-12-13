#!/usr/bin/env python3
"""
Analiza evidence/paper_forward.jsonl y muestra estadísticas clave
para decidir si pasar a DRY_RUN=false.
"""
import json
import pathlib
import sys
from datetime import datetime
from statistics import mean, stdev

EVIDENCE_FILE = pathlib.Path("evidence/paper_forward.jsonl")


def load_snapshots():
    if not EVIDENCE_FILE.exists():
        print(f"⚠️ No existe {EVIDENCE_FILE}")
        print("   Ejecuta paper_forward_report.py para generar evidencia.")
        return []
    with EVIDENCE_FILE.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def analyze(snapshots):
    if not snapshots:
        print("⚠️ Archivo vacío o sin snapshots válidos")
        return False

    total = len(snapshots)
    first_ts = snapshots[0]["ts"]
    last_ts = snapshots[-1]["ts"]
    days = (last_ts - first_ts) / 86400

    drawdowns = [s["drawdown_pct"] for s in snapshots]
    slippages = [s["slippage_promedio_bps"] for s in snapshots]
    fills = [s["fills_registrados"] for s in snapshots]
    pnl = [s["pnl_neto_usd"] for s in snapshots]
    decisiones = [s["decisiones"] for s in snapshots]
    errores = [s["errores"] for s in snapshots]

    print(f"\n{'='*60}")
    print(f"ANALISIS DE EVIDENCIA PAPER-FORWARD")
    print(f"{'='*60}")
    print(f"Total snapshots:     {total}")
    print(f"Periodo:             {days:.1f} dias ({datetime.fromtimestamp(first_ts).strftime('%Y-%m-%d %H:%M')} a {datetime.fromtimestamp(last_ts).strftime('%Y-%m-%d %H:%M')})")
    print(f"Ultimo estado:       {snapshots[-1]['estado']}")
    print(f"Mejor simbolo:       {snapshots[-1]['mejor_simbolo']} ({snapshots[-1]['mejor_neto_anual_pct']:.1f}% anual)")
    print(f"\n--- DRAWDOWN ---")
    print(f"  Actual:            {drawdowns[-1]:.4f}%")
    print(f"  Maximo:            {max(drawdowns):.4f}%")
    print(f"  Promedio:          {mean(drawdowns):.4f}%")
    print(f"  Desv. estandar:    {stdev(drawdowns) if len(drawdowns) > 1 else 0:.4f}%")
    print(f"\n--- SLIPPAGE ---")
    print(f"  Actual:            {slippages[-1]:.2f} bps")
    print(f"  Maximo:            {max(slippages):.2f} bps")
    print(f"  Promedio:          {mean(slippages):.2f} bps")
    print(f"  Desv. estandar:    {stdev(slippages) if len(slippages) > 1 else 0:.2f} bps")
    print(f"\n--- FILLS ---")
    print(f"  Total fills:       {sum(fills)}")
    print(f"  Ultimo snapshot:   {fills[-1]}")
    print(f"  Promedio/snapshot: {mean(fills):.1f}")
    print(f"\n--- P&L NETO ---")
    print(f"  Actual:            {pnl[-1]:.4f} USD")
    print(f"  Minimo:            {min(pnl):.4f} USD")
    print(f"  Maximo:            {max(pnl):.4f} USD")
    print(f"  Promedio:          {mean(pnl):.4f} USD")
    print(f"\n--- DECISIONES / ERRORES ---")
    print(f"  Decisiones totales: {sum(decisiones):.0f}")
    print(f"  Errores totales:    {sum(errores):.0f}")
    print(f"\n--- UMBRALES SUGERIDOS ---")
    max_dd = max(drawdowns)
    max_slip = max(slippages)
    total_fills = sum(fills)
    ok_dd = "OK" if max_dd < 5 else "NO"
    ok_slip = "OK" if max_slip < 3 else "NO"
    ok_fills = "OK" if total_fills >= 20 else "NO"
    ok_days = "OK" if days >= 7 else "NO"
    ok_err = "OK" if sum(errores) == 0 else "NO"
    print(f"  Drawdown < 5%:      {ok_dd} ({max_dd:.4f}%)")
    print(f"  Slippage < 3 bps:   {ok_slip} ({max_slip:.2f} bps)")
    print(f"  Fills >= 20:        {ok_fills} ({total_fills})")
    print(f"  Dias >= 7:          {ok_days} ({days:.1f} dias)")
    print(f"  Errores = 0:        {ok_err} ({sum(errores):.0f})")

    ready = max_dd < 5 and max_slip < 3 and total_fills >= 20 and days >= 7 and sum(errores) == 0
    print(f"\n{'='*60}")
    print(f"¿LISTO PARA DRY_RUN=FALSE?  {'SI' if ready else 'NO'}")
    print(f"{'='*60}\n")

    return ready


if __name__ == "__main__":
    snapshots = load_snapshots()
    ready = analyze(snapshots)
    # Exit 0 always - workflow handles success/failure via output
    sys.exit(0)