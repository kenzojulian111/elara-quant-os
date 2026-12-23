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
        this.nav = Array.from(document.querySelectorAll(".desk-nav [data-code]"));
        this.quoteNumbers = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
        this.smallNumbers = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 });
        const workspace = this.el("apex-legacy-workspace");
        const toggle = this.el("apex-operations");
        const showOperations = (show) => {
            workspace.hidden = !show;
            toggle.setAttribute("aria-expanded", String(show));
            toggle.textContent = "Operations console " + (show ? "▴" : "▾");
            if (show)
                window.dispatchEvent(new Event("resize"));
        };
        this.bindChoice(".desk-nav [data-code]", btn => {
            this.el("cmd-status").textContent = "";
            const section = btn.dataset.code;
            const deep = ["MKT", "SYS", "OPS"].includes(section);
            if (deep || section === "MON")
                showOperations(deep);
            const admin = this.el("admin-workspace").classList.contains("active-workspace");
            const target = admin && ["MKT", "SYS"].includes(section)
                ? document.querySelector(section === "MKT" ? ".bento-admin-market" : ".bento-admin-health")
                : this.el(btn.getAttribute("aria-controls"));
            target?.scrollIntoView?.({ block: deep || section === "MON" ? "start" : "nearest" });
            if (section === "LOG")
                this.search.focus();
            if (section !== "MON" && !window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
                target?.animate?.([{ outline: "1px solid var(--apex-amber)" }, { outline: "1px solid transparent" }], 1250);
            }
        });
        this.nav.forEach((button, i) => {
            button.title = button.dataset.code + " · Alt+" + (i + 1);
            button.setAttribute("aria-keyshortcuts", "Alt+" + (i + 1));
        });
        toggle.onclick = () => this.command(workspace.hidden ? "OPS" : "MON");
        const clock = () => this.set("utc", new Date().toISOString().slice(11, 19) + " UTC");
        clock();
        window.setInterval(clock, 1000);
        this.bindChoice("[data-bars]", btn => { this.bars = Number(btn.dataset.bars); this.charts(); });
        this.bindChoice("[data-series]", btn => {
            this.series = btn.dataset.series === "equity" ? "equity" : "net_pnl";
            this.charts();
        });
        this.el("apex-insight-details-btn").onclick = () => this.command("SYS");
        this.el("apex-impressions-see-all").onclick = () => this.command("MKT");
        this.el("apex-refresh").onclick = () => this.refresh();
        this.el("apex-latest").onclick = () => this.showReport(this.snapshot?.decisions[0]?.trace_id);
        this.dialog.addEventListener("close", () => this.replayRequest?.abort());
        this.search.addEventListener("input", () => this.ledger());
        window.addEventListener("keydown", event => {
            if (this.dialog.open)
                return;
            if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && this.nav[Number(event.key) - 1]) {
                event.preventDefault();
                this.nav[Number(event.key) - 1].click();
            }
            if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
                event.preventDefault();
                const input = this.el("quick-command");
                input.focus();
                input.select();
            }
        });
    }
    command(input) {
        const code = input.trim().toUpperCase();
        if (code === "HELP")
            return this.nav.map(btn => btn.dataset.code + " " + btn.textContent).join("  ·  ");
        const button = this.nav.find(btn => btn.dataset.code === code);
        if (!button)
            return null;
        button.click();
        return "";
    }
    el(id) { return document.getElementById(id); }
    set(id, value) {
        this.el("apex-" + id).textContent = value || "—";
    }
    amount(n) {
        return n != null && Number.isFinite(n) ? this.amounts.format(n) : "—";
    }
    quote(n) {
        return n != null && Number.isFinite(n) && Math.abs(n) >= 1 ? this.quoteNumbers.format(n) : this.amount(n);
    }
    money(n) {
        return n != null && Math.abs(n) < 1 && Math.abs(n) >= .0001 ? this.smallNumbers.format(n) : this.quote(n);
    }
    tone(element, n) {
        element.classList.toggle("apex-delta-up", (n ?? 0) > 0);
        element.classList.toggle("apex-delta-down", (n ?? 0) < 0);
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
                notes.push("As of " + data.as_of.replace("T", " ").replace(/(Z|\+00:00)$/, " UTC"));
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
        this.set("kpi-pnl", this.money(account?.net_pnl));
        this.set("return", account && account.initial_cash > 0
            ? this.percent(100 * account.net_pnl / account.initial_cash) : null);
        this.tone(this.el("apex-return"), account?.net_pnl);
        this.tone(this.el("apex-kpi-pnl"), account?.net_pnl);
        this.tone(this.el("apex-unrealized"), account?.unrealized_pnl);
        this.tone(this.el("apex-realized"), account?.realized_pnl);
        this.tone(this.el("apex-integrity"), audit == null ? 0 : audit ? 1 : -1);
        this.tone(this.el("apex-blocked"), health?.blocked == null ? 0 : health.blocked ? -1 : 1);
        this.set("position-count", account && data ? String(data.positions.length) : null);
        this.set("kpi-orders", account && data ? String(data.pending_orders.length) : null);
        this.set("orders-total", account ? account.order_count + " total" : null);
        this.set("drawdown", this.percent(account?.drawdown_pct));
        this.set("exposure", account?.exposure_pct != null ? this.percent(account.exposure_pct) : null);
        this.set("total-equity", this.money(account?.equity));
        this.set("quote", ["Portfolio equity", data?.symbol?.split("/")[1]].filter(Boolean).join(" · "));
        this.set("realized", this.money(account?.realized_pnl));
        this.set("unrealized", this.money(account?.unrealized_pnl));
        this.set("cash", this.money(account?.available_cash));
        this.set("fees", this.money(account?.fees));
        this.set("market-headline-symbol", data?.symbol);
        const rows = audit === true ? data.decisions : [];
        const last = rows[0];
        this.set("signal", last && [last.symbol, last.direction].join(" · "));
        const meter = this.el("apex-confidence-meter");
        meter.hidden = !Number.isFinite(last?.confidence);
        meter.value = last?.confidence ?? 0;
        this.set("confidence", meter.hidden ? null : this.percent(100 * meter.value));
        this.set("strategy", last?.strategy_id);
        this.set("outcome", last?.status ?? (audit === true ? "No decisions yet" : "No verified audit data"));
        this.el("apex-latest").disabled = !last?.trace_id;
        this.el("apex-outcome").dataset.state = last?.status || "";
        this.charts();
        this.table("positions", data?.positions.map(p => [p.symbol, this.amount(p.amount), this.quote(p.avg_price),
            this.quote(p.mark_price), this.money(p.unrealized_pnl)]) ?? [], account ? "No open positions" : "Account unavailable");
        this.table("orders", data?.pending_orders.map(o => [o.symbol, o.side, this.amount(o.price), this.amount(o.amount),
            this.amount(o.remaining), o.status, o.execution_id]) ?? [], account ? "No pending orders" : "Account unavailable");
        this.table("strategies", audit === true ? data.strategies.map(s => [s.strategy_id, s.decisions, s.fills,
            this.money(s.realized_pnl), this.money(s.fees)]) : [], audit === true ? "No strategy activity" : "No verified audit data");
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
            const timestamp = new Date(row.market_timestamp || row.entry_time);
            const utc = Number.isFinite(timestamp.getTime()) ? timestamp.toISOString().slice(11, 19) : "—";
            const detail = (value, title) => {
                const text = document.createElement("span");
                text.title = title;
                text.textContent = value;
                return text;
            };
            const reason = row.entry_reason?.split(" | trace=")[0] || "";
            const status = detail(row.status.replace(/^paper_/, "").replace(/_/g, " "), reason);
            status.dataset.state = row.status;
            const ids = [row.trace_id, row.execution_id].filter(Boolean).join(" ");
            const signal = detail(row.direction.replace(/_/g, " "), reason);
            this.tone(signal, /long|buy/.test(row.direction) ? 1 : /short|sell|exit/.test(row.direction) ? -1 : 0);
            const timing = row.market_timestamp ? "Market " + row.market_timestamp + " · Recorded " + row.entry_time : row.entry_time;
            return [detail(utc, timing), detail(row.symbol, row.strategy_id), signal,
                row.confidence == null ? "—" : this.percent(100 * row.confidence), status, detail(ids || "—", ids), button];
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
    updateChange(bars) {
        const start = bars[0]?.open;
        const delta = bars.length && start > 0 ? bars[bars.length - 1].close - start : null;
        const sign = delta != null && delta > 0 ? "+" : "";
        this.set("price-change", delta == null ? null : sign + this.quote(delta) + " (" + sign + this.percent(100 * delta / start) + ")");
        this.tone(this.el("apex-price-change"), delta);
    }
    renderWatchlist(crypto, stock) {
        const quotes = [crypto, stock].flatMap((group, i) => (group.available_symbols ?? []).map(quote => ({
            ...quote, kind: i === 0 ? "crypto" : "stock", period: group.timeframe || "—",
        })));
        const periods = [...new Set(quotes.map(row => row.period))];
        this.set("watch-note", quotes.length ? quotes.length + " instruments · " +
            (periods.length > 1 ? "Mixed windows" : periods[0] + " window") : "Market feed unavailable");
        this.table("watch", quotes.map(row => {
            const symbol = document.createElement("button");
            symbol.type = "button";
            symbol.textContent = row.symbol;
            const stamp = new Date((row.updated_at || 0) * 1000);
            const time = row.updated_at && Number.isFinite(stamp.getTime()) ? stamp.toISOString() : "No timestamp";
            symbol.title = [row.kind, row.period, time].join(" · ");
            symbol.onclick = () => {
                this.command("MKT");
                const select = this.el("user-" + row.kind + "-symbol-select");
                select.value = row.symbol;
                select.dispatchEvent(new Event("change"));
            };
            const change = document.createElement("span");
            change.textContent = ((row.change_pct ?? 0) > 0 ? "+" : "") + this.percent(row.change_pct);
            this.tone(change, row.change_pct);
            const trend = document.createElement("span");
            this.tone(trend, row.change_pct);
            const prices = row.trend ?? [];
            if (prices.length > 1 && prices.every(Number.isFinite)) {
                const low = Math.min(...prices), high = Math.max(...prices);
                const graph = document.createElementNS("http://www.w3.org/2000/svg", "svg");
                graph.setAttribute("viewBox", "0 0 64 20");
                graph.setAttribute("aria-hidden", "true");
                const line = document.createElementNS(graph.namespaceURI, "polyline");
                line.setAttribute("points", prices.map((p, i) => (i * 64 / (prices.length - 1)) + "," +
                    (high === low ? 10 : 18 - 16 * (p - low) / (high - low))).join(" "));
                graph.append(line);
                trend.append(graph);
            }
            else
                trend.textContent = "—";
            return [symbol, this.quote(row.price), change, trend];
        }), "No cached quotes");
    }
    charts() {
        if (!this.chartResize && typeof ResizeObserver !== "undefined") {
            this.chartResize = new ResizeObserver(() => this.charts());
            this.chartResize.observe(this.el("apex-market-chart"));
            this.chartResize.observe(this.el("apex-portfolio-chart"));
        }
        const history = this.snapshot?.integrity_ok === true ? this.snapshot.history : [];
        const bars = history.slice(-this.bars);
        const last = bars[bars.length - 1];
        this.set("market-headline-price", this.quote(last?.close));
        this.set("bar-detail", last && this.barDetail(last));
        this.updateChange(bars);
        // Warm the average with earlier verified closes, even when the display window is short.
        const averages = bars.map((_, i) => {
            const end = history.length - bars.length + i + 1;
            return end < 20 ? null : history.slice(end - 20, end).reduce((sum, bar) => sum + bar.close, 0) / 20;
        });
        this.plot("market-chart", bars, "ohlc", averages);
        this.plot("portfolio-chart", bars, this.series);
    }
    barDetail(bar) {
        return [["O", bar.open], ["H", bar.high], ["L", bar.low], ["C", bar.close], ["Vol", bar.volume]]
            .map(([key, value]) => key + " " + this.quote(Number(value))).join(" · ");
    }
    plot(id, bars, key, averages = []) {
        const host = this.el("apex-" + id);
        const market = key === "ohlc";
        const values = bars.flatMap(b => key === "ohlc" ? [b.open, b.low, b.high, b.close] : [b[key]]);
        values.push(...averages.filter((v) => v != null));
        const times = bars.map(b => Date.parse(b.timestamp));
        if (!bars.length || !values.every(Number.isFinite) || !times.every(Number.isFinite)
            || (market && bars.some(b => !Number.isFinite(b.volume) || b.volume < 0))) {
            host.onkeydown = null;
            for (const attr of ["tabindex", "role", "aria-label", "aria-valuemin", "aria-valuemax", "aria-valuenow", "aria-valuetext"]) {
                host.removeAttribute(attr);
            }
            const empty = document.createElement("div");
            empty.className = "apex-chart-empty";
            const message = document.createElement("span");
            message.textContent = bars.length ? "Incomplete history" : this.snapshot?.integrity_ok === false
                ? "Unverified history" : market ? "No recorded candles" : "No portfolio history";
            empty.append(message);
            host.replaceChildren(empty);
            return;
        }
        const width = host.clientWidth || (market ? 640 : 310);
        const height = host.clientHeight || (market ? 280 : 118);
        const high = Math.max(...values);
        const low = Math.min(...values);
        const digits = high === low ? 4 : Math.min(8, Math.max(2, 2 - Math.floor(Math.log10(high - low))));
        const scale = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: digits });
        const axis = 12 + 7 * Math.max(scale.format(high).length, scale.format(low).length);
        const left = 2, right = width - axis, top = 25, bottom = height - 20;
        const base = bottom - (market ? Math.round(height * .2) : 4);
        const dx = (right - left) / bars.length;
        const x = (i) => left + (i + .5) * dx;
        const y = (value) => high === low ? (base + top) / 2 : base - (value - low) / (high - low) * (base - top);
        const valueAt = (i) => key === "ohlc" ? bars[i].close : bars[i][key];
        const last = bars.length - 1;
        const latestY = y(valueAt(last));
        const chart = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        chart.setAttribute("viewBox", "0 0 " + width + " " + height);
        chart.setAttribute("class", "apex-chart");
        chart.setAttribute("aria-hidden", "true");
        const draw = (tag, attrs) => {
            const item = document.createElementNS("http://www.w3.org/2000/svg", tag);
            for (const [name, value] of Object.entries(attrs))
                item.setAttribute(name, String(value));
            chart.append(item);
            return item;
        };
        const label = (x, y, text = "", anchor = "start") => {
            const item = draw("text", { x, y, "text-anchor": anchor });
            item.textContent = text;
            return item;
        };
        const grid = (x1, y1, x2, y2) => draw("line", { x1, y1, x2, y2, class: "grid-line" });
        const steps = high === low ? 1 : market ? 4 : 2;
        for (let i = 0; i <= steps; i++) {
            const v = low + (high - low) * i / steps;
            const py = high === low ? i ? base : top : y(v);
            grid(left, py, right, py);
            if (high !== low && Math.abs(py - latestY) > 16)
                label(width - 4, py, scale.format(v), "end");
        }
        const stamps = times.map(ms => new Date(ms).toISOString());
        const span = times[last] - times[0];
        const multiDay = span >= 86400000;
        const tick = (stamp) => multiDay ? stamp.slice(5, 16).replace("T", " ") : stamp.slice(11, span < 60000 ? 19 : 16);
        const intervals = Math.min(last, Math.max(1, Math.floor((right - left) / (multiDay ? 120 : 80))));
        for (let i = 0; i <= intervals; i++) {
            const idx = intervals ? Math.round(i * last / intervals) : 0;
            const px = x(idx);
            grid(px, top, px, bottom);
            const anchor = intervals && i === 0 ? "start" : intervals && i === intervals ? "end" : "middle";
            label(px, height - 8, tick(stamps[idx]), anchor);
        }
        grid(right, top, right, bottom);
        grid(left, bottom, right, bottom);
        const side = (bar) => bar.close >= bar.open ? "var(--apex-emerald)" : "var(--apex-rose)";
        const tone = market ? side(bars[last]) : "var(--apex-accent-blue)";
        if (market) {
            const volume = Math.max(...bars.map(b => b.volume));
            const body = Math.max(.75, Math.min(dx * .7, 18));
            const points = [];
            bars.forEach((bar, i) => {
                const stroke = side(bar);
                const px = x(i);
                draw("path", { d: "M" + px + " " + y(bar.high) + "V" + y(bar.low), stroke, "stroke-width": 1 });
                const from = y(Math.max(bar.open, bar.close));
                const size = Math.abs(y(bar.close) - y(bar.open));
                draw("path", { d: "M" + px + " " + from + "v" + Math.max(1, size), stroke, "stroke-width": body });
                if (bar.volume) {
                    const h = bar.volume / volume * (bottom - base - 13);
                    draw("rect", { x: px - body / 2, y: bottom - h, width: body, height: h, fill: stroke, class: "volume-bar" });
                }
                const avg = averages[i];
                if (avg != null)
                    points.push(px + "," + y(avg));
            });
            const latestAverage = averages[last];
            if (points.length === 1 && latestAverage != null) {
                draw("circle", { cx: x(last), cy: y(latestAverage), r: 2.5, fill: "var(--apex-amber)" });
            }
            else if (points.length) {
                draw("polyline", { points: points.join(" "), class: "ma-line" });
            }
            label(width - 4, bottom - 10, "VOL", "end");
        }
        else {
            const points = bars.map((_, i) => x(i) + "," + y(valueAt(i))).join(" ");
            draw("polygon", { points: x(0) + "," + bottom + " " + points + " " + x(last) + "," + bottom, fill: tone, opacity: .1 });
            draw("polyline", { points, stroke: tone, class: "equity-line" });
            draw("circle", { cx: x(last), cy: latestY, r: 2.5, fill: tone });
        }
        draw("line", { x1: left, x2: right, y1: latestY, y2: latestY, stroke: tone, "stroke-dasharray": "3 3", opacity: .7 });
        draw("rect", { x: right, y: latestY - 8, width: axis, height: 16, fill: tone });
        label(width - 4, latestY, scale.format(valueAt(last)), "end").classList.add("last-value");
        const readout = label(left, 10);
        readout.classList.add(market ? "ma-value" : "equity-value");
        const stamp = label(width - 4, 10, "", "end");
        const cursor = draw("line", { y1: top - 3, y2: bottom, class: "chart-cursor" });
        const point = draw("circle", { r: 3, class: "chart-point" });
        let selected = last;
        const inspect = (index) => {
            selected = Math.min(last, Math.max(0, index));
            const bar = bars[selected];
            const px = String(x(selected));
            cursor.setAttribute("x1", px);
            cursor.setAttribute("x2", px);
            point.setAttribute("cx", px);
            point.setAttribute("cy", String(y(valueAt(selected))));
            point.setAttribute("fill", market ? side(bar) : tone);
            const avg = averages[selected];
            const metric = key === "equity" ? "EQ " : "P&L ";
            readout.textContent = market ? "MA20 " + (avg == null ? "—" : scale.format(avg)) : metric + this.quote(valueAt(selected));
            const compact = width < 7 * (readout.textContent.length + 23);
            stamp.textContent = stamps[selected].slice(compact ? 11 : 0, 19).replace("T", " ") + "Z";
            if (market)
                this.set("bar-detail", this.barDetail(bar));
            host.setAttribute("aria-valuenow", String(selected + 1));
            host.setAttribute("aria-valuetext", bar.timestamp + " · " + (market ? this.barDetail(bar) + " · " : "") + readout.textContent);
        };
        host.tabIndex = 0;
        host.setAttribute("role", "slider");
        host.setAttribute("aria-label", market ? "Market candles" : key === "equity" ? "Equity" : "Net P&L");
        host.setAttribute("aria-valuemin", "1");
        host.setAttribute("aria-valuemax", String(bars.length));
        host.onkeydown = event => {
            const move = { ArrowLeft: selected - 1, ArrowRight: selected + 1, Home: 0, End: last };
            if (event.key in move) {
                event.preventDefault();
                inspect(move[event.key]);
            }
        };
        chart.onpointerdown = chart.onpointermove = event => {
            const rect = chart.getBoundingClientRect();
            if (rect.width)
                inspect(Math.floor(((event.clientX - rect.left) * width / rect.width - left) / dx));
        };
        chart.onpointerleave = () => inspect(last);
        host.replaceChildren(chart);
        inspect(last);
    }
}
