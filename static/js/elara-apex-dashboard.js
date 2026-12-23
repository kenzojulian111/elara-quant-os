"use strict";
// Loaded as a classic script before elara-portal.js. The portal owns auth and refresh scheduling.
class ElaraApexDashboardController {
    constructor(request, syncDecisions) {
        this.request = request;
        this.syncDecisions = syncDecisions;
        this.snapshot = null;
        this.bars = 60;
        this.series = "equity";
        this.pending = false;
        this.search = document.getElementById("apex-table-search");
        this.dialog = document.getElementById("apex-replay");
        this.amounts = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 8 });
        const sections = {
            dashboard: "apex-hero-top", projects: "apex-market-section", calendar: "apex-ledger-card",
            reporting: "apex-legacy-workspace", employees: "apex-inventory", support: "apex-health-section",
        };
        const scroll = (section) => {
            if (section === "settings")
                return this.el("open-account").click();
            const admin = this.el("admin-workspace").classList.contains("active-workspace");
            const target = admin && ["projects", "support"].includes(section)
                ? document.querySelector(section === "projects" ? ".bento-admin-market" : ".bento-admin-health")
                : this.el(sections[section]);
            target?.scrollIntoView({ behavior: "smooth" });
        };
        this.bindChoice("[data-apex-nav]", btn => scroll(btn.dataset.apexNav));
        this.bindChoice("[data-bars]", btn => { this.bars = Number(btn.dataset.bars); this.charts(); });
        this.bindChoice("[data-series]", btn => {
            this.series = btn.dataset.series === "equity" ? "equity" : "net_pnl";
            this.charts();
        });
        this.el("apex-insight-details-btn").onclick = () => scroll("support");
        this.el("apex-impressions-see-all").onclick = () => scroll("projects");
        this.el("apex-refresh").onclick = () => this.refresh();
        this.el("apex-latest").onclick = () => this.showReport(this.snapshot?.decisions[0]?.trace_id);
        this.dialog.addEventListener("close", () => this.replayRequest?.abort());
        this.search.addEventListener("input", () => this.ledger());
        window.addEventListener("keydown", event => {
            if (!this.dialog.open && (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
                event.preventDefault();
                const input = this.el("quick-command");
                input.focus();
                input.select();
            }
        });
    }
    el(id) { return document.getElementById(id); }
    set(id, value) {
        this.el("apex-" + id).textContent = value || "—";
    }
    amount(n) {
        return n != null && Number.isFinite(n) ? this.amounts.format(n) : "—";
    }
    percent(n) {
        return n != null && Number.isFinite(n) ? n.toFixed(2) + "%" : "—";
    }
    bindChoice(selector, select) {
        const buttons = document.querySelectorAll(selector);
        buttons.forEach(button => button.addEventListener("click", () => {
            buttons.forEach(other => {
                other.classList.toggle("is-active", button === other);
                other.setAttribute("aria-pressed", String(button === other));
            });
            select(button);
        }));
    }
    async get(url, controller = new AbortController()) {
        const timeout = window.setTimeout(() => controller.abort(), 10000);
        try {
            const reply = await this.request(url, { signal: controller.signal, cache: "no-store" });
            if (reply?.status === 409)
                throw Error("Audit integrity failed");
            if (!reply?.ok || controller.signal.aborted)
                throw Error("Request failed");
            return reply.data;
        }
        finally {
            window.clearTimeout(timeout);
        }
    }
    async refresh() {
        if (this.pending)
            return;
        this.pending = true;
        const button = this.el("apex-refresh");
        button.disabled = true;
        try {
            const data = await this.get("/api/trading/dashboard");
            if (!data?.health || !["paper", "live", "unknown"].includes(data.mode))
                throw Error("Missing snapshot");
            this.render(data);
        }
        catch {
            this.render(null);
        }
        finally {
            this.pending = button.disabled = false;
        }
    }
    render(data) {
        if (this.dialog.open && (data?.integrity_ok !== true || data.mode !== this.snapshot?.mode)) {
            this.dialog.close();
        }
        this.snapshot = data;
        const account = data?.account;
        const health = data?.health;
        const audit = data?.integrity_ok;
        const mode = data?.mode ?? "unknown";
        this.set("mode", mode.toUpperCase());
        this.el("apex-mode").dataset.mode = mode;
        const notes = [];
        if (!data)
            notes.push("Trading data unavailable. Retry refresh.");
        else {
            if (health?.stale)
                notes.push("Stale trader heartbeat");
            if (audit === false)
                notes.push("Audit integrity failed");
            if (!account)
                notes.push("Account unavailable");
            if (data.as_of)
                notes.push("As of " + data.as_of);
            else
                notes.push("No market timestamp");
        }
        this.set("freshness", notes.join(" · "));
        this.el("apex-freshness").classList.toggle("apex-warning", !account || !!health?.stale || audit === false);
        this.set("trader", health?.trader);
        this.set("exchange", health?.exchange);
        this.set("feed", health?.feed);
        this.set("blocked", health?.blocked == null ? null : health.blocked ? "Blocked" : "Off");
        this.set("integrity", audit == null ? "Unavailable" : audit ? "Verified" : "Failed");
        this.set("kpi-pnl", this.amount(account?.net_pnl));
        this.set("return", account && account.initial_cash > 0
            ? this.percent(100 * account.net_pnl / account.initial_cash) : null);
        this.el("apex-return").classList.toggle("apex-delta-up", (account?.net_pnl ?? 0) > 0);
        this.el("apex-return").classList.toggle("apex-delta-down", (account?.net_pnl ?? 0) < 0);
        this.set("kpi-orders", account && data ? String(data.pending_orders.length) : null);
        this.set("orders-total", account ? account.order_count + " total" : null);
        this.set("drawdown", this.percent(account?.drawdown_pct));
        this.set("exposure", account?.exposure_pct != null ? this.percent(account.exposure_pct) + " exposed" : null);
        this.set("total-equity", this.amount(account?.equity));
        this.set("quote", ["Portfolio equity", data?.symbol?.split("/")[1]].filter(Boolean).join(" · "));
        this.set("realized", this.amount(account?.realized_pnl));
        this.set("unrealized", this.amount(account?.unrealized_pnl));
        this.set("cash", this.amount(account?.available_cash));
        this.set("fees", this.amount(account?.fees));
        this.set("market-headline-symbol", data?.symbol);
        const rows = audit === true ? data.decisions : [];
        const last = rows[0];
        this.set("signal", last && [last.symbol, last.direction].join(" · "));
        this.set("strategy", last?.strategy_id);
        this.set("outcome", last?.status ?? (audit === true ? "No decisions yet" : "No verified audit data"));
        this.el("apex-latest").disabled = !last?.trace_id;
        this.charts();
        this.table("positions", data?.positions.map(p => [p.symbol, this.amount(p.amount), this.amount(p.avg_price),
            this.amount(p.mark_price), this.amount(p.unrealized_pnl)]) ?? [], account ? "No open positions" : "Account unavailable");
        this.table("orders", data?.pending_orders.map(o => [o.symbol, o.side, this.amount(o.price), this.amount(o.amount),
            this.amount(o.remaining), o.status, o.execution_id]) ?? [], account ? "No pending orders" : "Account unavailable");
        this.table("strategies", audit === true ? data.strategies.map(s => [s.strategy_id, s.decisions, s.fills,
            this.amount(s.realized_pnl), this.amount(s.fees)]) : [], audit === true ? "No strategy activity" : "No verified audit data");
        this.ledger();
        this.syncDecisions(rows, audit === true ? "No decisions yet" : "No verified audit data");
    }
    table(id, rows, empty) {
        const body = this.el("apex-" + id);
        const headers = body.closest("table").tHead.rows[0].cells;
        body.replaceChildren();
        if (!rows.length) {
            const cell = body.insertRow().insertCell();
            cell.colSpan = headers.length;
            cell.textContent = empty;
        }
        for (const row of rows) {
            const tr = body.insertRow();
            row.forEach((value, index) => {
                const cell = tr.insertCell();
                cell.dataset.label = headers[index].textContent;
                if (value instanceof HTMLElement)
                    cell.append(value);
                else
                    cell.textContent = String(value ?? "—");
            });
        }
    }
    ledger() {
        const verified = this.snapshot?.integrity_ok === true;
        const query = this.search.value.trim().toLowerCase();
        const rows = verified ? this.snapshot.decisions.filter(row => !query || Object.values(row).join(" ").toLowerCase().includes(query)) : [];
        this.table("decision-tbody", rows.map(row => {
            const button = document.createElement("button");
            button.type = "button";
            button.className = "apex-small-btn";
            button.disabled = !row.trace_id;
            button.textContent = "Replay";
            button.onclick = () => this.showReport(row.trace_id);
            const reason = row.entry_reason?.split(" | trace=")[0];
            return [row.symbol + "\n" + (row.strategy_id || "—"), row.direction + "\n" + row.status,
                row.confidence == null ? "—" : this.percent(100 * row.confidence), reason || "—", row.entry_time,
                (row.trace_id || "—") + "\n" + (row.execution_id || "—"), button];
        }), !verified ? "No verified audit data" : query ? "No matching decisions" : "No decisions yet");
    }
    async showReport(trace) {
        if (!trace || !this.snapshot?.integrity_ok)
            return;
        this.replayRequest?.abort();
        const request = this.replayRequest = new AbortController();
        this.set("replay-summary", "Loading decision…");
        this.set("replay-evidence", trace);
        this.set("replay-json");
        this.dialog.showModal();
        try {
            const path = "/api/trading/decisions/" + encodeURIComponent(trace) + "/replay";
            const replay = await this.get(path, request);
            if (!replay.integrity_ok || replay.trace_id !== trace) {
                this.set("replay-summary", "Unable to verify this decision.");
                return;
            }
            const report = replay.report;
            this.set("replay-summary", report.summary);
            this.set("replay-evidence", [trace, report.outcome, report.regime, ...report.reasons].filter(Boolean).join(" · "));
            this.set("replay-json", JSON.stringify(replay, null, 2));
        }
        catch (error) {
            if (request === this.replayRequest) {
                this.set("replay-summary", error instanceof Error && error.message === "Audit integrity failed"
                    ? "Audit integrity failed. Unable to verify this decision." : "Report unavailable. Try replay again.");
            }
        }
    }
    charts() {
        const bars = this.snapshot?.integrity_ok === true ? this.snapshot.history.slice(-this.bars) : [];
        const last = bars[bars.length - 1];
        this.set("market-headline-price", this.amount(last?.close));
        this.set("bar-detail", last && this.barDetail(last));
        this.plot("market-chart", bars, "ohlc");
        this.plot("portfolio-chart", bars, this.series);
    }
    barDetail(bar) {
        return [["O", bar.open], ["H", bar.high], ["L", bar.low], ["C", bar.close], ["Vol", bar.volume]]
            .map(([key, value]) => key + " " + this.amount(Number(value))).join(" · ");
    }
    plot(id, bars, key) {
        const host = this.el("apex-" + id);
        const values = bars.flatMap(b => key === "ohlc" ? [b.open, b.low, b.high, b.close] : [b[key]]);
        if (!bars.length || !values.every(Number.isFinite)) {
            host.onkeydown = null;
            for (const attr of ["tabindex", "role", "aria-label", "aria-valuemin", "aria-valuemax", "aria-valuenow", "aria-valuetext"]) {
                host.removeAttribute(attr);
            }
            host.textContent = bars.length ? "Incomplete history" : "No recorded history";
            return;
        }
        const high = Math.max(...values);
        const low = Math.min(...values);
        const dx = 480 / bars.length;
        const x = (index) => (index + .5) * dx;
        const y = (value) => high === low ? 100 : 190 - 180 * (value - low) / (high - low);
        const chart = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        chart.setAttribute("viewBox", "0 0 480 200");
        chart.setAttribute("preserveAspectRatio", "none");
        const path = (d, color, width) => {
            const item = document.createElementNS(chart.namespaceURI, "path");
            item.setAttribute("d", d);
            item.setAttribute("stroke", "var(--apex-" + color + ")");
            item.setAttribute("stroke-width", String(width));
            item.setAttribute("fill", "none");
            chart.append(item);
        };
        if (key === "ohlc") {
            bars.forEach((bar, index) => {
                const color = bar.close >= bar.open ? "emerald" : "rose";
                const line = "M" + x(index) + " ";
                path(line + y(bar.high) + "V" + y(bar.low), color, 1.5);
                const top = y(Math.max(bar.open, bar.close));
                path(line + top + "v" + Math.max(1.5, Math.abs(y(bar.close) - y(bar.open))), color, Math.min(dx * .72, 26));
            });
        }
        else {
            const points = bars.map((bar, index) => x(index) + " " + y(bar[key]));
            path("M" + points.join("L") + (bars.length === 1 ? "h5" : ""), "accent-blue", 4);
        }
        const scale = document.createElement("div");
        scale.textContent = this.amount(low) + " – " + this.amount(high);
        const label = document.createElement("div");
        const cursor = document.createElementNS(chart.namespaceURI, "line");
        cursor.setAttribute("y2", "200");
        cursor.setAttribute("stroke", "currentColor");
        cursor.setAttribute("stroke-dasharray", "4");
        chart.append(cursor);
        let selected = bars.length - 1;
        const inspect = (index) => {
            selected = Math.min(bars.length - 1, Math.max(0, index));
            const bar = bars[selected];
            cursor.setAttribute("x1", String(x(selected)));
            cursor.setAttribute("x2", String(x(selected)));
            label.textContent = bar.timestamp + (key === "ohlc" ? "" : " · " + this.amount(bar[key]));
            if (key === "ohlc")
                this.set("bar-detail", this.barDetail(bar));
            host.setAttribute("aria-valuenow", String(selected + 1));
            host.setAttribute("aria-valuetext", label.textContent + (key === "ohlc" ? " " + this.barDetail(bar) : ""));
        };
        host.tabIndex = 0;
        host.setAttribute("role", "slider");
        host.setAttribute("aria-label", key === "ohlc" ? "Market candles" : key === "equity" ? "Equity" : "Net P&L");
        host.setAttribute("aria-valuemin", "1");
        host.setAttribute("aria-valuemax", String(bars.length));
        host.onkeydown = event => {
            if (["ArrowLeft", "ArrowRight"].includes(event.key)) {
                event.preventDefault();
                inspect(selected + (event.key === "ArrowLeft" ? -1 : 1));
            }
        };
        chart.onpointermove = event => {
            const bounds = chart.getBoundingClientRect();
            inspect(Math.floor((event.clientX - bounds.left) * bars.length / bounds.width));
        };
        chart.onpointerleave = () => inspect(bars.length - 1);
        host.replaceChildren(scale, chart, label);
        inspect(selected);
    }
}
