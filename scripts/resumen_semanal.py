#!/usr/bin/env python3
"""
Genera resumen semanal de evidence/paper_forward.jsonl
Guarda salida en weekly_summary.txt y imprime a stdout para GitHub Step Summary.
"""
import json
import pathlib
import sys
from datetime import datetime, timedelta

EVIDENCE_FILE = pathlib.Path("evidence/paper_forward.jsonl")
OUTPUT_FILE = pathlib.Path("weekly_summary.txt")


def load_snapshots():
    if not EVIDENCE_FILE.exists():
        print(f"⚠️ No existe {EVIDENCE_FILE}")
        return []
    with EVIDENCE_FILE.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def generate_summary(snapshots):
    if not snapshots:
        return "No hay snapshots en evidence/paper_forward.jsonl"

    # Last 7 days
    cutoff = datetime.now().timestamp() - 7 * 86400
    recent = [s for s in snapshots if s.get("ts", 0) >= cutoff]

    lines = []
    lines.append(f"## Resumen Semanal - {datetime.now().strftime('%Y-%m-%d')}")
    lines.append(f"Total snapshots (7d): {len(recent)}")
    lines.append(f"Total snapshots (all): {len(snapshots)}")

    if recent:
        drawdowns = [s.get("drawdown_pct", 0) for s in recent]
        slippages = [s.get("slippage_promedio_bps", 0) for s in recent]
        fills = [s.get("fills_registrados", 0) for s in recent]
        pnl = [s.get("pnl_neto_usd", 0) for s in recent]
        errores = [s.get("errores", 0) for s in recent]

        lines.append(f"Drawdown max: {max(drawdowns):.4f}%")
        lines.append(f"Slippage avg: {sum(slippages)/len(slippages):.2f} bps")
        lines.append(f"Fills totales: {sum(fills)}")
        lines.append(f"P&L neto: {pnl[-1]:.4f} USD")
        lines.append(f"Errores: {sum(errores):.0f}")

    return "\n".join(lines)


def main():
    snapshots = load_snapshots()
    summary = generate_summary(snapshots)

    # Write to file for artifact
    OUTPUT_FILE.write_text(summary + "\n", encoding="utf-8")

    # Print to stdout for GitHub Step Summary
    print(summary)

    return 0


if __name__ == "__main__":
    sys.exit(main())