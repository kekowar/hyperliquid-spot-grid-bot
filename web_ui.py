"""
Local Non-Custodial Web UI for Hyperliquid Spot Grid Bot — v0.4
---------------------------------------------------------------
Zero-dependency Python standard library HTTP dashboard (`http.server`) for:
- Live Hyperliquid Spot market lookup (`HYPE/USDC`, `UBTC/USDC`, `UETH/USDC`, `USOL/USDC`, `PURR/USDC`).
- Interactive Grid Planner with exact Hyperliquid tick/size rounding, spacing metrics,
  visual buy/sell ladder, and $10 minimum notional checks.
- One-click ready-to-copy CLI & Docker Compose commands (ApproveBuilderFee + Agent Wallet).
- Live HIP-1 Builder eligibility indicator and local `grid_state.json` monitor.

Security:
- Strictly non-custodial: NEVER asks for, accepts, or transmits private keys over HTTP.
- Binds to 127.0.0.1:8787 by default (pass `--host 0.0.0.0` only inside isolated Docker containers).

Usage:
    python3 web_ui.py
    python3 web_ui.py --port 8787 --state-file grid_state.json
"""

import argparse
import html
import json
import os
import shlex
import sys
import urllib.error
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional

import spot_grid_bot as SGB

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787


def _parse_float(params: Dict[str, List[str]], key: str, default: Optional[float] = None) -> Optional[float]:
    raw = (params.get(key) or [None])[0]
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = float(raw)
    except ValueError as exc:
        raise ValueError(f"Parameter '{key}' must be a valid number") from exc
    if not (val == val) or val in (float("inf"), float("-inf")):
        raise ValueError(f"Parameter '{key}' must be finite")
    return val


def _parse_int(params: Dict[str, List[str]], key: str, default: int) -> int:
    raw = (params.get(key) or [None])[0]
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Parameter '{key}' must be an integer") from exc


def _parse_bool(params: Dict[str, List[str]], key: str, default: bool = False) -> bool:
    raw = (params.get(key) or [None])[0]
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _fmt_num(val: float) -> str:
    text = f"{val:.6f}".rstrip("0").rstrip(".")
    return text if text else "0"


def build_launch_commands(
    coin: str,
    lower: float,
    upper: float,
    grids: int,
    capital: float,
    mode: str,
    fee_bps: int,
    testnet: bool = False,
) -> Dict[str, str]:
    """Generate safe, copyable CLI and Docker commands (never embedding real private keys)."""
    testnet_flag = " --testnet" if testnet else ""
    safe_coin = shlex.quote(coin)
    approve_cli = (
        'export HL_MAIN_PRIVATE_KEY="0x<YOUR_MAIN_WALLET_KEY>"\n'
        f"python3 spot_grid_bot.py --approve-builder --fee-bps {fee_bps}{testnet_flag}\n"
        "unset HL_MAIN_PRIVATE_KEY"
    )
    run_cli = (
        'export HL_PRIVATE_KEY="0x<YOUR_API_AGENT_KEY>"\n'
        'export HL_ACCOUNT_ADDRESS="0x<YOUR_MAIN_WALLET_ADDRESS>"\n'
        f"python3 spot_grid_bot.py --run --coin {safe_coin} "
        f"--lower {_fmt_num(lower)} --upper {_fmt_num(upper)} "
        f"--grids {grids} --mode {mode} --capital {_fmt_num(capital)} "
        f"--fee-bps {fee_bps}{testnet_flag} --cancel-on-exit"
    )
    docker_env = (
        f"GRID_COIN={coin}\n"
        f"GRID_LOWER={_fmt_num(lower)}\n"
        f"GRID_UPPER={_fmt_num(upper)}\n"
        f"GRID_LEVELS={grids}\n"
        f"GRID_MODE={mode}\n"
        f"GRID_CAPITAL={_fmt_num(capital)}\n"
        f"GRID_FEE_BPS={fee_bps}\n"
        f"GRID_TESTNET={'true' if testnet else 'false'}\n"
        "GRID_POLL_INTERVAL=10"
    )
    docker_run = (
        "# 1. Copy .env.example to .env and paste your Agent Wallet + grid values above\n"
        "# 2. One-time Main Wallet builder approval (key never stored on disk):\n"
        'HL_MAIN_PRIVATE_KEY="0x<YOUR_MAIN_WALLET_KEY>" '
        "docker compose --profile setup run --rm approve-builder\n"
        "# 3. Start 24/7 Spot Grid Bot (non-custodial Agent Wallet):\n"
        "docker compose --profile live up -d grid-bot"
    )
    return {
        "approve_cli": approve_cli,
        "run_cli": run_cli,
        "docker_env": docker_env,
        "docker_run": docker_run,
    }


