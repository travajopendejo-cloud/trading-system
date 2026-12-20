"""Simple web dashboard with bot controls + /metrics (stdlib only)."""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from core.performance import PERFORMANCE_HTML

STATIC_BG = Path(__file__).resolve().parent.parent / "static" / "dagobert-bg.webp"
STATUS_LOG_LIMIT = 20
STATIC_CACHE = "public, max-age=86400"

logger = logging.getLogger(__name__)

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Multi-Bot Trading Dashboard</title>
  <style>
    :root {
      --bg: #0f1117; --card: #1a1d27; --border: #2a2e3b;
      --text: #e4e6ed; --muted: #8b90a0;
      --green: #22c55e; --red: #ef4444; --blue: #3b82f6;
      --yellow: #eab308; --accent: #6366f1;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      color: var(--text); min-height: 100vh; padding: 24px;
      background: #0b0d12;
    }
    body::before {
      content: "";
      position: fixed;
      inset: 0;
      z-index: -1;
      background-image: linear-gradient(rgba(8, 10, 16, 0.62), rgba(8, 10, 16, 0.74)), url("/static/dagobert-bg.webp");
      background-size: cover;
      background-position: center center;
      background-repeat: no-repeat;
      background-attachment: fixed;
    }
    h1 { font-size: 1.5rem; font-weight: 600; margin-bottom: 4px; }
    .subtitle { color: var(--muted); font-size: 0.875rem; margin-bottom: 24px; }
    .grid { display: grid; gap: 16px; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); }
    .card {
      background: rgba(18, 21, 30, 0.9); border: 1px solid var(--border);
      border-radius: 12px; padding: 20px;
    }
    @media (max-width: 640px) {
      body { padding: 14px; }
    }
    .card h2 {
      font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.05em;
      color: var(--muted); margin-bottom: 12px;
    }
    .stat { font-size: 1.75rem; font-weight: 700; }
    .stat.green { color: var(--green); }
    .stat.red { color: var(--red); }
    .stat.yellow { color: var(--yellow); }
    .bot-row {
      display: flex; align-items: center; justify-content: space-between;
      padding: 12px 0; border-bottom: 1px solid var(--border);
    }
    .bot-row:last-child { border-bottom: none; }
    .bot-name { font-weight: 600; }
    .badge {
      display: inline-block; padding: 2px 10px; border-radius: 999px;
      font-size: 0.75rem; font-weight: 600;
    }
    .badge.running { background: rgba(34,197,94,0.15); color: var(--green); }
    .badge.stopped { background: rgba(139,144,160,0.15); color: var(--muted); }
    .badge.error { background: rgba(239,68,68,0.15); color: var(--red); }
    .btn {
      border: none; border-radius: 8px; padding: 6px 14px; font-size: 0.8rem;
      font-weight: 600; cursor: pointer; transition: opacity 0.15s;
    }
    .btn:hover { opacity: 0.85; }
    .btn:disabled { opacity: 0.4; cursor: not-allowed; }
    .btn-start { background: var(--green); color: #fff; }
    .btn-stop { background: var(--red); color: #fff; }
    .btn-all { background: var(--accent); color: #fff; margin-right: 8px; }
    .controls { margin-top: 16px; display: flex; gap: 8px; flex-wrap: wrap; }
    #year-pnl table, .positions table { width: 100%; border-collapse: collapse; font-size: 0.78rem; }
    #year-pnl th, #year-pnl td {
      text-align: right; padding: 6px 5px; border-bottom: 1px solid var(--border); white-space: nowrap;
    }
    #year-pnl th:first-child, #year-pnl td:first-child { text-align: left; }
    .positions th, .positions td {
      text-align: left; padding: 8px 4px; border-bottom: 1px solid var(--border);
    }
    .positions th { color: var(--muted); font-weight: 500; }
    .refresh { color: var(--muted); font-size: 0.75rem; margin-top: 16px; }
    .header { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 8px; }
    .mode-badge {
      background: rgba(99,102,241,0.2); color: var(--accent);
      padding: 4px 12px; border-radius: 999px; font-size: 0.75rem; font-weight: 600;
    }
    a.metrics-link { color: var(--accent); font-size: 0.8rem; }
  </style>
</head>
<body>
  <div class="header">
    <div>
      <h1>Multi-Bot Trading System</h1>
      <p class="subtitle">Live monitoring & controls · <a class="metrics-link" href="/performance">Performance</a> · <a class="metrics-link" href="/metrics" target="_blank">Prometheus metrics</a></p>
      <p class="subtitle">Risk mode: Moderate</p>
      <p class="subtitle">Meme sniper is not leveraged.</p>
      <p class="subtitle">Paper forward test - did not pass all backtest criteria yet</p>
      <p class="subtitle">Swing: Paper forward test – did not pass all backtest criteria</p>
      <p class="subtitle">Shorts: on at half size, only when Bitcoin is under its 200-day average.</p>
      <p class="subtitle" id="sniper-line"></p>
      <p class="subtitle" id="storage-line">Storage: local · last heartbeat —</p>
    </div>
    <span class="mode-badge" id="mode">—</span>
  </div>

  <div class="card" id="risk-guard" style="margin-bottom: 16px;">
    <h2>Risk mode: Moderate</h2>
    <div id="risk-guard-body" style="color:var(--muted)">Loading…</div>
  </div>

  <div class="card" id="sniper-rejects" style="margin-bottom: 16px;">
    <h2>Meme sniper skipped trades</h2>
    <div id="sniper-reject-body" style="color:var(--muted)">No skipped tokens yet.</div>
  </div>

  <div class="card" id="copy-test" style="margin-bottom: 16px;">
    <h2>Paper copy test</h2>
    <div id="copy-test-body" style="color:var(--muted)">Loading…</div>
    <p class="refresh">This is a measurement only. It does not copy with the live wallet switch, and it does not spend the sniper's $200. Each try is $10 from a separate $100 paper bucket. The public Solana RPC is often slow or rate-limited, so a dropped socket falls back to a 60 second poll.</p>
  </div>

  <div class="card" id="desk-results" style="margin-bottom: 16px;">
    <h2>Hyperliquid desk</h2>
    <div id="desk-results-body" style="color:var(--muted)">Loading…</div>
    <p class="refresh">Equity includes open trades. Realized P&L and open P&L are shown separately.</p>
  </div>

  <div class="card" id="benchmark" style="margin-bottom: 16px;">
    <h2>Monthly Bitcoin buyer</h2>
    <div id="benchmark-body" style="color:var(--muted)">Loading…</div>
    <p class="refresh">A paper yardstick only. It does not change the trading account, the drawdown, or the risk brakes.</p>
  </div>

  <div class="card" id="stocks" style="margin-bottom: 16px;">
    <h2>Long-term stock pot</h2>
    <div id="stocks-body" style="color:var(--muted)">Loading…</div>
    <p class="refresh">A paper yardstick only. US prices may be delayed. It does not change the crypto account.</p>
  </div>

  <div class="card" id="insider" style="margin-bottom: 16px;">
    <h2>Insider cluster buys</h2>
    <div id="insider-body" style="color:var(--muted)">Loading…</div>
    <p class="refresh">A paper yardstick only. It reads SEC Form 4 filings. US prices may be delayed. It does not change the crypto account.</p>
  </div>

  <div class="card" id="peter-calls" style="margin-bottom: 16px;">
    <h2>Peter's calls vs the bot</h2>
    <div id="peter-calls-body" style="color:var(--muted)">Loading…</div>
    <p class="refresh">Paper only. Need 20-30 closed calls before this means much. It does not change the crypto account.</p>
  </div>

  <div class="card" id="copy-pots" style="margin-bottom: 16px;">
    <h2>Copy pots</h2>
    <div id="copy-pots-body" style="color:var(--muted)">Loading…</div>
    <p class="refresh">Paper only. Each pot is separate from the others and from the main account. Full fills are at /api/copy-pot.</p>
  </div>

  <div class="card" id="year-pnl" style="margin-bottom: 20px; overflow-x: auto;">
    <h2 id="year-pnl-title">This year's closed P&amp;L</h2>
    <div id="year-pnl-body" style="color:var(--muted)">Loading…</div>
    <p class="refresh">Green is a winning month, red is a losing month. A blank month had no closed trade. Win rates use only days and months that closed a trade.</p>
  </div>

  <div class="card" style="margin-bottom: 20px;">
    <h2>Portfolio split</h2>
    <div id="allocation-list"></div>
    <p class="refresh">The meme sniper's share is <code>portfolio_share</code> in config/global.yaml. Use 0.10 to 0.30. The other bots split the rest.</p>
  </div>

  <div id="stale-warning" class="card" style="display:none;margin-bottom:16px;color:var(--red)"></div>

  <div class="grid" style="margin-bottom: 20px;">
    <div class="card"><h2>Equity</h2><div class="stat" id="equity">—</div></div>
    <div class="card"><h2>Drawdown</h2><div class="stat" id="drawdown">—</div></div>
    <div class="card"><h2>Open Positions</h2><div class="stat" id="positions-count">—</div></div>
    <div class="card"><h2>Daily PnL</h2><div class="stat" id="daily-pnl">—</div></div>
  </div>

  <div class="grid">
    <div class="card">
      <h2>Bots</h2>
      <div id="bots-list"></div>
      <div class="controls">
        <button class="btn btn-all" onclick="controlAll('start')">Start All</button>
        <button class="btn btn-stop" onclick="controlAll('stop')">Stop All</button>
      </div>
    </div>

    <div class="card positions">
      <h2>Open Positions</h2>
      <table>
        <thead><tr><th>Bot</th><th>Symbol</th><th>Side</th><th>Size</th><th>Entry</th><th>Mark</th></tr></thead>
        <tbody id="positions-body">
          <tr><td colspan="6" style="color:var(--muted)">No open positions</td></tr>
        </tbody>
      </table>
    </div>

    <div class="card positions" style="grid-column: 1 / -1;">
      <h2>Trade log <button type="button" class="btn" id="full-log" onclick="loadFullLog()">Show full history</button></h2>
      <table>
        <thead>
          <tr>
            <th>When</th>
            <th>Bot</th>
            <th>What happened</th>
            <th>Realized</th>
          </tr>
        </thead>
        <tbody id="trade-log-body">
          <tr><td colspan="4" style="color:var(--muted)">No fills yet</td></tr>
        </tbody>
      </table>
    </div>

    <div class="card positions" style="grid-column: 1 / -1;">
      <h2>Closed trades</h2>
      <table>
        <thead>
          <tr>
            <th>Bot</th>
            <th>Symbol</th>
            <th>Side</th>
            <th>Size</th>
            <th>Entry</th>
            <th>Exit</th>
            <th>PnL</th>
            <th>Closed</th>
          </tr>
        </thead>
        <tbody id="trades-body">
          <tr><td colspan="8" style="color:var(--muted)">No closed trades yet</td></tr>
        </tbody>
      </table>
    </div>
  </div>

  <p class="refresh">Refreshes every 3 minutes, and only while this tab is visible · <span id="last-update"></span></p>

  <script>
    function heatCell(value) {
      if (value == null) return '<td style="color:var(--muted)">·</td>';
      const bg = value > 0 ? 'rgba(34,197,94,0.38)' : value < 0 ? 'rgba(239,68,68,0.38)' : 'transparent';
      const text = (value > 0 ? '+' : '') + fmt(value);
      return `<td style="background:${bg};text-align:right">${text}</td>`;
    }
    function rate(value) {
      return value == null ? '—' : Number(value).toFixed(1) + '%';
    }
    function yearTable(calendar) {
      const rows = calendar.rows || [];
      if (!rows.length) return '<p>No closed trades yet.</p>';
      const head = (calendar.months || []).map(name => `<th>${name}</th>`).join('');
      const body = rows.map(row => `<tr>
        <td>${row.name}</td>
        ${(row.months || []).map(heatCell).join('')}
        ${heatCell(row.ytd || 0)}
        <td>${rate(row.win_days_pct)}</td>
        <td>${rate(row.win_months_pct)}</td>
      </tr>`).join('');
      return `<table><thead><tr><th>Bot</th>${head}<th>Year to date</th><th>Winning days</th><th>Winning months</th></tr></thead><tbody>${body}</tbody></table>`;
    }

    function render(data) {
      document.getElementById('mode').textContent = (data.mode || '—').toUpperCase();
      const storageLine = document.getElementById('storage-line');
      if (storageLine) {
        const mode = data.storage_mode || 'local';
        const beat = data.last_heartbeat || 'no ping yet';
        storageLine.textContent = 'Storage: ' + mode + ' · last heartbeat ' + beat;
      }
      const sniperLine = document.getElementById('sniper-line');
      const sniper = data.sniper;
      if (sniperLine) {
        if (!sniper) {
          sniperLine.textContent = '';
        } else if (sniper.enabled) {
          const names = (sniper.tracked_wallets || []).join(', ') || 'none';
          const off = (sniper.disabled_wallets || []).join(', ');
          const bank = sniper.capital == null ? '' : ' · paper bankroll $' + Number(sniper.capital).toFixed(2);
          const copying = (sniper.copying || []).join(', ') || 'nobody (the latest wallet check did not pass)';
          sniperLine.textContent = 'Meme sniper: PAPER only' + bank + ' · watching ' + names + ' · copying ' + copying + (off ? ' · off: ' + off : '');
        } else {
          const off = (sniper.disabled_wallets || []).join(', ');
          sniperLine.textContent = 'Meme sniper: paper bot is not running' + (off ? ' · off: ' + off : '');
        }
        const copyEl = document.getElementById('copy-test-body');
        if (copyEl) {
          const copy = (sniper && sniper.copy_test) || {};
          const wallets = copy.wallets || [];
          const feed = copy.feed || {};
          const lines = wallets.map(row => {
            if (!row.trades) return row.wallet + ': no finished paper copies yet.';
            const lag = row.median_latency_seconds == null ? 'no delay yet' : Number(row.median_latency_seconds).toFixed(1) + ' seconds median delay';
            return row.wallet + ': ' + row.trades + ' paper copies, ' + lag
              + ', won ' + row.wins + ' of ' + row.trades
              + ', our result $' + Number(row.our_net_pnl_usd).toFixed(2)
              + ' versus their $' + Number(row.wallet_net_pnl_usd).toFixed(2) + '.';
          });
          const link = feed.mode ? ' Feed: ' + feed.mode + (feed.connected ? ', socket up.' : ', socket down.') : '';
          copyEl.textContent = (lines.join(' ') || 'Paper copy test has not reported yet.') + link;
        }
        const benchEl = document.getElementById('benchmark-body');
        if (benchEl) {
          const bench = data.benchmark || {};
          const dip = bench.dip_text || 'Dip buy at $40k: waiting.';
          if (!bench.buys_done) {
            benchEl.textContent = (bench.stale
              ? 'Waiting for a fresh Bitcoin price. It will not buy while the mark is stale. '
              : 'The monthly Bitcoin buyer has not bought yet. ') + dip;
          } else {
            const ret = bench.return_pct == null ? 'no mark yet' : Number(bench.return_pct).toFixed(1) + '%';
            const book = bench.book_return_pct == null ? 'not measured yet' : Number(bench.book_return_pct).toFixed(1) + '%';
            const opening = bench.opening_capped
              ? 'The starting buy used the whole budget, because the budget is under $2,000. '
              : 'The first buy was a larger $' + Number(bench.opening_buy).toFixed(2) + ' starting buy. ';
            benchEl.textContent = opening + dip + ' '
              + 'Invested $' + Number(bench.invested).toFixed(2)
              + ' of $' + Number(bench.budget).toFixed(2)
              + ' in ' + bench.buys_done + ' of ' + bench.buys_planned + ' buys. '
              + 'Holds ' + Number(bench.btc).toFixed(6) + ' BTC. '
              + 'Average buy price $' + Number(bench.average_price).toFixed(2) + '. '
              + 'Worth $' + (bench.value == null ? '—' : Number(bench.value).toFixed(2))
              + ', return ' + ret + '. '
              + 'Since ' + (bench.started_at || 'the start')
              + ', the trading book is ' + book
              + ' and this buyer is ' + ret + '.';
          }
        }
        const stocksEl = document.getElementById('stocks-body');
        if (stocksEl) {
          const stocks = data.stocks || {};
          const holdings = (stocks.holdings || []).map(row => {
            if (!row.shares) return row.symbol + ' (' + row.name + '): no shares yet.';
            const ret = row.return_pct == null ? 'no price yet' : Number(row.return_pct).toFixed(1) + '%';
            return row.symbol + ' (' + row.name + '): ' + Number(row.shares).toFixed(4) + ' shares, average $'
              + Number(row.average_price).toFixed(2) + ', worth $'
              + (row.value == null ? '—' : Number(row.value).toFixed(2)) + ', return ' + ret + '.';
          });
          const pot = stocks.buys_done
            ? 'Invested $' + Number(stocks.invested).toFixed(2) + ' of $' + Number(stocks.budget).toFixed(2)
              + ' in ' + stocks.buys_done + ' of ' + stocks.buys_planned + ' buys. Worth $'
              + (stocks.value == null ? '—' : Number(stocks.value).toFixed(2))
              + ', return ' + (stocks.return_pct == null ? 'no price yet. ' : Number(stocks.return_pct).toFixed(1) + '%. ')
            : 'No shares yet. ';
          stocksEl.textContent = pot + (stocks.next_buy || '') + ' ' + holdings.join(' ')
            + ' ' + (stocks.delayed || 'US prices may be delayed.');
        }
        const insiderEl = document.getElementById('insider-body');
        if (insiderEl) {
          const book = data.insider || {};
          const open = (book.open_positions || []).map(row => {
            const names = (row.insiders || []).join(', ') || 'insiders';
            const ret = row.return_pct == null ? 'no price yet' : Number(row.return_pct).toFixed(1) + '%';
            const now = row.current_price == null ? 'no price yet' : '$' + Number(row.current_price).toFixed(2);
            return row.symbol + ', ' + names + ', entered $' + Number(row.entry_price).toFixed(2)
              + ', now ' + now + ', return ' + ret + '.';
          });
          const win = book.win_rate_pct == null ? 'no closed trades yet' : book.win_rate_pct + '% of closed trades won';
          const potRet = book.return_pct == null ? 'no trades yet' : Number(book.return_pct).toFixed(1) + '%';
          const spy = book.spy_return_pct == null
            ? 'SPY comparison starts with the first trade'
            : 'SPY ' + Number(book.spy_return_pct).toFixed(1) + '% over the same period';
          const skipped = book.skipped_full
            ? ' Skipped ' + book.skipped_full + ' signals because 10 positions were already open.'
            : '';
          insiderEl.textContent = (open.join(' ') || 'No open positions.')
            + ' Closed trades: ' + (book.closed_count || 0) + ', ' + win + '.'
            + ' Pot return ' + potRet + ', ' + spy + '.'
            + skipped + ' ' + (book.schedule || '') + ' US prices may be delayed.';
        }
        const peterEl = document.getElementById('peter-calls-body');
        if (peterEl) {
          const peter = data.peter_calls || {};
          const money = (value) => value == null ? '—' : '$' + Number(value).toFixed(2);
          const pct = (value) => value == null ? 'not measured yet' : Number(value).toFixed(1) + '%';
          const openCalls = (peter.open_calls || []).map(row =>
            row.symbol + ' ' + row.side + ', entered ' + money(row.entry) + ', now ' + money(row.mark)
            + ', P&L ' + money(row.pnl) + '.'
          );
          const closedCalls = (peter.closed_calls || []).map(row =>
            row.symbol + ' ' + row.side + ' closed, P&L ' + money(row.pnl)
            + ', ' + (row.r == null ? 'no R' : Number(row.r).toFixed(2) + 'R') + '.'
          );
          const bad = (peter.invalid_calls || []).map(row =>
            (row.symbol || row.id || 'A call') + ': ' + row.reason + '.'
          );
          const compare = peter.comparison || {};
          const wins = peter.win_rate_pct == null ? 'no closed calls yet' : peter.win_rate_pct + '% won';
          const avg = peter.average_r == null ? 'no average R yet' : 'average R ' + Number(peter.average_r).toFixed(2);
          const halt = peter.halted ? ' The pot is down 30%, so new calls are paused.' : '';
          peterEl.textContent = 'Equity ' + money(peter.equity) + ' of ' + money(peter.budget)
            + ', return ' + pct(peter.return_pct) + '. '
            + (openCalls.join(' ') || 'No open calls.') + ' '
            + 'Closed ' + (peter.closed_count || 0) + ' calls, ' + wins + ', ' + avg + '. '
            + closedCalls.join(' ') + ' '
            + (bad.join(' ') ? 'Not taken: ' + bad.join(' ') + ' ' : '')
            + 'Since ' + (peter.started_at || 'the start')
            + ', this pot is ' + pct(peter.return_pct)
            + '. The Hyperliquid desk is ' + pct(compare.desk_return_pct)
            + ', the trend bot is ' + pct(compare.trend_return_pct)
            + ', and the Bitcoin buyer is ' + pct(compare.benchmark_return_pct) + '. '
            + (peter.funding || 'Funding is ignored.')
            + halt
            + ' Need 20-30 closed calls before this means much.';
        }
        const deskEl = document.getElementById('desk-results-body');
        if (deskEl) {
          const desk = data.hyperliquid || {};
          const positions = (desk.positions || []).map(row =>
            row.side + ' ' + row.symbol + ' at ' + Number(row.leverage).toFixed(2) + 'x, stop ' + row.stop
          ).join('; ');
          const win = desk.win_rate_pct == null ? 'no closed trades yet' : desk.win_rate_pct + '% of closed trades won';
          const research = data.research || {};
          const researchLine = research.ran_at
            ? ' Last research ' + research.ran_at + '. Mode: ' + (desk.mode || research.mode || 'active') + '.'
            : ' Research has not run yet.';
          const stake = desk.stake_line ? desk.stake_line + '. ' : '';
          const onStake = desk.return_pct == null ? '' : ' Return ' + Number(desk.return_pct).toFixed(2) + '% of the stake.';
          deskEl.textContent = 'Paper forward test. ' + stake
            + 'Equity $' + Number(desk.equity || 0).toFixed(2)
            + ' including open trades.'
            + ' Realized P&L $' + Number(desk.realized_pnl || 0).toFixed(2)
            + '. Open P&L $' + Number(desk.open_pnl || 0).toFixed(2)
            + '. Long P&L $' + Number(desk.long_pnl || 0).toFixed(2)
            + '. Short P&L $' + Number(desk.short_pnl || 0).toFixed(2)
            + '. ' + win
            + '. Fees paid $' + Number(desk.fees_paid || 0).toFixed(2)
            + '. Funding paid $' + Number(desk.funding_paid || 0).toFixed(2)
            + '. ' + (positions || 'No open positions.')
            + onStake
            + researchLine;
        }
        const rejectEl = document.getElementById('sniper-reject-body');
        if (rejectEl) {
          const rows = (sniper && sniper.rejections) || [];
          rejectEl.textContent = rows.length
            ? rows.map(row => row.symbol + ': ' + row.reason).join(' | ')
            : 'No skipped tokens yet.';
        }
      }

      const copyPotsEl = document.getElementById('copy-pots-body');
      if (copyPotsEl) {
        const potMoney = (value) => value == null ? '—' : '$' + Number(value).toFixed(2);
        const pots = Array.isArray(data.copy_pots) && data.copy_pots.length
          ? data.copy_pots
          : (data.copy_pot ? [data.copy_pot] : []);
        const copyPotLine = (pot) => {
          const lastFills = (pot.recent_fills || []).map(row => row.symbol + ' ' + row.side);
          const count = pot.open_count != null ? Number(pot.open_count) : (pot.open_positions || []).length;
          const copyHalt = pot.halted ? ' New copies are paused because this pot is down 30%.' : '';
          return (pot.label || 'Copy pot') + ': Equity ' + potMoney(pot.equity) + ' of ' + potMoney(pot.budget)
            + '. P&L ' + potMoney(pot.pnl)
            + '. Drawdown ' + (pot.drawdown_pct == null ? '—' : Number(pot.drawdown_pct).toFixed(1) + '%')
            + '. ' + count + ' open position' + (count === 1 ? '' : 's')
            + '. Last fills: ' + (lastFills.join(', ') || 'none yet.')
            + copyHalt;
        };
        copyPotsEl.replaceChildren();
        if (!pots.length) {
          copyPotsEl.textContent = 'No copy pots.';
        } else {
          pots.forEach(pot => {
            const line = document.createElement('div');
            line.textContent = copyPotLine(pot);
            copyPotsEl.appendChild(line);
          });
        }
      }

      const equity = data.equity ?? 0;
      const equityEl = document.getElementById('equity');
      equityEl.textContent = fmt(equity);
      equityEl.className = 'stat' + (equity >= (data.initial_equity || 10000) ? ' green' : ' red');

      const dd = data.drawdown_pct ?? 0;
      const ddEl = document.getElementById('drawdown');
      ddEl.textContent = dd.toFixed(2) + '%';
      ddEl.className = 'stat' + (dd > 5 ? ' red' : dd > 2 ? ' yellow' : '');

      document.getElementById('positions-count').textContent = data.open_positions ?? 0;

      const guardEl = document.getElementById('risk-guard-body');
      if (guardEl) {
        const guard = data.risk_guard || {};
        const paused = (guard.paused_bots || []).join(', ');
        guardEl.textContent = (guard.label || 'Normal. Full paper size.')
          + (guard.drawdown_pct == null ? '' : ' Drawdown ' + Number(guard.drawdown_pct).toFixed(1) + '%.')
          + (paused ? ' Paused: ' + paused + '.' : '');
      }

      const yearEl = document.getElementById('year-pnl-body');
      const yearTitle = document.getElementById('year-pnl-title');
      if (yearEl) {
        const calendar = data.calendar || {};
        if (yearTitle) yearTitle.textContent = 'Closed P&L in ' + (calendar.year || '');
        yearEl.innerHTML = yearTable(calendar);
      }

      const allocEl = document.getElementById('allocation-list');
      if (allocEl) {
        const alloc = data.allocation || [];
        allocEl.innerHTML = alloc.length === 0
          ? '<p style="color:var(--muted)">Allocation appears when the app is running.</p>'
          : alloc.map(a => `<div class="bot-row"><div class="bot-name">${a.name}</div><div>${Number(a.pct).toFixed(1)}% · ${fmt(a.usd)}</div></div>`).join('');
      }

      const pnl = data.daily_pnl ?? 0;
      const pnlEl = document.getElementById('daily-pnl');
      pnlEl.textContent = (pnl >= 0 ? '+' : '') + fmt(pnl);
      pnlEl.className = 'stat' + (pnl >= 0 ? ' green' : ' red');

      // Bots
      const botsEl = document.getElementById('bots-list');
      botsEl.innerHTML = '';
      (data.bots || []).forEach(bot => {
        const statusClass = bot.status === 'running' ? 'running' : bot.status === 'error' ? 'error' : 'stopped';
        const row = document.createElement('div');
        row.className = 'bot-row';
        row.innerHTML = `
          <div>
            <div class="bot-name">${bot.name}</div>
            <span class="badge ${statusClass}">${bot.status}</span>
            ${bot.note ? `<div style="color:var(--muted);font-size:0.8rem;margin-top:4px">${bot.note}</div>` : ''}
            <span style="color:var(--muted);font-size:0.75rem;margin-left:8px">${bot.symbols || ''}</span>
          </div>
          <div>
            ${bot.status === 'running'
              ? `<button class="btn btn-stop" onclick="control('${bot.name}','stop')">Stop</button>`
              : `<button class="btn btn-start" onclick="control('${bot.name}','start')">Start</button>`}
          </div>`;
        botsEl.appendChild(row);
      });

      // Open Positions
      const warn = document.getElementById('stale-warning');
      const positions = data.positions || [];
      const stale = positions.filter(p => p.stale);
      if (warn) {
        if (stale.length) {
          const ages = stale.map(p => Number(p.price_age_seconds)).filter(n => !Number.isNaN(n) && n >= 0);
          const oldest = ages.length ? Math.max.apply(null, ages) : null;
          const ageText = oldest == null
            ? 'The last good price has no timestamp.'
            : 'The oldest of those prices is ' + oldest + ' seconds old.';
          warn.style.display = 'block';
          warn.textContent = 'Stale prices: ' + stale.length + ' open position'
            + (stale.length === 1 ? '' : 's')
            + ' could not be refreshed. ' + ageText
            + ' The mark is the last good price, not the entry.';
        } else {
          warn.style.display = 'none';
          warn.textContent = '';
        }
      }
      const tbody = document.getElementById('positions-body');
      tbody.innerHTML = positions.length === 0
        ? '<tr><td colspan="6" style="color:var(--muted)">No open positions</td></tr>'
        : positions.map(p => `
          <tr>
            <td>${p.bot}</td>
            <td>${p.symbol}${p.stale ? ' (stale)' : ''}</td>
            <td style="color:${p.side === 'long' ? 'var(--green)' : 'var(--red)'}">${p.side}</td>
            <td>${Number(p.amount).toFixed(5)}${p.notional ? ' ($' + Number(p.notional).toFixed(0) + ')' : ''}</td>
            <td>${fmtPx(p.entry_price)}</td>
            <td>${p.mark_price == null ? '—' : fmtPx(p.mark_price)}${p.profit_lock ? '<div style="color:var(--muted);font-size:0.75rem;margin-top:4px">' + p.profit_lock + '</div>' : ''}</td>
          </tr>`).join('');

      if (!showFullLog) paintLog(data.trade_log || []);

      // Closed trades
      const tradesBody = document.getElementById('trades-body');
      const trades = data.closed_trades || [];
      tradesBody.innerHTML = trades.length === 0
        ? '<tr><td colspan="8" style="color:var(--muted)">No closed trades yet</td></tr>'
        : trades.map(t => {
            const pnlColor = t.pnl >= 0 ? 'var(--green)' : 'var(--red)';
            const sideColor = t.side === 'long' ? 'var(--green)' : 'var(--red)';
            const closedTime = t.closed_at ? new Date(t.closed_at).toLocaleTimeString() : '—';
            return `
              <tr>
                <td>${t.bot}</td>
                <td>${t.symbol}</td>
                <td style="color:${sideColor}">${t.side}</td>
                <td>${Number(t.amount).toFixed(5)}</td>
                <td>${fmtPx(t.entry_price)}</td>
                <td>${fmtPx(t.exit_price)}</td>
                <td style="color:${pnlColor}">${t.pnl >= 0 ? '+' : ''}${Number(t.pnl).toFixed(2)}</td>
                <td>${closedTime}</td>
              </tr>`;
          }).join('');

      document.getElementById('last-update').textContent = new Date().toLocaleTimeString();
    }

    async function control(bot, action) {
      try {
        await fetch('/api/control', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({bot, action})
        });
        setTimeout(fetchStatus, 500);
      } catch (e) {
        console.error(e);
      }
    }

    async function controlAll(action) {
      try {
        await fetch('/api/control', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({bot: 'all', action})
        });
        setTimeout(fetchStatus, 500);
      } catch (e) {
        console.error(e);
      }
    }

    function fmtPx(n) {
      const x = Number(n);
      if (!isFinite(x)) return '—';
      const abs = Math.abs(x);
      if (abs >= 100) return x.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
      if (abs >= 1) return x.toLocaleString(undefined, {maximumFractionDigits: 4});
      if (abs === 0) return '0';
      return x.toLocaleString(undefined, {maximumFractionDigits: 8});
    }

    function fmt(n) {
      if (n == null || isNaN(n)) return '—';
      return Number(n).toLocaleString(undefined, {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2
      });
    }

    let showFullLog = false;
    function paintLog(events) {
      const logBody = document.getElementById('trade-log-body');
      const tradeLog = events || [];
      logBody.innerHTML = tradeLog.length === 0
        ? '<tr><td colspan="4" style="color:var(--muted)">No fills yet</td></tr>'
        : tradeLog.map(event => {
            const pnl = event.realized_pnl;
            const pnlText = pnl == null ? '—' : (pnl >= 0 ? '+' : '') + Number(pnl).toFixed(2);
            const pnlColor = pnl == null ? 'var(--muted)' : (pnl >= 0 ? 'var(--green)' : 'var(--red)');
            const when = event.recorded_at ? String(event.recorded_at).replace('T', ' ').replace('Z', ' UTC') : '—';
            return `
              <tr>
                <td>${when}</td>
                <td>${event.bot || ''}</td>
                <td>${event.summary || ''}</td>
                <td style="color:${pnlColor}">${pnlText}</td>
              </tr>`;
          }).join('');
    }
    async function loadFullLog() {
      showFullLog = true;
      const button = document.getElementById('full-log');
      if (button) button.disabled = true;
      try {
        const data = await (await fetch('/api/trades')).json();
        paintLog(data.trades || []);
      } catch (e) {
        console.error(e);
        if (button) button.disabled = false;
      }
    }

    async function fetchStatus() {
      if (document.hidden) return;
      try {
        const res = await fetch('/api/status');
        const data = await res.json();
        render(data);
      } catch (e) {
        console.error('Status fetch error:', e);
      }
    }
    const POLL_MS = 180000;
    let pollTimer = null;
    function startPolling() {
      if (pollTimer) clearInterval(pollTimer);
      pollTimer = null;
      if (document.hidden) return;
      fetchStatus();
      pollTimer = setInterval(fetchStatus, POLL_MS);
    }
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        if (pollTimer) clearInterval(pollTimer);
        pollTimer = null;
        return;
      }
      startPolling();
    });
    startPolling();
  </script>
