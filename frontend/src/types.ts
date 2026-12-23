interface ElaraDecisionRow {
  entry_time: string;
  market_timestamp?: string | null;
  symbol: string;
  direction: string;
  status: string;
  entry_reason: string;
  trace_id: string;
  execution_id: string;
  mode: string;
  strategy_id: string;
  confidence: number | null;
}

interface PaperBar {
  timestamp: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  equity: number;
  net_pnl: number;
}

interface MarketQuotes {
  timeframe?: string;
  available_symbols?: Array<{
    symbol: string;
    price: number | null;
    change_pct?: number | null;
    trend?: number[];
    updated_at?: number;
  }>;
}

interface TradingSnapshot {
  mode: "paper" | "live" | "unknown";
  symbol: string | null;
  as_of: string | null;
  health: { trader: string; exchange: string; feed: string | null; blocked: boolean | null; stale: boolean };
  account: null | {
    equity: number;
    cash: number;
    available_cash: number;
    realized_pnl: number;
    unrealized_pnl: number;
    net_pnl: number;
    fees: number;
    drawdown_pct: number;
    exposure_pct: number | null;
    order_count: number;
    initial_cash: number;
  };
  positions: Array<{
    symbol: string; amount: number; avg_price: number; mark_price: number; unrealized_pnl: number;
  }>;
  pending_orders: Array<{
    execution_id: string; symbol: string; side: string; price: number; amount: number;
    remaining: number; status: string;
  }>;
  history: PaperBar[];
  strategies: Array<{
    strategy_id: string; decisions: number; fills: number; realized_pnl: number; fees: number;
  }>;
  decisions: ElaraDecisionRow[];
  integrity_ok: boolean | null;
}

interface ElaraDecisionReplay {
  trace_id: string;
  integrity_ok: boolean;
  report: { summary: string; reasons: string[]; outcome: string; regime: string };
}

type PortalFetch = <T>(url: string, options: RequestInit) => Promise<{
  ok: boolean; status: number; data: T;
} | null>;