def build_plan_response(
    params: Dict[str, List[str]],
    base_url: str = SGB.HL_MAINNET_API,
    testnet: bool = False,
    market_fetcher: Callable[[str, str], Dict[str, Any]] = SGB.fetch_spot_market_info,
) -> Dict[str, Any]:
    """Validate inputs and build a complete JSON grid plan for the Web UI."""
    coin = ((params.get("coin") or ["HYPE/USDC"])[0] or "HYPE/USDC").strip()
    if not coin or len(coin) > 40:
        raise ValueError("Parameter 'coin' must be between 1 and 40 characters")

    lower = _parse_float(params, "lower", 50.0)
    upper = _parse_float(params, "upper", 80.0)
    grids = _parse_int(params, "grids", 8)
    capital = _parse_float(params, "capital", 120.0)
    fee_bps = _parse_int(params, "fee_bps", SGB.DEFAULT_FEE_BPS)
    mode = ((params.get("mode") or ["geometric"])[0] or "geometric").strip().lower()
    explicit_price = _parse_float(params, "price", None)
    use_live = _parse_bool(params, "live", False)
    sz_decimals_override = _parse_int(params, "sz_decimals", -1)

    if lower is None or upper is None or lower <= 0 or upper <= lower:
        raise ValueError("Lower price must be > 0 and strictly less than upper price")
    if grids < 2 or grids > 100:
        raise ValueError("Grids must be between 2 and 100")
    if capital is None or capital <= 0:
        raise ValueError("Capital must be > 0")
    if mode not in ("geometric", "arithmetic"):
        raise ValueError("Mode must be 'geometric' or 'arithmetic'")
    if fee_bps < 0 or fee_bps > 100:
        raise ValueError("fee_bps must be between 0 and 100")

    market: Optional[Dict[str, Any]] = None
    sz_decimals = sz_decimals_override if sz_decimals_override >= 0 else 4
    display_coin = coin
    canonical_coin = coin

    if use_live:
        market = market_fetcher(coin, base_url)
        sz_decimals = int(market["sz_decimals"])
        canonical_coin = market["coin"]
        display_coin = f"{market['base_name']}/{market['quote_name']}"
        current_price = explicit_price if explicit_price is not None else float(market["mid"])
        levels = SGB.calculate_grid_levels(lower, upper, grids, mode=mode, sz_decimals=sz_decimals)
    else:
        if explicit_price is not None and explicit_price <= 0:
            raise ValueError("Reference price must be > 0")
        current_price = explicit_price if explicit_price is not None else (lower + upper) / 2.0
        levels = SGB.calculate_grid_levels(
            lower,
            upper,
            grids,
            mode=mode,
            sz_decimals=sz_decimals if sz_decimals_override >= 0 else None,
        )

    plan = SGB.generate_initial_grid_orders(
        coin=canonical_coin,
        levels=levels,
        current_price=current_price,
        total_capital=capital,
        fee_bps=fee_bps,
        builder_address=SGB.DEFAULT_BUILDER_WALLET,
        sz_decimals=sz_decimals,
    )
    metrics = SGB.compute_grid_metrics(levels, fee_bps=fee_bps)

    warnings: List[str] = []
    if plan["below_min_notional"]:
        warnings.append(
            f"Per-order allocation (${plan['usd_per_order']:.2f}) is below Hyperliquid's "
            f"${SGB.MIN_ORDER_NOTIONAL_USD:.2f} minimum order value. Reduce grids or increase capital."
        )
    if metrics["tight_grid_warning"]:
        warnings.append(
            f"Minimum grid spacing ({metrics['min_step_pct']:.2f}%) is close to or below estimated "
            f"maker + builder fees ({metrics['est_total_fee_pct']:.2f}%). Widen range or use fewer grids."
        )
    if current_price <= lower or current_price >= upper:
        warnings.append(
            f"Reference price ({current_price:,.4f}) is outside [{lower:,.4f}, {upper:,.4f}]: "
            "all initial orders will sit on one side until price enters the range."
        )

    return {
        "version": SGB.VERSION,
        "network": "testnet" if testnet else "mainnet",
        "display_coin": display_coin,
        "canonical_coin": canonical_coin,
        "sz_decimals": sz_decimals,
        "current_price": current_price,
        "lower": lower,
        "upper": upper,
        "grids": grids,
        "mode": mode,
        "market": market,
        "levels": levels,
        "metrics": metrics,
        "plan": plan,
        "warnings": warnings,
        "commands": build_launch_commands(
            coin=display_coin,
            lower=lower,
            upper=upper,
            grids=grids,
            capital=capital,
            mode=mode,
            fee_bps=fee_bps,
            testnet=testnet,
        ),
    }


