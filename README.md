# ai-usage-android-widget

A minimal Android home-screen widget and local Python aggregator for tracking AI coding tokens, API-equivalent cost in USD, and remaining subscription quotas across Antigravity (Google), Claude, Codex, and OpenCode from one glanceable card.

Open [docs/architecture.html](docs/architecture.html) in a browser for an interactive visual walkthrough of the architecture, data flow, and state rules.

## How the system fits together

The host machine already holds all your coding logs, SQLite state, model rate tables, and CLI credentials. Instead of syncing secrets to your phone or maintaining a heavy mobile app, the host computes everything and serves pre-formatted rows over your private Tailscale network.

First, a background collector on your machine reads each local provider store every 60 seconds and writes one atomic snapshot file (`chmod 0600`). HTTP requests never block on SQLite locks or JSONL scans.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagram-1-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/diagram-1-light.png">
  <img alt="Step 1: Local AI stores scanned every 60 seconds into SnapshotStore and atomic snapshot.json" src="docs/diagram-1-dark.png" width="780">
</picture>

Next, the HTTP server serves `GET /api/usage` from that in-memory snapshot over Tailscale. The Android widget is a thin 29 KB native `RemoteViews` client that renders the exact strings, percentages, and states the server sends, and caches the latest JSON in `SharedPreferences` so the widget stays useful when your PC sleeps.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagram-2-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/diagram-2-light.png">
  <img alt="Step 2: server.py serves GET /api/usage over Tailscale to the 29 KB Android widget with SharedPreferences offline cache" src="docs/diagram-2-dark.png" width="780">
</picture>

Finally, interactive controls live directly on the home screen. Tapping `Hoy`, `7d`, `30d`, or `↻` triggers an async broadcast (`goAsync()`) without opening an app. Passing `?force=1` runs an immediate live quota refresh (including `agy usage --json`), and tapping `Detalle ↗` opens the built-in web dashboard in your mobile browser.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagram-3-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/diagram-3-light.png">
  <img alt="Step 3: Interactive return edges from the widget back to server.py with force=1 and to the Web Dashboard" src="docs/diagram-3-dark.png" width="780">
</picture>

## Why it is built this way

**The server owns the widget.** Every provider name, model label, formatted token count, USD estimate, bar percentage, and row state (`fresh`, `stale`, `unavailable`) is decided in `server/usage_aggregator.py`. When a new provider or quota source appears, you change Python on the host and the phone picks it up on the next refresh without rebuilding the APK. You only update the APK when the Android layout itself changes.

**Zero Gradle, zero third-party libraries.** The server uses Python 3 standard library only (`sqlite3`, `http.server`, `json`, `subprocess`). The Android app compiles directly against `android.jar` using `aapt2`, `javac`, `d8`, `zipalign`, and `apksigner` into a ~29 KB signed APK in about four seconds. Background refresh uses platform `JobScheduler` (every 15 minutes) plus native widget `updatePeriodMillis` (30 minutes).

**Honest quota rendering.** Every bar represents remaining allowance, where 100% is full and 0% is exhausted. When a provider has no reported allowance, `has_bar` is `false` and the widget hides the bar instead of drawing a misleading share bar. When a quota cache is older than one hour, the row switches to `stale` with a `⚠ hace Xh` prefix. When a local source fails to read, the row becomes `unavailable` (`N/D`) and the header switches to `Total conocido` rather than silently reporting `$0.00`.

**Provider-specific token accounting.** Each CLI logs tokens differently, and naive summing double-counts:

