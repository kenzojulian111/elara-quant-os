"""Build a standalone, read-only dashboard preview from synthetic paper trades."""

import argparse
import json
import math
import random
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parents[1]
if __package__ in {None, ""}:
    sys.path.insert(0, str(ROOT))

from runtime.interfaces.trading_dashboard import TradingDashboard
from trading_core.coordination.paper_audit import PaperAuditRepository
from trading_core.data_contracts import MarketState
from trading_core.intelligence.decision_report import build_decision_report
from trading_core.orchestration.paper_pipeline import PaperPipelineConfig
from trading_core.orchestration.paper_runner import PaperTradingRunner


def candles():
    rng = random.Random(47)
    start = datetime(2026, 1, 5, 13, 0, tzinfo=timezone.utc)
    price = 65750.0
    for i in range(240):
        previous = price
        price = round(price + rng.gauss(7 + 30 * math.cos(i / 8), 75), 2)
        high = round(max(price, previous) + rng.uniform(10, 80), 2)
        low = round(min(price, previous) - rng.uniform(10, 80), 2)
        volume = round(rng.uniform(35, 275) + abs(price - previous), 2)
        yield MarketState(start + timedelta(minutes=i), "BTC/USDT", previous, high, low, price, volume)


def quotes(bars):
    rng = random.Random(8)
    prices = {
        "crypto": {
            "BTC/USDT": bars[-1].close,
            "ETH/USDT": 3150,
            "SOL/USDT": 154.5,
            "BNB/USDT": 585,
            "XRP/USDT": 0.56,
            "LINK/USDT": 16.82,
        },
        "stock": {"AAPL": 215, "MSFT": 419, "NVDA": 162, "TSLA": 382},
    }
    market = {}
    for kind, symbols in prices.items():
        rows = []
        for symbol, base in symbols.items():
            if symbol == bars[-1].symbol:
                trend = [bar.close for bar in bars]
            else:
                trend = [base]
                for _ in range(len(bars) - 1):
                    trend.append(round(trend[-1] * (1 + rng.gauss(0, 0.002)), 5))
            rows.append(
                dict(
                    symbol=symbol,
                    trend=trend,
                    price=trend[-1],
                    updated_at=bars[-1].ts.timestamp(),
                )
            )
        market[kind] = rows
    return market


def preview_data():
    bars = list(candles())
    with TemporaryDirectory() as root:
        config = SimpleNamespace(
            root_path=root, TRADING_MODE="paper", PAPER_ACCOUNT_PATH="state.json", PAPER_LEDGER_PATH="ledger.jsonl"
        )
        runner = PaperTradingRunner.with_trend_strategy(
            config=PaperPipelineConfig(
                historical_replay=True,
                initial_cash=100000,
                ledger_path=str(Path(root) / config.PAPER_LEDGER_PATH),
                paper_state_path=str(Path(root) / config.PAPER_ACCOUNT_PATH),
            )
        )
        run = runner.run(bars)
        if not run.ok:
            raise RuntimeError(run.rejected_states)
        status = dict(
            ts=datetime.now(timezone.utc).isoformat(),
            mode="paper",
            is_running=False,
            ready=False,
            paper_feed="replay",
            control_state="blocked",
        )
        snapshot = TradingDashboard().snapshot(config, status)
        if not snapshot["integrity_ok"]:
            raise RuntimeError("Preview ledger failed verification")
        audit = PaperAuditRepository(runner.pipeline.ledger)
        reports = {}
        for row in snapshot["decisions"]:
            replay = audit.replay(row["trace_id"])
            reports[replay.trace_id] = {**replay.to_dict(), "report": build_decision_report(replay)}
    return dict(snapshot=snapshot, reports=reports, market=quotes(bars))


# Keep the mock transport and browser storage confined to this standalone page.
PREVIEW = """
(() => {
  const {snapshot, reports, market} = PREVIEW_DATA;
  for (const key of ['localStorage', 'sessionStorage']) {
    const store = new Map([['elara_portal_theme', 'tokyo-night']]);
    Object.defineProperty(window, key, {value: {
      getItem: k => store.get(k) ?? null, setItem: (k,v) => store.set(k,String(v)), removeItem: k => store.delete(k)
    }});
  }
  const label = document.getElementById('apex-context') || document.createElement('div');
  label.textContent = 'OFFLINE PREVIEW · SIMULATED DATA';
  if (!label.isConnected) document.body.prepend(label);
  for (const id of ['open-account', 'logout-btn']) document.getElementById(id).disabled = true;
  const marketData = query => Object.fromEntries(Object.entries(market).map(([kind, rows]) => {
    const timeframe = query.get(kind + '_timeframe') || '1h';
    const minutes = {'15m': 15, '1h': 60, '4h': 240, '1d': 1440, all: 0}[timeframe];
    const available_symbols = rows.map(quote => {
      const trend = quote.trend.slice(-minutes);
      return {...quote, trend, change_pct: 100 * (quote.price / trend[0] - 1)};
    });
    const row = available_symbols.find(r => r.symbol === query.get(kind + '_symbol')) || available_symbols[0];
    const points = row.trend.map((price, i) => ({
      price, ts: new Date(1000 * (row.updated_at - 60 * (row.trend.length - 1 - i))).toISOString()
    }));
    return [kind, {...row, timeframe, points, available_symbols}];
  }));
  window.fetch = async (url, options = {}) => {
    const {pathname, searchParams} = new URL(url, 'https://preview.invalid');
    let data;
    if (!options.method || options.method === 'GET') {
      if (pathname === '/api/me') data = {name:'Demo', role:'user'};
      if (pathname === '/api/trading/dashboard') data = snapshot;
      if (pathname === '/api/dashboard/user') data = {trading_metrics:{equity_available:false}};
      if (pathname === '/api/market/realtime') data = marketData(searchParams);
      if (pathname.endsWith('/replay')) data = reports[decodeURIComponent(pathname.split('/').at(-2))];
    }
    return new Response(JSON.stringify(data ?? {message:'Offline preview is read-only'}), {status:data ? 200 : 403});
  };
})();
"""


def render_preview(data):
    template = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=True).get_template("portal.html")
    page = template.render(default_view="user", url_for=lambda endpoint, filename: filename)
    page = re.sub(r"<link\b[^>]*>|<script\b[^>]*>[\s\S]*?</script>", "", page)
    css = "\n".join(
        (ROOT / f"static/css/elara-{name}.css").read_text(encoding="utf-8")
        for name in ("theme", "portal", "apex", "charts")
    )
    js = "\n".join(
        (ROOT / f"static/js/elara-{name}.js").read_text(encoding="utf-8") for name in ("apex-dashboard", "portal")
    )
    policy = (
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'"
    )
    page = page.replace(
        "</head>",
        f'<meta http-equiv="Content-Security-Policy" content="{policy}">'
        f"<style>{css}\n#market-stream-status, #toast-root {{display:none}}</style></head>",
    )
    fixture = json.dumps(data, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    setup = PREVIEW.replace("PREVIEW_DATA", fixture)
    return page.replace("</body>", f"<script>{setup}\n{js}</script></body>")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "build/preview/index.html")
    output = parser.parse_args().output.resolve()
    if output.suffix.lower() != ".html":
        parser.error("--output must be an HTML file")
    page = render_preview(preview_data())
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(page, encoding="utf-8")
    print(output.as_uri())


if __name__ == "__main__":
    main()