def read_state_summary(state_file: str) -> Dict[str, Any]:
    """Read local grid_state.json safely without exposing any sensitive secrets."""
    if not state_file or not os.path.exists(state_file):
        return {
            "exists": False,
            "state_file": os.path.basename(state_file) if state_file else "grid_state.json",
        }
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "exists": True,
            "error": f"Unable to parse state file: {exc}",
            "state_file": os.path.basename(state_file),
        }

    levels = data.get("levels") or []
    tids = data.get("processed_tids") or []
    account = str(data.get("account", ""))
    masked_account = (
        f"{account[:6]}...{account[-4:]}" if len(account) >= 12 else account
    )
    return {
        "exists": True,
        "state_file": os.path.basename(state_file),
        "coin": data.get("coin", ""),
        "base_name": data.get("base_name", ""),
        "account": account,
        "account_masked": masked_account,
        "capital": data.get("capital"),
        "fee_bps": data.get("fee_bps"),
        "levels": levels,
        "level_count": len(levels),
        "lower": min(levels) if levels else None,
        "upper": max(levels) if levels else None,
        "processed_fills_count": len(tids),
        "updated_at": data.get("updated_at", ""),
    }


def render_dashboard_html(network: str = "mainnet") -> str:
    """Return the self-contained single-page HTML dashboard (zero external CDN dependencies)."""
    net_badge = "TESTNET" if network == "testnet" else "MAINNET"
    builder_addr = html.escape(SGB.DEFAULT_BUILDER_WALLET)
    version = html.escape(SGB.VERSION)
    preset_buttons = "\n".join(
        f'<button type="button" class="pill" data-coin="{html.escape(pair)}">{html.escape(pair)}</button>'
        for pair in SGB.POPULAR_SPOT_PAIRS
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Hyperliquid Spot Grid Bot — Local Non-Custodial UI</title>
<style>
  :root {{
    --bg: #070d12;
    --panel: #0e1720;
    --panel-2: #13202c;
    --border: #1e3142;
    --text: #e8f1f5;
    --muted: #8aa2b5;
    --accent: #50e3c2;
    --accent-dim: rgba(80, 227, 194, 0.14);
    --buy: #22c55e;
    --buy-bg: rgba(34, 197, 94, 0.12);
    --sell: #f43f5e;
    --sell-bg: rgba(244, 63, 94, 0.12);
    --warn: #f59e0b;
    --warn-bg: rgba(245, 158, 11, 0.14);
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: radial-gradient(circle at top right, #102530 0%, var(--bg) 55%);
    color: var(--text);
    font-family: var(--sans);
    line-height: 1.45;
  }}
  .wrap {{ max-width: 1200px; margin: 0 auto; padding: 24px 18px 48px; }}
  header {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 14px; padding-bottom: 18px; border-bottom: 1px solid var(--border); margin-bottom: 20px;
  }}
  .brand h1 {{ margin: 0; font-size: 1.35rem; letter-spacing: -0.02em; }}
  .brand p {{ margin: 4px 0 0; color: var(--muted); font-size: 0.88rem; }}
  .badges {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
  .badge {{
    font-size: 0.75rem; font-family: var(--mono); padding: 4px 10px; border-radius: 999px;
    border: 1px solid var(--border); background: var(--panel); color: var(--muted);
  }}
  .badge.ok {{ border-color: rgba(80, 227, 194, 0.45); color: var(--accent); background: var(--accent-dim); }}
  .badge.warn {{ border-color: rgba(245, 158, 11, 0.45); color: var(--warn); background: var(--warn-bg); }}
  .security-banner {{
    background: var(--accent-dim); border: 1px solid rgba(80, 227, 194, 0.35);
    border-radius: 10px; padding: 10px 14px; font-size: 0.85rem; margin-bottom: 20px;
    display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; align-items: center;
  }}
  .grid-2 {{ display: grid; grid-template-columns: 380px 1fr; gap: 18px; align-items: start; }}
  @media (max-width: 920px) {{ .grid-2 {{ grid-template-columns: 1fr; }} }}
  .card {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    padding: 18px; margin-bottom: 18px;
  }}
  .card h2 {{
    margin: 0 0 14px; font-size: 0.98rem; letter-spacing: 0.01em; color: #d6e9f2;
    display: flex; justify-content: space-between; align-items: center;
  }}
  .pills {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }}
  .pill {{
    background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 5px 10px; font-size: 0.78rem; font-family: var(--mono);
    cursor: pointer; transition: 0.15s ease;
  }}
  .pill:hover, .pill.active {{ border-color: var(--accent); color: var(--accent); background: var(--accent-dim); }}
  .field {{ margin-bottom: 12px; }}
  .field label {{ display: block; font-size: 0.78rem; color: var(--muted); margin-bottom: 4px; }}
  .row-2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }}
  input, select {{
    width: 100%; background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 9px 10px; font-family: var(--mono); font-size: 0.88rem;
  }}
  input:focus, select:focus {{ outline: none; border-color: var(--accent); }}
  .btn-row {{ display: flex; gap: 8px; flex-wrap: wrap; margin-top: 8px; }}
  .btn {{
    background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 9px 13px; font-size: 0.84rem; font-weight: 600;
    cursor: pointer; transition: 0.15s ease;
  }}
  .btn:hover {{ border-color: var(--accent); color: var(--accent); }}
  .btn.primary {{ background: var(--accent); color: #051314; border-color: var(--accent); }}
  .btn.primary:hover {{ filter: brightness(1.06); color: #051314; }}
  .btn.sm {{ padding: 5px 9px; font-size: 0.75rem; }}
  .kpis {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 16px; }}
  @media (max-width: 680px) {{ .kpis {{ grid-template-columns: repeat(2, 1fr); }} }}
  .kpi {{
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 11px 12px;
  }}
  .kpi .k {{ font-size: 0.72rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }}
  .kpi .v {{ font-size: 1.08rem; font-family: var(--mono); font-weight: 700; margin-top: 3px; }}
  .kpi .s {{ font-size: 0.73rem; color: var(--muted); margin-top: 2px; }}
  .kpi.good .v {{ color: var(--buy); }}
  .kpi.bad .v {{ color: var(--sell); }}
  .warnings {{ margin-bottom: 14px; }}
  .warn-box {{
    background: var(--warn-bg); border: 1px solid rgba(245, 158, 11, 0.45);
    color: #fcd34d; border-radius: 8px; padding: 9px 12px; font-size: 0.82rem; margin-bottom: 6px;
  }}
  .err-box {{
    background: var(--sell-bg); border: 1px solid rgba(244, 63, 94, 0.45);
    color: #fda4af; border-radius: 8px; padding: 9px 12px; font-size: 0.82rem; margin-bottom: 10px;
  }}
  .ladder {{
    display: flex; flex-direction: column; gap: 4px; margin-bottom: 16px;
    max-height: 290px; overflow-y: auto; padding-right: 4px;
  }}
  .rung {{
    display: grid; grid-template-columns: 58px 1fr 110px 90px; gap: 8px; align-items: center;
    font-family: var(--mono); font-size: 0.79rem; padding: 5px 10px; border-radius: 6px;
    border: 1px solid transparent;
  }}
  .rung.sell {{ background: var(--sell-bg); border-color: rgba(244, 63, 94, 0.25); }}
  .rung.buy {{ background: var(--buy-bg); border-color: rgba(34, 197, 94, 0.25); }}
  .rung.mid {{
    background: var(--accent-dim); border: 1px dashed var(--accent); color: var(--accent);
    font-weight: 700; grid-template-columns: 1fr auto;
  }}
  .tag-buy {{ color: var(--buy); font-weight: 700; }}
  .tag-sell {{ color: var(--sell); font-weight: 700; }}
  .tabs {{ display: flex; gap: 6px; margin-bottom: 10px; }}
  .tab {{
    background: var(--panel-2); color: var(--muted); border: 1px solid var(--border);
    border-radius: 8px; padding: 6px 12px; font-size: 0.8rem; cursor: pointer;
  }}
  .tab.active {{ color: var(--accent); border-color: var(--accent); background: var(--accent-dim); }}
  pre {{
    margin: 0 0 10px; background: var(--bg); border: 1px solid var(--border);
    border-radius: 8px; padding: 11px 12px; overflow-x: auto; font-family: var(--mono);
    font-size: 0.77rem; color: #cfe8f3;
  }}
  .code-head {{
    display: flex; justify-content: space-between; align-items: center;
    margin: 10px 0 5px; font-size: 0.77rem; color: var(--muted);
  }}
  .kv {{ display: grid; grid-template-columns: 150px 1fr; gap: 6px 10px; font-size: 0.82rem; }}
  .kv .k {{ color: var(--muted); }}
  .kv .v {{ font-family: var(--mono); word-break: break-all; }}
  .muted {{ color: var(--muted); font-size: 0.8rem; }}
  .hidden {{ display: none; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <h1>Hyperliquid Spot Grid Bot <span class="badge ok">v{version}</span></h1>
      <p>Local Non-Custodial Planner &amp; Live Bot Monitor · Post-Only (Alo) · Zero Liquidations</p>
    </div>
    <div class="badges">
      <span class="badge ok">{net_badge}</span>
      <span id="builderBadge" class="badge">Builder: checking...</span>
      <span class="badge">Localhost Only</span>
    </div>
  </header>

  <div class="security-banner">
    <span><strong>Non-Custodial Guarantee:</strong> This dashboard NEVER asks for private keys. Use it to fetch live orderbooks, validate grid math, and generate ready-to-run Docker / CLI commands for your Agent Wallet.</span>
    <span class="muted">Builder: <code>{builder_addr[:10]}...{builder_addr[-6:]}</code> (5 bps HIP-1)</span>
  </div>

  <div class="grid-2">
    <div>
      <div class="card">
        <h2>
          <span>1. Grid Parameters</span>
          <button type="button" class="btn sm" id="fetchLiveBtn">Fetch Live Mid</button>
        </h2>

        <div class="pills" id="pairPills">
          {preset_buttons}
        </div>

        <div class="field">
          <label for="coin">Spot Pair (supports HYPE/USDC, BTC/USDC, ETH/USDC, SOL/USDC, @107)</label>
          <input id="coin" value="HYPE/USDC" />
        </div>

        <div class="field">
          <label for="price">Reference Market Price (USD)</label>
          <div class="row-2">
            <input id="price" type="number" step="any" value="65" />
            <div class="btn-row" style="margin-top:0;">
              <button type="button" class="btn sm range-btn" data-pct="10">&plusmn;10%</button>
              <button type="button" class="btn sm range-btn" data-pct="20">&plusmn;20%</button>
              <button type="button" class="btn sm range-btn" data-pct="30">&plusmn;30%</button>
            </div>
          </div>
          <div id="liveQuoteLine" class="muted" style="margin-top:5px;">Click &ldquo;Fetch Live Mid&rdquo; to load real-time Hyperliquid L2 bid/ask &amp; szDecimals.</div>
        </div>

        <div class="row-2">
          <div class="field">
            <label for="lower">Lower Bound (USD)</label>
            <input id="lower" type="number" step="any" value="50" />
          </div>
          <div class="field">
            <label for="upper">Upper Bound (USD)</label>
            <input id="upper" type="number" step="any" value="80" />
          </div>
        </div>

        <div class="row-2">
          <div class="field">
            <label for="grids">Grid Levels (2–100)</label>
            <input id="grids" type="number" min="2" max="100" step="1" value="8" />
          </div>
          <div class="field">
            <label for="capital">Total Capital (USDC)</label>
            <input id="capital" type="number" min="20" step="any" value="120" />
          </div>
        </div>

        <div class="row-2">
          <div class="field">
            <label for="mode">Grid Mode</label>
            <select id="mode">
              <option value="geometric" selected>Geometric (% equal step)</option>
              <option value="arithmetic">Arithmetic ($ equal step)</option>
            </select>
          </div>
          <div class="field">
            <label for="feeBps">Builder Fee (bps)</label>
            <input id="feeBps" type="number" min="0" max="100" step="1" value="5" />
          </div>
        </div>

        <div class="btn-row">
          <button type="button" class="btn primary" id="calcBtn" style="flex:1;">Recalculate Grid Plan</button>
        </div>
      </div>

      <div class="card">
        <h2>
          <span>Local Bot State Monitor</span>
          <button type="button" class="btn sm" id="refreshStateBtn">Refresh</button>
        </h2>
        <div id="statePanel" class="muted">Checking local grid_state.json...</div>
      </div>
    </div>

    <div>
      <div class="card">
        <h2>
          <span id="planTitle">2. Live Grid Preview</span>
          <span id="metaBadge" class="badge">Alo Post-Only</span>
        </h2>

        <div id="errorBox" class="err-box hidden"></div>
        <div id="warningsBox" class="warnings"></div>

        <div class="kpis">
          <div class="kpi" id="kpiPerOrder">
            <div class="k">Per Order</div>
            <div class="v" id="vPerOrder">-</div>
            <div class="s">HL min $10.00</div>
          </div>
          <div class="kpi">
            <div class="k">Grid Step</div>
            <div class="v" id="vStep">-</div>
            <div class="s" id="sStep">spacing</div>
          </div>
          <div class="kpi">
            <div class="k">Est Net / Cycle</div>
            <div class="v" id="vNet">-</div>
            <div class="s">after maker + builder</div>
          </div>
          <div class="kpi">
            <div class="k">Initial Split</div>
            <div class="v" id="vSplit">-</div>
            <div class="s">100% USDC OK</div>
          </div>
        </div>

        <div class="ladder" id="ladder"></div>
      </div>

      <div class="card">
        <h2><span>3. Launch Non-Custodial Bot</span></h2>
        <div class="tabs">
          <button type="button" class="tab active" data-tab="docker">Docker (1-Click)</button>
          <button type="button" class="tab" data-tab="cli">Python CLI</button>
        </div>

        <div id="tab-docker">
          <div class="code-head">
            <span>Add these grid settings to your local <code>.env</code></span>
            <button type="button" class="btn sm copy-btn" data-target="cmdDockerEnv">Copy</button>
          </div>
          <pre id="cmdDockerEnv"></pre>

          <div class="code-head">
            <span>Run with Docker Compose (Agent Wallet — zero withdrawal rights)</span>
            <button type="button" class="btn sm copy-btn" data-target="cmdDockerRun">Copy</button>
          </div>
          <pre id="cmdDockerRun"></pre>
        </div>

        <div id="tab-cli" class="hidden">
          <div class="code-head">
            <span>Step A: One-time EIP-712 Builder Approval (Main Wallet)</span>
            <button type="button" class="btn sm copy-btn" data-target="cmdApproveCli">Copy</button>
          </div>
          <pre id="cmdApproveCli"></pre>

          <div class="code-head">
            <span>Step B: Live Spot Grid Loop (API/Agent Wallet)</span>
            <button type="button" class="btn sm copy-btn" data-target="cmdRunCli">Copy</button>
          </div>
          <pre id="cmdRunCli"></pre>
        </div>
      </div>
    </div>
  </div>
</div>

<script>
let currentSzDecimals = -1;

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));

function setError(msg) {{
  const el = $("errorBox");
  if (!msg) {{ el.classList.add("hidden"); el.textContent = ""; return; }}
  el.textContent = msg;
  el.classList.remove("hidden");
}}

async function fetchLiveMarket(autoFrameRange = false) {{
  const coin = $("coin").value.trim() || "HYPE/USDC";
  $("liveQuoteLine").textContent = "Fetching live L2 orderbook from Hyperliquid...";
  try {{
    const res = await fetch("/api/market?coin=" + encodeURIComponent(coin));
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Market lookup failed");
    currentSzDecimals = data.sz_decimals;
    $("price").value = Number(data.mid.toPrecision(6));
    $("liveQuoteLine").textContent =
      `${{data.base_name}}/${{data.quote_name}} (${{data.coin}}) · Bid ${{data.bid}} · Ask ${{data.ask}} · Mid ${{data.mid.toPrecision(6)}} · szDecimals=${{data.sz_decimals}}`;
    if (autoFrameRange) {{
      applyRangePct(20);
    }} else {{
      await recalculatePlan(false);
    }}
  }} catch (err) {{
    $("liveQuoteLine").textContent = "Live lookup error: " + err.message;
  }}
}}

function applyRangePct(pct) {{
  const mid = parseFloat($("price").value);
  if (!Number.isFinite(mid) || mid <= 0) return;
  const lo = mid * (1 - pct / 100);
  const hi = mid * (1 + pct / 100);
  $("lower").value = Number(lo.toPrecision(5));
  $("upper").value = Number(hi.toPrecision(5));
  recalculatePlan(false);
}}

async function recalculatePlan(useLive = false) {{
  setError("");
  const q = new URLSearchParams({{
    coin: $("coin").value.trim() || "HYPE/USDC",
    lower: $("lower").value,
    upper: $("upper").value,
    grids: $("grids").value,
    capital: $("capital").value,
    mode: $("mode").value,
    fee_bps: $("feeBps").value,
    price: $("price").value,
    live: useLive ? "1" : "0",
  }});
  if (currentSzDecimals >= 0) q.set("sz_decimals", String(currentSzDecimals));

  try {{
    const res = await fetch("/api/plan?" + q.toString());
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Invalid grid parameters");
    renderPlan(data);
  }} catch (err) {{
    setError(err.message);
  }}
}}

function renderPlan(data) {{
  $("planTitle").textContent = `2. Grid Plan: ${{data.display_coin}} (${{data.canonical_coin}})`;
  $("metaBadge").textContent = `szDecimals=${{data.sz_decimals}} · Alo Post-Only`;

  const perOrder = data.plan.usd_per_order || 0;
  $("vPerOrder").textContent = "$" + perOrder.toFixed(2);
  $("kpiPerOrder").className = "kpi " + (data.plan.below_min_notional ? "bad" : "good");

  $("vStep").textContent = data.metrics.avg_step_pct.toFixed(2) + "%";
  $("sStep").textContent = `${{data.metrics.min_step_pct.toFixed(2)}}% – ${{data.metrics.max_step_pct.toFixed(2)}}%`;

  const net = data.metrics.est_net_step_pct;
  $("vNet").textContent = (net >= 0 ? "+" : "") + net.toFixed(2) + "%";
  $("vNet").style.color = net > 0 ? "var(--buy)" : "var(--sell)";

  const buys = data.plan.buy_orders || [];
  const sells = data.plan.sell_orders || [];
  $("vSplit").textContent = `${{buys.length}}B / ${{sells.length}}S`;

  const wBox = $("warningsBox");
  wBox.innerHTML = "";
  (data.warnings || []).forEach((w) => {{
    const div = document.createElement("div");
    div.className = "warn-box";
    div.textContent = w;
    wBox.appendChild(div);
  }});

  const ladder = $("ladder");
  ladder.innerHTML = "";
  [...sells].reverse().forEach((o) => {{
    const el = document.createElement("div");
    el.className = "rung sell";
    el.innerHTML = `<span class="tag-sell">SELL</span><span>${{o.sz}} @ ${{o.limit_px}}</span><span>$${{(o.sz * o.limit_px).toFixed(2)}}</span><span class="muted">Alo · f=${{o.builder.f}}</span>`;
    ladder.appendChild(el);
  }});

  const midEl = document.createElement("div");
  midEl.className = "rung mid";
  midEl.innerHTML = `<span>REFERENCE MARKET PRICE</span><span>$${{Number(data.current_price).toPrecision(6)}}</span>`;
  ladder.appendChild(midEl);

  [...buys].reverse().forEach((o) => {{
    const el = document.createElement("div");
    el.className = "rung buy";
    el.innerHTML = `<span class="tag-buy">BUY</span><span>${{o.sz}} @ ${{o.limit_px}}</span><span>$${{(o.sz * o.limit_px).toFixed(2)}}</span><span class="muted">Alo · f=${{o.builder.f}}</span>`;
    ladder.appendChild(el);
  }});

  $("cmdDockerEnv").textContent = data.commands.docker_env;
  $("cmdDockerRun").textContent = data.commands.docker_run;
  $("cmdApproveCli").textContent = data.commands.approve_cli;
  $("cmdRunCli").textContent = data.commands.run_cli;
}}

async function refreshBuilder() {{
  try {{
    const res = await fetch("/api/builder");
    const st = await res.json();
    const b = $("builderBadge");
    if (res.ok && st.eligible) {{
      b.className = "badge ok";
      b.textContent = `HIP-1 Builder Active ($${{st.perp_account_value.toFixed(0)}} perp)`;
    }} else if (res.ok) {{
      b.className = "badge warn";
      b.textContent = "HIP-1 Builder Inactive";
    }} else {{
      b.textContent = "Builder: offline";
    }}
  }} catch (_) {{
    $("builderBadge").textContent = "Builder: offline";
  }}
}}

async function refreshState() {{
  const box = $("statePanel");
  try {{
    const res = await fetch("/api/state");
    const st = await res.json();
    if (!st.exists) {{
      box.innerHTML = `<div class="muted">No active bot state yet (<code>${{esc(st.state_file)}}</code> not found). Start <code>grid-bot</code> or <code>spot_grid_bot.py --run</code> to monitor live fills here.</div>`;
      return;
    }}
    if (st.error) {{
      box.innerHTML = `<div class="warn-box">${{esc(st.error)}}</div>`;
      return;
    }}
    const pairLabel = st.base_name ? `${{st.base_name}}/USDC (${{st.coin}})` : st.coin;
    const rangeLabel = (st.lower != null && st.upper != null) ? `$${{st.lower}} – $${{st.upper}} (${{st.level_count}} levels)` : "-";
    box.innerHTML = `
      <div class="kv">
        <div class="k">Active Pair</div><div class="v">${{esc(pairLabel || "-")}}</div>
        <div class="k">Account</div><div class="v">${{esc(st.account_masked || "-")}}</div>
        <div class="k">Grid Range</div><div class="v">${{esc(rangeLabel)}}</div>
        <div class="k">Tracked Fills</div><div class="v">${{esc(st.processed_fills_count)}}</div>
        <div class="k">Last Sync (UTC)</div><div class="v">${{esc(st.updated_at || "-")}}</div>
      </div>`;
  }} catch (err) {{
    box.textContent = "State check failed: " + err.message;
  }}
}}

document.querySelectorAll("#pairPills .pill").forEach((btn) => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll("#pairPills .pill").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    $("coin").value = btn.dataset.coin;
    fetchLiveMarket(true);
  }});
}});