</body>
</html>
"""


class DashboardHandler(BaseHTTPRequestHandler):
    get_status: Callable[[], dict[str, Any]] = lambda: {}
    control_bot: Callable[[str, str], dict[str, Any]] = lambda b, a: {}
    get_metrics: Callable[[], bytes] = lambda: b"# no metrics\n"
    get_performance: Callable[[], dict[str, Any]] = lambda: {}
    get_trades: Callable[[], dict[str, Any]] = lambda: {"trades": []}
    get_copy_pot: Callable[[], dict[str, Any]] = lambda: {"fills": []}
    get_copy_test: Callable[[], dict[str, Any]] = lambda: {"summary": [], "trades": []}
    get_research: Callable[[], dict[str, Any]] = lambda: {"ran": False, "rows": []}
    touch_heartbeat: Callable[[], None] | None = None
    nudge_loop: Callable[[], None] | None = None

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _send(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        *,
        cache: str | None = None,
        etag: str | None = None,
        compress: bool = True,
    ) -> None:
        if etag and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            if cache:
                self.send_header("Cache-Control", cache)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        payload = body
        encoding = None
        compressible = content_type.startswith(("application/json", "text/html", "text/javascript", "application/javascript"))
        if compress and compressible and "gzip" in (self.headers.get("Accept-Encoding") or "").lower() and len(body) >= 200:
            payload = gzip.compress(body, compresslevel=6)
            encoding = "gzip"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        if cache:
            self.send_header("Cache-Control", cache)
        if etag:
            self.send_header("ETag", etag)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(payload)

    def do_HEAD(self) -> None:
        """Uptime monitors often send HEAD. A 501 does not count as a healthy ping."""
        self._head_only = True
        try:
            self.do_GET()
        finally:
            self._head_only = False

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html", "/dashboard"):
            self._send(DASHBOARD_HTML.encode(), "text/html; charset=utf-8")
        elif path == "/api/status":
            try:
                # Read the callback from the class so a plain function is not bound to the handler.
                getter = getattr(type(self), "get_status", None)
                data = getter() if getter is not None else {}
                log = data.get("trade_log") if isinstance(data, dict) else None
                if isinstance(log, list) and len(log) > STATUS_LOG_LIMIT:
                    data = dict(data)
                    data["trade_log"] = log[:STATUS_LOG_LIMIT]
                self._send(json.dumps(data).encode(), "application/json")
            except Exception as exc:
                self._send(json.dumps({"error": str(exc)}).encode(), "application/json", 500)
        elif path == "/performance":
            self._send(PERFORMANCE_HTML.encode(), "text/html; charset=utf-8")
        elif path == "/api/reality-check":
            try:
                data = self.get_performance().get("reality_check") or {}
                self._send(json.dumps(data).encode(), "application/json")
            except Exception as exc:
                self._send(json.dumps({"error": str(exc)}).encode(), "application/json", 500)
        elif path == "/api/trades":
            try:
                # Read the callback from the class so a plain function is not bound to the handler.
                getter = getattr(type(self), "get_trades", None)
                data = getter() if getter is not None else {"trades": []}
                self._send(json.dumps(data).encode(), "application/json")
            except Exception as exc:
                self._send(json.dumps({"error": str(exc)}).encode(), "application/json", 500)
        elif path == "/api/copy-pot":
            try:
                getter = getattr(type(self), "get_copy_pot", None)
                data = getter() if getter is not None else {"fills": []}
                self._send(json.dumps(data).encode(), "application/json")
            except Exception as exc:
                self._send(json.dumps({"error": str(exc)}).encode(), "application/json", 500)
        elif path == "/api/research":
            try:
                getter = getattr(type(self), "get_research", None)
                data = getter() if getter is not None else {"ran": False, "rows": []}
                self._send(json.dumps(data).encode(), "application/json")
            except Exception as exc:
                self._send(json.dumps({"error": str(exc)}).encode(), "application/json", 500)
        elif path == "/api/copy-test":
            try:
                getter = getattr(type(self), "get_copy_test", None)
                data = getter() if getter is not None else {"summary": [], "trades": []}
                self._send(json.dumps(data).encode(), "application/json")
            except Exception as exc:
                self._send(json.dumps({"error": str(exc)}).encode(), "application/json", 500)
        elif path == "/api/performance":
            try:
                data = self.get_performance()
                self._send(json.dumps(data).encode(), "application/json")
            except Exception as exc:
                self._send(json.dumps({"error": str(exc)}).encode(), "application/json", 500)
        elif path == "/static/dagobert-bg.webp":
            if STATIC_BG.is_file():
                raw = STATIC_BG.read_bytes()
                tag = '"' + hashlib.sha256(raw).hexdigest()[:16] + '"'
                self._send(raw, "image/webp", cache=STATIC_CACHE, etag=tag, compress=False)
            else:
                self.send_error(404)
        elif path == "/health":
            # A monitor should not build the status page. One tiny JSON body, no trade log.
            # HEAD and GET both wake a dead or stale paper loop. The loop itself writes
            # the heartbeat each pass. GET still records one too, so an old monitor keeps working.
            # A cheap SELECT 1 reopens a dropped connection. If the database stays down,
            # answer 503 so a monitor does not treat the outage as healthy.
            check = getattr(type(self), "database_ok", None)
            if check is not None:
                try:
                    healthy = bool(check())
                except Exception:
                    healthy = False
                if not healthy:
                    self._send(b'{"ok":false,"paper":true}', "application/json", 503, cache="no-store", compress=False)
                    return
            nudge = getattr(type(self), "nudge_loop", None)
            if nudge is not None:
                try:
                    nudge()
                except Exception:
                    logger.warning("health_nudge_failed")
            if not getattr(self, "_head_only", False):
                heartbeat = getattr(type(self), "touch_heartbeat", None)
                try:
                    if heartbeat is not None:
                        heartbeat()
                except Exception:
                    logger.warning("health_heartbeat_failed")
            body = b'{"ok":true,"paper":true}'
            self._send(body, "application/json", cache="no-store", compress=False)
        elif path == "/metrics":
            try:
                body = self.get_metrics()
                self._send(body, "text/plain; version=0.0.4; charset=utf-8")
            except Exception as exc:
                self._send(f"# error: {exc}\n".encode(), "text/plain", 500)
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/control":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                payload = json.loads(body) if body else {}
                result = self.control_bot(payload.get("bot", ""), payload.get("action", ""))
                self._send(json.dumps(result).encode(), "application/json")
            except Exception as exc:
                self._send(json.dumps({"error": str(exc)}).encode(), "application/json", 500)
        else:
            self.send_error(404)


class DashboardServer:
    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 8080,
        get_status: Callable[[], dict[str, Any]] | None = None,
        control_bot: Callable[[str, str], dict[str, Any]] | None = None,
        get_metrics: Callable[[], bytes] | None = None,
        get_performance: Callable[[], dict[str, Any]] | None = None,
        get_trades: Callable[[], dict[str, Any]] | None = None,
        get_copy_pot: Callable[[], dict[str, Any]] | None = None,
        get_copy_test: Callable[[], dict[str, Any]] | None = None,
        get_research: Callable[[], dict[str, Any]] | None = None,
        touch_heartbeat: Callable[[], None] | None = None,
        nudge_loop: Callable[[], None] | None = None,
        database_ok: Callable[[], bool] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self._get_status = get_status or (lambda: {})
        self._control_bot = control_bot or (lambda b, a: {"ok": False})
        self._get_metrics = get_metrics or (lambda: b"# no metrics\n")
        self._get_performance = get_performance or (lambda: {})
        self._get_trades = get_trades or (lambda: {"trades": []})
        self._get_copy_pot = get_copy_pot or (lambda: {"fills": []})
        self._get_copy_test = get_copy_test or (lambda: {"summary": [], "trades": []})
        self._get_research = get_research or (lambda: {"ran": False, "rows": []})
        self._touch_heartbeat = touch_heartbeat
        self._nudge_loop = nudge_loop
        self._database_ok = database_ok
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        handler = DashboardHandler
        handler.get_status = self._get_status  # type: ignore
        handler.control_bot = self._control_bot  # type: ignore
        handler.get_metrics = self._get_metrics  # type: ignore
        handler.get_performance = self._get_performance  # type: ignore
        handler.get_trades = self._get_trades  # type: ignore
        handler.get_copy_pot = self._get_copy_pot  # type: ignore
        handler.get_copy_test = self._get_copy_test  # type: ignore
        handler.get_research = self._get_research  # type: ignore
        handler.touch_heartbeat = self._touch_heartbeat  # type: ignore
        handler.nudge_loop = self._nudge_loop  # type: ignore
        handler.database_ok = self._database_ok  # type: ignore

        self._server = HTTPServer((self.host, self.port), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        logger.info("dashboard_started at http://localhost:%s  (metrics at /metrics)", self.port)

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server = None
            logger.info("dashboard_stopped")