| Provider | Usage source | Accounting rule | Quota source |
| --- | --- | --- | --- |
| Antigravity | `~/.t3/userdata/statev2.sqlite` (`turnTokenUsage`) | `inputTokens` includes cached tokens, so uncached input subtracts cached and cache-write tokens. | `agy usage --json` (5h and weekly limits for Gemini and 3P models, cached 3 min) |
| Claude | `~/.claude/projects/**/*.jsonl` | Streaming chunks share `message.id:requestId`; keep the highest `output_tokens` entry per pair. `input_tokens` is already uncached. | `~/.t3/caches/claudeAgent.json` (`usageLimits`) |
| Codex | `~/.codex/sessions/**/*.jsonl` | `total_token_usage` is cumulative and may repeat; take positive deltas only. `input_tokens` includes cached tokens. | `~/.t3/caches/codex.json` (`usageLimits`) |
| OpenCode | `~/.local/share/opencode/opencode.db` (`session_message` / `message`) | `reasoning` tokens are stored separately from `output` and both bill at the output rate. | `~/.t3/caches/opencode.json` (`usageLimits`) |

API-equivalent costs come from `~/.t3/userdata/usage-model-rates.json`, matching dotted version names such as `deepseek-v4.1-flash` cleanly without splitting on version dots.

## Quick start

### 1. Run the host server

Python 3.10+ is the only runtime requirement.

```bash
python3 server/server.py
```

By default the server listens on `0.0.0.0:8787` and exposes:

- `GET /api/usage?range=today|7d|30d|all` (add `&force=1` for an immediate refresh)
- `GET /api/health`
- `GET /` (responsive dark web dashboard)
- `GET /download/ai-usage-widget.apk` (serves the built APK directly over Tailscale)

To keep it running on login with `systemd --user`:

```bash
mkdir -p ~/.config/systemd/user
cp systemd/ai-usage-widget.service.example ~/.config/systemd/user/ai-usage-widget.service
# Edit WorkingDirectory / ExecStart if your clone path differs
systemctl --user daemon-reload
systemctl --user enable --now ai-usage-widget.service
```

### 2. Enable live Antigravity quotas (optional)

Antigravity CLI `v1.5.22+` ships an official `agy usage --json` command that reports remaining 5-hour and weekly quotas without spending tokens. Sign in once on the host so the CLI stores its OAuth session:

```bash
agy
# Complete Google sign-in, then /exit
agy usage --json
```

If `agy` is not signed in, the server still reports exact Antigravity token counts and API-equivalent cost from T3 Code without a progress bar.

### 3. Build and install the Android widget APK

Requirements on the host: JDK 17+ and Android SDK (`platforms/android-36` and `build-tools/36.0.0`). Set `AI_USAGE_DEFAULT_URL` to your host's Tailscale IP so the widget works right after installation:

```bash
AI_USAGE_DEFAULT_URL="http://100.x.y.z:8787" ./android/build.sh
```

The script creates a persistent local signing key at `android/.keystore.jks` (gitignored) so future updates install cleanly in place without removing your widget. Output is written to `android/dist/ai-usage-widget.apk`.

On your Android phone (with Tailscale active):

1. Open `http://<your-tailscale-ip>:8787/download/ai-usage-widget.apk` in Chrome and install it.
2. Long-press your home screen, open **Widgets**, and add **AI Usage · Todos los modelos**.
3. On aggressive battery-saving ROMs (such as HyperOS / MIUI), set **App info → Battery saver → No restrictions** so the 15-minute `JobScheduler` refresh stays on time.

## Verification

Run the server unit and integration tests (uses temporary fixtures for all four providers):

```bash
cd server && python3 -m unittest -v test_usage
```

Run the Android APK signature, manifest, and layout checks after building:

```bash
python3 -m unittest -v android/test_apk.py
```

Run the Playwright end-to-end check against the web dashboard on mobile (`390×844`) and desktop (`1280×800`):

```bash
PLAYWRIGHT_MODULE=playwright node server/test_dashboard_e2e.mjs
```

## Privacy and security notes

- Keep the server reachable only on a private mesh network such as Tailscale (`100.x.y.z`). Do not expose port `8787` to the public internet.
- Provider credentials stay on the host machine. The phone only ever receives aggregated counts, USD estimates, and quota percentages.
- Atomic snapshots are written to `~/.cache/ai-usage-widget/snapshot.json` with `0600` permissions.

## License

[MIT](LICENSE)