document.querySelectorAll(".range-btn").forEach((btn) => {{
  btn.addEventListener("click", () => applyRangePct(parseFloat(btn.dataset.pct)));
}});

document.querySelectorAll(".tab").forEach((tab) => {{
  tab.addEventListener("click", () => {{
    document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
    tab.classList.add("active");
    $("tab-docker").classList.toggle("hidden", tab.dataset.tab !== "docker");
    $("tab-cli").classList.toggle("hidden", tab.dataset.tab !== "cli");
  }});
}});

document.querySelectorAll(".copy-btn").forEach((btn) => {{
  btn.addEventListener("click", async () => {{
    const text = $(btn.dataset.target).textContent;
    try {{
      await navigator.clipboard.writeText(text);
      const old = btn.textContent;
      btn.textContent = "Copied!";
      setTimeout(() => (btn.textContent = old), 1200);
    }} catch (_) {{}}
  }});
}});

$("fetchLiveBtn").addEventListener("click", () => fetchLiveMarket(false));
$("calcBtn").addEventListener("click", () => recalculatePlan(false));
$("refreshStateBtn").addEventListener("click", refreshState);
["lower", "upper", "grids", "capital", "mode", "feeBps", "price"].forEach((id) => {{
  $(id).addEventListener("change", () => recalculatePlan(false));
}});

