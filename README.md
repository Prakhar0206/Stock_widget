# Stock Alert Widget

[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%7C%2011-0078D6?logo=windows&logoColor=white)](https://microsoft.com/windows)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://python.org)
[![Tests](https://img.shields.io/badge/Tests-637%20Passed-brightgreen?logo=pytest&logoColor=white)](https://pytest.org)
[![License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Zero Cloud](https://img.shields.io/badge/Privacy-100%25%20Local%20%26%20Redacted-success)](README.md#privacy--security)

An ultra-responsive, privacy-focused desktop Heads-Up Display (HUD) and alert engine for US equities. It lives unobtrusively on your Windows desktop wallpaper, monitors Pre-Market (`PH`), Regular Hours (`RH`), and After-Hours (`AH`) sessions with live ~1-second Regular Hours WebSocket streaming and adaptive REST fallback across a multi-key Finnhub pool, and delivers customizable TradingView-style price and percentage alerts with multi-tier desktop pop-ups, toasts, and audio alarms.

> **Disclaimer**: This is an **alert-only** notification tool. It does **not** connect to any brokerage, never places orders, and does not provide financial or trading advice.

---

## Highlights & Features

### 🕵️ Privacy Hide / Show Toggle (`Alt + Shift + H`)
* **Instant Screen Privacy**: Press **`Alt + Shift + H`** anywhere in Windows—or click **`Hide`** in Edit Mode (hover tooltip reminds you of `Alt + Shift + H`)—to immediately hide both the Main Widget and the Floating Mini Tracker when someone is looking at your screen.
* **Always Active in Background**: Quote polling, WebSocket streaming, alert evaluation, audio alarms, Windows toasts, and alert pop-ups continue running normally while hidden.
* **Quick Glance While Hidden (`Alt + W`)**: Hold **`Alt + W`** at any time while hidden to temporarily peek the Main Widget on top with the latest refreshed prices; releasing **`Alt + W`** hides it immediately again (Mini Tracker stays hidden).
* **One-Key Restore**: Press **`Alt + Shift + H`** again (or `Alt + Shift + W` for Edit Mode) to restore the Main Widget and reopen the Mini Tracker if it was active before hiding.

### 🎯 TradingView-Style Alert System
* **Immediate Atomic Persistence**: Creating, editing, toggling, or deleting an alert saves immediately to `watchlist.json` and `state.json`—never lost if you close Edit Mode without a second save click.
* **`Price ($)` and `Percent (%)` Conditions**:
  * **`Price ($)`**: Trigger against explicit dollar thresholds or upper/lower channel bounds.
  * **`Percent (%)`**: Calculates targets against **`Auto (Buy/Sell -> Prev Close)`**, manual **`Buy Price`** (with optional manual `(buy_price * shares + fees) / shares` adjustment for `HOLD`/`SELL`), **`Sell Price`**, **`Previous Close`**, or an explicit **`Custom Price`** reference entered directly on the alert, with live `$` target previews.
* **All 13 Operators**:
  * **Primary**: `Crossing`, `Crossing Up`, `Crossing Down`, `Greater Than`, `Less Than`.
  * **Expanded (`Show more ▾`)**: `Entering Channel`, `Exiting Channel`, `Inside Channel`, `Outside Channel`, `Moving Up ($)`, `Moving Down ($)`, `Moving Up %`, `Moving Down %` (over a configurable time window).
* **Trigger Modes, Expirations & Session Scopes**:
  * **Triggers**: `Once only` (auto-disarms when hit; 1-click re-enable), `Every time` (with configurable minute cooldown), or `Once per cross (Re-arm)` (re-arms automatically after hysteresis cross-back).
  * **Expirations**: `Open-ended`, `End of trading session`, `End of next trading session`, `1 week`, `1 month`, or `Custom date & time`.
  * **Session Scope**: Restrict any alert to `All Sessions (PH + RH + AH)`, `Regular Hours Only (RH)`, or `Extended Hours Only (PH + AH)`.
* **Custom Messages, 1-Click Chart Links & Optional Manual Trade Fields**:
  * Customize optional alert names and templates under **`< Edit message`** with clickable placeholder chips (`{{ticker}}`, `{{price}}`, `{{target}}`, `{{change_pct}}`, `{{session}}`, `{{time}}`).
  * Tag alerts with `BUY`, `HOLD`, `SELL`, `WATCH`, or `RISK`, reorder stocks smoothly via **60 FPS drag-to-reorder** in Edit Mode (drag via grip handle or row bar with floating preview card, shadow, drop slot, auto-scroll, `Esc` to cancel, and immediate atomic save), and open 1-click charts (`Chart ↗`) directly from row popovers, Stock Editor, Alert Popups, and Alerts Inbox cards.
  * Optional manual trade fields (`Buy Price`, `Shares`, `Sell Price`, `Fees`) on any category (`BUY`, `HOLD`, `SELL`, `WATCH`), plus an optional 2-reading confirmation (`Noisy stock`) filter to suppress 1-tick spikes.

### 🔔 Shifted Multi-Tier Notifications & Centered Alert Card
* **`LOW` (Standard)**: Row highlight flash + Mini Tracker alert pill + Windows Toast + single chime (no pop-up).
* **`MEDIUM` (Important)**: Row highlight flash + Mini Tracker alert pill + centered 10s dark-card Desktop Overlay Popup + Windows Toast + 5s alert sound.
* **`HIGH` (Persistent Alarm)**: Row highlight flash + Mini Tracker critical pill (`🚨`) + centered 10s dark-card Desktop Overlay Popup + persistent Windows Toast + 10s alarm sound + **auto-repeats every 2 minutes until acknowledged** (`Alt + A`, popup **Acknowledge** / `✕`, or clicking the Mini Tracker alert pill).
* **`CUSTOM...`**: Open **`Custom ›`** to pick bespoke combinations of Desktop Popup, Windows Toast, Sound Tone (`none`, `chime`, `beep`, `bell`, `alarm`), Sound Duration (`Once`, `5s`, `10s`, `30s`), and Repeat-until-acknowledged.
* **Centered Dark-Card Pop-Up & Diagnostics**: Styled priority card (`alert` strip, ticker/price hero row, condition summary, `Chart ↗` shortcut, source/data age) centered on the active monitor work area without stealing focus, plus a **`Test Alert`** button inside **`⚙ Settings → Alerts & Sound`** and optional **IST Quiet Hours**.
* **Approaching Alert Proximity Notifications**: Optional `1%` / `2%` / `3%` early warning before an armed alert fires (gentle chime and/or silent Windows toast with `2x` hysteresis reset band and zero HUD clutter), configurable in **`⚙ Settings → Alerts & Sound`**.

### ⚙️ Unified 4-Tab `⚙ Settings` & First-Run API Key Onboarding
* **Plug-and-Play First-Run Setup**: When launched in live mode with zero Finnhub API keys configured, a clean onboarding modal prompts for one or more free Finnhub keys, tests them live, and saves them to `config.json`—starting quotes immediately without terminal env-var setup.
* **4 Organized Settings Tabs** (accessible via **`⚙ Settings`** in Edit Mode, alongside **`? Help`** for a 3-tab Quick Guide covering `Basics`, `Clicks & Shortcuts`, and `Sessions & Alerts`):
  * **`General`**: Toggle per-user **Windows Startup** shortcut and global **`Ctrl + Alt + S`** launch shortcut (auto-configured on live first run so `Ctrl + Alt + S` launches the widget even when closed), choose default **1-Click Chart Provider** (`TradingView`, `Yahoo Finance`, `Finviz`, `Google Finance`, or validated `Custom URL` with `{SYMBOL}`), and open your local data folder (**Open Data Folder**).
  * **`Alerts & Sound`**: Configure **Quiet Hours (IST)**, master sound & Windows toast toggles, default priority, popup duration, `HIGH` repeat interval, **`Test Alert`**, **Market Session Alerts** (`RH` Open & Close or all sessions with independent chime/notification toggles), and **Approaching Alert Notifications** (`1%` / `2%` / `3%`).
  * **`Live Feed & Keys`**: Toggle **Live 1-second WebSocket streaming (`RH`)** and **Extended Hours (`PH` & `AH`)**, view live poll cadence, inspect per-key health & call counts across **combined Environment + App-saved Finnhub keys**, and test/add comma-separated keys or remove app-saved keys live without restarting.
  * **`Appearance`**: Live **Opacity slider** (`50%`–`100%`), **Dark Panel** vs **Transparent** background mode, **Text size** (`Compact` / `Standard` / `Large`), and **Live 1-Second Tick Flash (Regular Hours only)** toggle.

### 📥 Unacknowledged Alerts Inbox & Offline Catch-Up
* **Pure Unacknowledged Inbox**: Collects only missed alerts awaiting your attention—live alerts whose 10s pop-ups timed out while you were away plus alerts triggered while your laptop was closed or the widget was off (no "All History" UI clutter; `alerts_log.jsonl` remains on disk).
* **Async Background Offline Catch-Up**: On startup and laptop wake (`on_wake`), asynchronously fetches missed 1-minute Yahoo Finance OHLC candles across `PH`, `RH`, and `AH` (up to 6 calendar days since `last_active_at`) on a background worker thread so the UI never freezes.
* **Single Summary Notification**: Offline catch-up lights up the `🔔 N` badge and fires one single summary pop-up/toast/chime (`offline_summary`). Dismissing that summary pop-up (`Alt + A` / **Acknowledge**) never clears individual unread offline cards in the inbox, and failed wake fetches automatically retry once live quotes reconnect.
* **Offline Peak vs Live Price & 1-Click Re-Arm**: Deduplicates repeated hits during an offline gap to one card per rule showing first trigger time/price, extreme **Peak** (when moved past trigger), and live **Now** price comparison. Any `Once only` alert hit while offline transitions to `DONE` and offers a 1-click **`↻ Re-arm`** button alongside **`Chart ↗`** right on the inbox card.
* **Clean Single-Bar UI & Quick Controls**: Top bar with unacknowledged counter, **`✓ Acknowledge All`**, and **`Close`** (auto-hides scrollbar when short), plus **`↻` Restart** and **`Alerts (N)`** buttons in Edit Mode, Main Widget **`🔔 N`** bottom-dock badge, Mini Tracker **`🔔 N`** header button, and stock row right-click popover (`Alerts Inbox`).

### 📅 Unified 2-Week Earnings & US/India IPO Calendar
* Click the **Calendar** button in the Command Bento pinned bottom utility dock to swap the desktop widget in-place into a compact **2-week Mon–Sun (7-day) calendar grid** inside a single unified scrollable view (keeps a calm neutral dock icon with a live hover tooltip for upcoming watchlist earnings and India IPOs).
* **Watchlist Earnings Reminders**: Sends a Windows toast + gentle chime **1 day before** and **on earnings day** for stocks in your watchlist (deduped in `state.json`, respects Mute & Quiet Hours, toggleable in **Settings → Alerts & Sound**).
* Combines Finnhub earnings & US IPO filings with free India Mainboard & SME IPO feeds on an isolated background session (respects TTLs and cooldowns, zero network calls in Demo/mock mode).
* Filter by **`All | Earnings | IPOs`**, **`★ Watchlist | Major | All Mkt`**, **`All | US | IN`**, **`Mainboard | SME`**, or switch to the **`All 2w List`** view; step date ranges with **`◀` / `▶`**, jump to **`Today`**, refresh with **`↻`**, pop out into a floating window with **`⤢`**, or return to live stocks with **`← Stocks`** / **`Esc`**.
* **Click-to-Expand Details & Ongoing Bidding Days**: Click any day cell to inspect its events below; ongoing India IPOs appear on every Mon–Fri bidding day with automatic **`DAY 1 / DAY 2 / DAY 3`** badges (skipping weekends) and expanded **`Bidding Day: Day X of Y`**. Click any individual Earnings or US/India IPO card to expand full details (EPS/revenue estimates & actuals, price band, lot size & min investment, dates, subscription, listing gain, and status) with 1-click **`Open Chart ↗`**, **`+ Add to Watchlist`** (pre-filled!), **`Edit Stock`**, and **`Open IPO Page ↗`**.
* **Right-Click Next Earnings**: Right-clicking a stock in either the Main Widget or Mini Tracker displays its upcoming **`Next Earnings`** line inside `StockRowPopover` when available.

### 🪟 Floating Mini Tracker HUD (Always-on-Top)
* **Translucent Compact Panel**: DPI-safe, auto-sized floating companion matching the Command Bento palette (`#0D0F12` canvas, `#14171E`/`#111319` surfaces, `#232730` hairlines, and `#5E6AD2` accent, with live-synced opacity from Appearance settings), freely draggable anywhere with saved monitor-clamped coordinates and global **`Alt + Shift + T`** toggle.
* **In-Place Updates & Overflow Indicators**: Shows `Symbol`, latest `Price` (with optional 700ms Regular-Hours-only green/red **Live Tick Flash**), directional arrow, and `% Change` with aligned fixed-width columns, flicker-free in-place updates, and clickable `▲` / `▼` overflow indicators on long watchlists.
* **Dynamic Alert Pill & Header Controls**: Dedicated `🔔`, `⚙`, and `✕` header buttons; center header turns into a colored alert pill (`🔔` / `🚨`) displaying the live alert count, a hover tooltip with the latest alert details, and 1-click acknowledgment.
* **Right-Click Row Popover & Double-Click to Edit**: Right-clicking any stock row opens the dark **`StockRowPopover`** with Company Name, visual **Day Range bar** (`L`/`H` + `%` position), **Open Chart (`↗`)**, **Edit**, **Alerts Inbox**, **Filter...**, and **Close Mini Tracker** (no intrusive hover popups on stock rows). Double-clicking any row opens Edit Mode directly expanded to that stock.
* **Category & Unlimited Ticker Checklist**: Filter on the fly via the `⚙` icon or popover **`Filter...`** with category pills (`ALL`, `SELL`, `HOLD`, `BUY`, `WATCH`) and an unlimited scrollable ticker checklist (empty selection shows all stocks).
* **Bottom-Dock Mini Switch & Settings Gear (`⚙`)**: Toggle the Mini Tracker directly from **`Alt + Shift + T`** or the `Mini` pill switch on the far right of the pinned bottom utility dock, or click the adjacent `⚙` icon to open Edit Mode (or run `python tools\startup_shortcut.py create` for Windows Startup).

### 🕒 Compact Ticker-Only HUD, Stock Display Filter & Extended Hours (`PH` / `RH` / `AH`)
* **Main Widget Display Filter (`Filter` button & `Filter...` Popover)**: Click the **Filter** button in the Command Bento pinned bottom utility dock (or **`Filter...`** in any row's right-click popover) to choose exactly which stocks appear on the Main HUD using category pills (`ALL`, `SELL`, `HOLD`, `BUY`, `WATCH`) and an independent scrollable ticker checklist stored separately in `state.json` (`main_filter`). Displays a crisp `shown/total` badge when active while hidden stocks continue polling/streaming, staying visible in Edit Mode, and firing all alerts normally.
* **Ticker-Only HUD, Smart Search & Automatic Company Names**: Main HUD rows stay sleek and ticker-only (`Symbol`, `PH`, `RH`, `AH`, `Change`, `Category`, `Warning`, `Alerts`). **`+ Add stock`** supports searching by **ticker or company name** (e.g., `O` → `O`, `ORCL`, `OXY`; `"Take Two"` → `TTWO`) via an instant local A–Z index plus debounced zero-key Yahoo Finance autocomplete (with isolated Finnhub `/search` fallback and `↑`/`↓`/`Enter` keyboard nav). Company names are automatically captured in `+ Add stock` (and extracted for free from Yahoo Finance chart metadata `shortName`/`longName`), saved in `state.json`, and displayed/editable in Edit Mode (`StockEditor`) and the right-click **`StockRowPopover`**.
* **Separate Session Columns & RH-Only Tick Flash**: Both Main HUD and Edit Mode display dedicated Pre-Market (`PH`), Regular Hours (`RH`), and After-Hours (`AH`) columns alongside the latest directional change (`▲`/`▼` `%`). Active session numbers highlight while closed markets switch to a calm, uniform silver/muted off-hours palette, and the brief 700ms green/red live tick flash triggers strictly during Regular Hours (`RH`).
* **Right-Click Row Popover & Double-Click on Main HUD**: Right-clicking any Main HUD stock row opens `StockRowPopover` (Company Name + live Day Range bar or Pre-Market **`PH Range`** + **`Open Chart (SYMBOL) ↗`** + **`Edit SYMBOL...`** + **`Filter...`**); double-clicking any row opens Edit Mode expanded to that stock.
* **Yahoo Finance Supplementation & Live Timeout Backup**: When `extended_hours` is enabled in `Config` (on by default), Yahoo Finance extended-hours chart metadata and 1-minute extended-session bars supplement Finnhub quotes so `PH`, `RH`, and `AH` display live extended prices and retain the last trading day's session closes across `CLOSED`, `PRE`, `REGULAR`, and `AFTER` (with 15-minute cached backfill during `REGULAR`). If Finnhub times out while your internet is online, it accurately flags **`☁️❌`** (*"Finnhub not responding, using Yahoo backup"* instead of blaming Wi-Fi `🚫📶`) and automatically serves live quotes via Yahoo Finance until Finnhub recovers.
* **Quota-Safe Multi-Key Scaling**: Uses up to 48 calls/min per Finnhub key (`calls_per_minute` budget scales automatically with multiple keys); zero telemetry leaves your PC.

### 🚀 Hybrid 1-Second WebSocket Streaming & Adaptive REST Key Pool
* **Live ~1-Second WebSocket Streaming (`RH`)**: Uses `websocket-client` on 1 healthy Finnhub key (up to 50 stocks) during Regular Hours with **1-second coalescing**, **SIP condition-code filtering** (ignores Form T, stale/out-of-sequence, VWAP/prior-reference prints, and >5% odd-lot spikes), full-day 30,000-point `moving_*` history buffers, calm **4-second heartbeat breathing**, and a toggle inside **`⚙ Settings → Live Feed & Keys`**.
* **Zero-Downtime Adaptive REST Fallback & Reconciliation**: While WebSocket streams live in `RH`, background REST relaxes to 60s reconciliation (preserving `prev_close`, `PH`, and `AH`); if the socket drops or is disabled, polling immediately snaps back to Adaptive REST, dynamically computing the fastest safe interval from live healthy keys × watchlist size (**3s floor** in `RH`—e.g. **4s** for 11 stocks on 4 keys—and **12s floor** in `PH`/`AH` matching Yahoo's 12s cache).
* **Smart Quota & SSD Conservation**: Throttles `/stock/market-status` checks to once every 60s when polling faster than 15s, and batches routine price-only `state.json` disk writes to every 30s while saving alerts, edits, and shutdown state immediately.
* **Equal Round-Robin Rotation & Partial Failover**: Distributes REST batches evenly across your combined Finnhub key pool (`FINNHUB_API_KEY`, `FINNHUB_API_KEYS`, `FINNHUB_API_KEY_1`..`10`, plus `config.json` `api_keys`). If a key throttles mid-batch, partial quotes are kept and remaining stocks immediately fail over to the next healthy key.
* **Per-Key Progressive Backoff & Interactive Key Manager**: Exponential 429 cooldowns (`60s` $\to$ `120s` $\to$ `240s`), 401/403 rejected key isolation with automatic recovery, and live key validation, status inspection, call counts, and removal inside **`⚙ Settings → Live Feed & Keys`**.

### 🖥️ Native Windows Desktop & Status Integration
* **Wallpaper Layer Pinning & `Win+D` Immunity**: Lives on the Windows desktop layer (`WorkerW`/`Progman`) beneath active windows, scales across high-DPI & multi-monitor setups, and supports status strip hover tooltips plus right-click row popovers and double-click editing (`click_through: false` by default).
* **Drag-to-Position (`✥ Move`) & `Reset position`**: Click **`✥ Move`** in Edit Mode to preview and drag the compact HUD anywhere across any monitor (clamped to taskbar work areas, persisted in `state.json`, and locked again when done), or hit **`Reset position`** (in Edit Mode or the floating Move bar) to snap back to default top-right.
* **Dynamic Status Strip**: Session icons (`🌅` Pre-Market, `☀️` Regular Open, `🌇` After-Hours, `🌙` Closed), live IST/ET clocks, 35 ms/frame (~28.6 FPS) expanding sonar pulse heartbeat, single-line hover tooltips on status icons, and specific problem badges (`🚫📶` offline, `⏳` rate-limited keys, `🔑❌` rejected keys, `☁️❌` upstream 5xx/timeout).

### 🔒 Privacy & Security
* **100% Local Data**: Zero telemetry or cloud storage. Connects only to Finnhub's quote/status API (plus optional public Yahoo Finance extended-hours chart metadata when `extended_hours` is enabled). All user state lives locally in `%APPDATA%\StockAlertWidget`.
* **Automatic Redaction & Log Archiving**: API keys (headers, query params, env/config keys) and trade financial figures (`shares`, cost fields) are scrubbed from `app.log`, excluded from `alerts_log.jsonl`, and alert logs older than 60 days automatically archive into `alerts_archive/alerts_log_YYYY-MM.jsonl`.

---

## Quick Start

### Option 1: One-Click Launcher (`run_stock_alert_widget.bat`)

The included batch launcher automatically configures Python, sets up a `.venv` virtual environment, installs dependencies, and runs the widget in the background:

```cmd
:: 1. Launch the widget in the background
run_stock_alert_widget.bat

:: Or try demo mode right away (scripted prices, no API keys needed)
run_stock_alert_widget.bat demo
```

### Option 2: Manual PowerShell Setup

```powershell
# 1. Clone repository & change directory
git clone https://github.com/Prakhar0206/Stock_widget.git
cd Stock_widget

# 2. Create and activate virtual environment
py -m venv .venv
.venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Set your Finnhub API Key(s) — or skip and paste keys in the first-run popup
setx FINNHUB_API_KEY "your-finnhub-key"

# 5. Launch the widget in the background
pythonw main.py
```

---

## Finnhub API Key Pool Configuration

You can configure one or more free Finnhub keys in three seamless ways (environment variable keys and `config.json` keys are automatically **combined & deduplicated**):

* During **Regular Hours (`RH`)**, WebSocket streaming delivers **~1s live prices** over 1 healthy key (up to 50 stocks) while Adaptive REST automatically uses your full key pool (`3s` floor in `RH`, `12s` floor in `PH`/`AH`) as backup and reconciliation.

### Option A: In-App Onboarding & `⚙ Settings → Live Feed & Keys` (Easiest)
On live first run with 0 keys, paste one or more comma-separated keys directly into the welcome popup and click **Test & Save**—or manage/add/remove saved keys anytime under **`⚙ Settings → Live Feed & Keys`** without restarting.

### Option B: Windows Environment Variables
Open PowerShell and set your keys via `FINNHUB_API_KEY`, `FINNHUB_API_KEYS` (comma-, semicolon-, or whitespace-separated), or numbered variables `FINNHUB_API_KEY_1` through `FINNHUB_API_KEY_10`:

```powershell
# Option 1: Comma-separated (FINNHUB_API_KEY or FINNHUB_API_KEYS)
setx FINNHUB_API_KEY "key1,key2,key3,key4"
# or: setx FINNHUB_API_KEYS "key1,key2,key3,key4"

# Option 2: Individual numbered variables (FINNHUB_API_KEY_1 through FINNHUB_API_KEY_10)
setx FINNHUB_API_KEY_1 "your_finnhub_key_1"
setx FINNHUB_API_KEY_2 "your_finnhub_key_2"
setx FINNHUB_API_KEY_3 "your_finnhub_key_3"
setx FINNHUB_API_KEY_4 "your_finnhub_key_4"
# ... up to FINNHUB_API_KEY_10
```
*(After running `setx`, reopen your terminal or launcher so the new environment variables take effect).*

### Option C: `config.json`
Keys saved via the UI are stored automatically in `%APPDATA%\StockAlertWidget\config.json` (or you can add them manually):
```json
{
  "poll_seconds": 15,
  "adaptive_polling": true,
  "api_keys": [
    "your_finnhub_key_1",
    "your_finnhub_key_2",
    "your_finnhub_key_3",
    "your_finnhub_key_4"
  ]
}
```

---

## Keyboard Shortcuts

| Shortcut | Action | Description |
|---|---|---|
| **`Alt + Shift + H`** | **Privacy Hide / Show** | Instantly hides or restores both the Main Widget and Mini Tracker while keeping background polling and alerts running. *(Also available via the **Hide** button in Edit Mode).* |
| **`Alt + Shift + W`** | **Toggle Edit Mode** | Brings the widget above other windows (unhiding if hidden) and opens the watchlist & alert manager. `Esc` or 60s of inactivity exits edit mode. |
| **`Alt + Shift + T`** | **Toggle Mini Tracker** | Opens or closes the Floating Mini Tracker companion window from anywhere. |
| **`Alt + A`** | **Acknowledge Alert** | Acknowledges the latest active alert and cancels repeating `HIGH` alarm reminders. |
| **`Alt + M`** | **Toggle Mute** | Instantly mutes/unmutes audio chimes and Windows toasts. |
| **`Alt + W` (Hold)** | **Peek Widget** | Temporarily brings the Main Widget above all open windows with live prices while held (works even while privacy-hidden, hiding again on release). |
| **`Ctrl + Alt + Shift + R`** | **Restart Widget** | Cleanly saves state, stops background threads, and relaunches the widget process. |
| **`Ctrl + Alt + Shift + Q`** | **Force Quit** | Closes the widget and cleanly releases all system hooks and mutexes. |
| **`Ctrl + Alt + S`** | **Launch Widget (When Closed)** | Global Windows shortcut (auto-configured on live first run, toggleable in `⚙ Settings → General`) that starts the widget even when it isn't running. |

---

## Batch Launcher Commands

The `run_stock_alert_widget.bat` script provides a full suite of management commands:

| Command | Description |
|---|---|
| `run_stock_alert_widget.bat` | Starts the widget in the background via `pythonw.exe` (no console window). |
| `run_stock_alert_widget.bat demo [speed\|args]` | Starts in demo mode (`--mock`) with scripted price swings across a safe isolated folder (optional numeric speed multiplier sets `MOCK_SPEED`, e.g., `demo 5`). |
| `run_stock_alert_widget.bat debug [args]` | Starts in foreground console mode to display live logs and tracebacks. |
| `run_stock_alert_widget.bat console [args]` | Alias for `debug` (foreground console mode). |
| `run_stock_alert_widget.bat test [pytest-args]` | Runs the automated `pytest` suite on an isolated hidden Windows desktop via `tools/run_tests_hidden.py` (defaults to `-q`; installs `requirements-dev.txt` if needed). |
| `run_stock_alert_widget.bat startup status` | Checks if the Windows Startup shortcut is configured. |
| `run_stock_alert_widget.bat startup create` | Configures the widget to automatically launch on Windows login. |
| `run_stock_alert_widget.bat startup remove` | Removes the Windows Startup shortcut. |
| `run_stock_alert_widget.bat logs [demo]` | Opens `%APPDATA%\StockAlertWidget` (or `_demo`, or `--data-dir` path) in File Explorer. |
| `run_stock_alert_widget.bat data [demo]` | Alias for `logs`. |
| `run_stock_alert_widget.bat update` | Re-checks and updates all dependencies from `requirements.txt`. |
| `run_stock_alert_widget.bat --data-dir PATH` | Overrides the data directory (also supports `--mock`; forwarded directly to `main.py`). |
| `run_stock_alert_widget.bat help` | Shows launcher usage help (`--help`, `-h`, and `/?` also supported). |

---

## Architecture & Codebase Overview

```text
stock_alert_widget/
├── main.py                  # Entry point, runtime builder, hot-key/config wiring, single-instance mutex
├── app_core.py              # Application controller, alert/proximity/session orchestration, inbox & status views
├── desktop_layer.py         # Win32 desktop pinning, Progman/WorkerW hooks, peek, hide/show, z-order
├── scheduler.py             # Adaptive REST polling scheduler, WS reconciliation cadence, off-hours sleep
├── market_clock.py          # US market hours, NYSE rule calendar, session & expiration helpers
├── config.py                # Config parser, validation, env+config key pool merging/masking, adaptive budget math
├── charts.py                # Chart provider templates, custom URL validation, and safe browser opening
├── symbol_search.py         # Hybrid US stock/ETF ticker & company-name search (local index + Yahoo Finance)
├── models.py                # Domain dataclasses & constants (Alert, TradeInfo, Notification, PriceTick, company names)
├── engine.py                # TradingView-style 13-operator alert state machine & target resolver
├── watchlist.py             # Watchlist parser/serializer with legacy migration & budget validation
├── positions.py             # Decimal trade summary & percentage target math (no guessed fees)
├── data_checks.py           # Price sanity jump filter, feed health tracker, exponential backoff
├── messages.py              # Alert & system warning message formatting with template placeholders
├── notifier.py              # Shifted priority delivery (LOW/MEDIUM/HIGH/CUSTOM), proximity/session chimes & toasts
├── store.py                 # Crash-safe atomic JSON writes, throttled persistence, alert archiving, PII redaction
├── providers/
│   ├── base.py              # QuoteProvider abstract interface & provider error hierarchy
│   ├── calendar_feeds.py    # Isolated Finnhub earnings/US IPO & India Mainboard/SME IPO feeds
│   ├── finnhub.py           # Multi-key round-robin rotation, live key validator, Yahoo PH/AH & company names
│   ├── finnhub_ws.py        # Finnhub Regular Hours ~1s WebSocket stream with SIP filtering & 1s coalescing
│   └── mock.py              # Demo/mock provider with scripted price trajectories
├── tools/
│   ├── build_icons.py       # Pre-renders 4×-supersampled monochrome Lucide PNG icon masks into ui/icons/
│   ├── startup_shortcut.py  # Windows Startup + Ctrl+Alt+S launch shortcut manager & CLI
│   ├── run_tests_hidden.py  # Windows hidden virtual desktop pytest runner (zero flashes / focus stealing)
│   └── make_sample_day.py   # Sample fixture generator for replay/soak verification
└── ui/
    ├── icons/               # Pre-rendered monochrome Lucide PNG alpha masks (34 icons × 12/14/16 px = 102 PNGs)
    ├── icons.py             # Pure-stdlib multi-root-safe icon tinting & per-Tk-root PhotoImage cache
    ├── widget.py            # Ticker-only Canvas HUD, unified in-widget View Stack, Calendar/Filter buttons, RH tick flash, popovers & 60 FPS reorder
    ├── calendar_panel.py    # Unified 2-Week Earnings & US/India IPO Calendar panel & floating pop-out window
    ├── settings.py          # Unified 4-tab Settings panel/dialog (with live Appearance preview) & First-Run API Key onboarding panel
    ├── help.py              # Plain-English 3-tab Help & Quick Guide panel/dialog (Basics, Clicks & Shortcuts, Sessions & Alerts)
    ├── mini_tracker.py      # Compact DPI-safe Mini Tracker HUD, shared StockFilterDialog & right-click popover
    ├── inbox.py             # Clean unacknowledged Alerts Inbox panel/dialog (Peak vs Now, Chart ↗, Re-arm, live sync)
    ├── editor.py            # Edit mode StockEditor (Chart ↗), AlertEditorPanel/AlertDialog & AddStockPanel/AddStockDialog (smart search)
    ├── popup.py             # Centered dark-card desktop alert overlay pop-up with Chart ↗ shortcut
    └── common.py            # Dark palette, Day Range metrics & StockRowPopover card, Tk timers & widgets
```

---

## Data & Configuration

All runtime and persistent user data is kept isolated in `%APPDATA%\StockAlertWidget`:

| File | Purpose |
|---|---|
| `config.json` | Settings (`poll_seconds`, `adaptive_polling` `true`, `stale_after_seconds` `180`, `max_symbols` `30`, `level_rearm_band_pct` `"0.5"`, `default_priority` `"MEDIUM"`, `pop_seconds` `10`, `escalation_seconds` `120`, `sound` `true`, `toast` `true`, `quiet_hours_ist` `null`, `hotkeys_enabled` `true`, `extended_hours` `true`, `look` `{opacity, background_mode, size, ...}`, `api_keys` `[]` combined with env keys). |
| `watchlist.json` | Current stock watchlist, optional manual trade details (`buy_price`, `shares`, `sell_price`, `fees`), and alert rules. |
| `watchlist.last_good.json` | Automatic fallback copy preserved across atomic writes. |
| `state.json` | Runtime state, per-symbol `PH`/`RH`/`AH` prices, `day_low`/`day_high` & auto `company_name`, alert arming/cooldown states, `last_active_at`, `unacked_alerts`, `session_alerts`, `proximity_alerts`, `tick_flash`, `chart`, `ws_streaming`, `widget_position`, `shortcuts_bootstrapped`, `main_filter`, and Mini Tracker layout preferences. |
| `alerts_log.jsonl` | Append-only alert audit log (redacted: no shares, cost basis, or profits). |
| `alerts_archive/` | Monthly archives (`alerts_log_YYYY-MM.jsonl`) created when logs older than 60 days are pruned on startup. |
| `app.log` | Rotating operational log (1 MB $\times$ 3 files, strict key/PII redaction). |

---

## Testing & Quality Assurance

The codebase includes an automated test suite (**637 tests**) covering all business logic, 13 alert operators, proximity warnings, shifted notifications, WebSocket streaming & multi-key pool management, Finnhub timeout classification & automatic Yahoo live backup, Unified 2-Week Earnings & US/India IPO Calendar (feeds, cache, UI panel, pop-out, HUD & popover integration), Command Bento design tokens & Lucide icon system, unified in-widget View Stack (8 screens at 680 × 580 with AST zero-emoji checks), 4-tab settings/appearance/API-key persistence, 3-tab help guide, privacy hiding, compact HUD & Main Widget display filtering, Mini Tracker layout, popovers, chart links, drag-to-reorder, and Tkinter UI flows under fake Win32 layers.

To run the full suite (install dev dependencies from `requirements-dev.txt` first):
```powershell
# Recommended on Windows (runs on an isolated hidden virtual desktop — zero window flashes or focus stealing):
python tools/run_tests_hidden.py

# Pass any pytest flags/targets directly:
python tools/run_tests_hidden.py tests/test_view_stack.py -k focus

# Or run directly on the current desktop:
python -m pytest -p no:cacheprovider -q
```

---

## License

This project is licensed under the [MIT License](LICENSE) - see the LICENSE file for details.