recalculatePlan(false);
refreshBuilder();
refreshState();
setInterval(refreshState, 15000);
</script>
</body>
</html>
"""


def make_handler(
    base_url: str = SGB.HL_MAINNET_API,
    testnet: bool = False,
    state_file: str = "grid_state.json",
    market_fetcher: Callable[[str, str], Dict[str, Any]] = SGB.fetch_spot_market_info,
    builder_checker: Callable[[str, str], Dict[str, Any]] = SGB.check_builder_status,
):
    """Build a request handler class with injectable dependencies for deterministic testing."""
    network_label = "testnet" if testnet else "mainnet"

    class GridUIHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            if os.environ.get("GRID_UI_QUIET") == "1":
                return
            super().log_message(format, *args)

        def _send_security_headers(self, no_store: bool = False) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if no_store:
                self.send_header("Cache-Control", "no-store")

        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._send_security_headers(no_store=True)
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, status: int, html_text: str) -> None:
            body = html_text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._send_security_headers(no_store=False)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            params = urllib.parse.parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                self._send_html(HTTPStatus.OK, render_dashboard_html(network=network_label))
                return

            if path == "/api/health":
                self._send_json(
                    HTTPStatus.OK,
                    {"status": "ok", "version": SGB.VERSION, "network": network_label},
                )
                return

            if path == "/api/state":
                self._send_json(HTTPStatus.OK, read_state_summary(state_file))
                return

            if path == "/api/market":
                coin = ((params.get("coin") or ["HYPE/USDC"])[0] or "HYPE/USDC").strip()
                try:
                    info = market_fetcher(coin, base_url)
                    bid = float(info["bid"])
                    ask = float(info["ask"])
                    mid = float(info["mid"])
                    spread_bps = ((ask - bid) / mid) * 10_000.0 if mid > 0 else 0.0
                    self._send_json(
                        HTTPStatus.OK,
                        {**info, "spread_bps": round(spread_bps, 2)},
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    self._send_json(
                        HTTPStatus.BAD_GATEWAY,
                        {"error": f"Hyperliquid API unreachable: {exc}"},
                    )
                return

            if path == "/api/plan":
                try:
                    result = build_plan_response(
                        params=params,
                        base_url=base_url,
                        testnet=testnet,
                        market_fetcher=market_fetcher,
                    )
                    self._send_json(HTTPStatus.OK, result)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    self._send_json(
                        HTTPStatus.BAD_GATEWAY,
                        {"error": f"Hyperliquid API unreachable: {exc}"},
                    )
                return

            if path == "/api/builder":
                try:
                    status = builder_checker(SGB.DEFAULT_BUILDER_WALLET, base_url)
                    self._send_json(HTTPStatus.OK, status)
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    self._send_json(
                        HTTPStatus.BAD_GATEWAY,
                        {"error": f"Hyperliquid API unreachable: {exc}"},
                    )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint not found"})

    return GridUIHandler


def create_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    base_url: str = SGB.HL_MAINNET_API,
    testnet: bool = False,
    state_file: str = "grid_state.json",
    market_fetcher: Callable[[str, str], Dict[str, Any]] = SGB.fetch_spot_market_info,
    builder_checker: Callable[[str, str], Dict[str, Any]] = SGB.check_builder_status,
) -> ThreadingHTTPServer:
    handler_cls = make_handler(
        base_url=base_url,
        testnet=testnet,
        state_file=state_file,
        market_fetcher=market_fetcher,
        builder_checker=builder_checker,
    )
    return ThreadingHTTPServer((host, port), handler_cls)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Local Non-Custodial Web UI for Hyperliquid Spot Grid Bot"
    )
    parser.add_argument("--host", type=str, default=DEFAULT_HOST, help="Bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Bind port (default 8787)")
    parser.add_argument(
        "--state-file",
        type=str,
        default=os.environ.get("GRID_STATE_FILE", "grid_state.json"),
        help="Path to local grid_state.json for live monitor",
    )
    parser.add_argument("--testnet", action="store_true", help="Query Hyperliquid Testnet instead of Mainnet")
    parser.add_argument("--open", action="store_true", help="Open dashboard in default browser")
    return parser


def main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()
    base_url = SGB.HL_TESTNET_API if args.testnet else SGB.HL_MAINNET_API
    server = create_server(
        host=args.host,
        port=args.port,
        base_url=base_url,
        testnet=args.testnet,
        state_file=args.state_file,
    )
    display_host = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    url = f"http://{display_host}:{args.port}"
    print(f"Hyperliquid Spot Grid Bot Web UI v{SGB.VERSION} running at {url}")
    print("Non-custodial mode: read-only planner & local state monitor (no private keys accepted).")
    if args.open:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Web UI.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
