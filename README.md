# Tollgate

Previously named AI Usage Widget.

A small always-on-top desktop widget (Windows) that tracks **Claude** and **Codex**
usage limits in real time, with a live reset countdown, optimizer/saver status, an
efficiency score, and short, honest usage advice.

## Features

- **Live limit bars** for Claude (5h session, weekly all/Opus/Sonnet) and Codex
  (5h session, weekly), with reset countdowns and exact reset times.
- **Recovery bar**: when a limit is hit, the bar turns purple and drains back to
  green as the window resets, so you can see when access returns.
- **Token savers panel**: shows which optimizers are active (caveman, rtk, headroom,
  codebase-memory MCP, ccr router, Read deny rules, Tollgate for Claude; prompt
  cache, model, standard mode for Codex).
- **Efficiency score (0-100, heuristic)** per provider with a trend sparkline.
- **Advice**: near-limit survival tips, Opus-vs-Sonnet balance, saver gaps, and —
  for Codex — task-type detection and burn/cache diagnostics.
- **Tray mode, run-at-startup, always-on-top** toggles (right-click the widget).
- **Claude auto-cleanup switch** (right-click the widget) for the
  [Tollgate](https://github.com/Sdomit/claude-tollgate) hooks: pick a compaction point
  (150k to 400k tokens) and turn it on or off. When on, Tollgate has Claude write a
  handoff file at 80% of that point and Claude Code compacts by itself at the point.
  The widget cannot compact a session and neither can a hook; Claude Code does that part.
- **Tollgate line**: the last 7 days of what the Tollgate hooks measured (median
  session baseline, oversized reads denied, cleanups fired). Blank until Tollgate has logged something.

## What it reads, and what it does NOT do

This tool handles your local AI credentials. In plain terms:

- It reads `~/.claude/.credentials.json` (Claude OAuth) and refreshes the access
  token when expired, using the **official Claude Code public client id** — the same
  flow the `claude` CLI uses. The rotated refresh token is written back so the CLI
  stays logged in.
- It reads `~/.codex/auth.json`, `~/.codex/config.toml`, and `~/.codex/sessions/**`
  to derive Codex limits and token usage.
- It makes network calls **only** to the official endpoints:
  `api.anthropic.com` and `platform.claude.com`.
- It **never** transmits your credentials, tokens, or usage anywhere else. There is
  no telemetry, no third-party server, no analytics.
- It reads `~/.claude/tollgate-stats.jsonl` (numbers logged by the Tollgate hooks) if it exists.
- The auto-cleanup switch is the only thing that writes outside the app folder and the
  credentials file. It writes `~/.claude/tollgate.json`, and it sets or removes one key,
  `autoCompactWindow`, in `~/.claude/settings.json`. Before its first change to
  `settings.json` it saves a copy as `settings.json.widget-bak`. Turning the switch off
  removes the key only if the widget wrote that value. Until you use the switch, neither
  file is touched.
- Window position, settings, and a small local advisor history are stored beside the
  app (`widget_state.json`, `usage_advisor_history.json`) and are git-ignored.

Read the source — it is a single file: [`ai_usage_widget.pyw`](ai_usage_widget.pyw).

## Install

### Option A — packaged exe (no Python needed)

Download `Tollgate.zip` from the [latest Release](../../releases/latest),
unzip, and run `Tollgate.exe`. It is a folder app — keep the files together.

### Option B — from source

1. Python 3.11+ on Windows.
2. `pip install -r requirements.txt`
3. `pythonw ai_usage_widget.pyw`  (or double-click `run.bat`)

Run a single provider with `--claude` or `--codex`; omit for both.

## Run at startup / tray

- Right-click the widget → **Run at startup**, **Run in tray**, **Always on top**.
- Startup uses a Startup-folder shortcut created by `install_startup.ps1` (run it from
  a normal PowerShell window). The widget never writes its own autostart entry — see
  the antivirus note below.

## Antivirus note (important)

A program that reads credential files, refreshes OAuth tokens, and makes network
calls matches the behavioral pattern antivirus engines use to flag info-stealers —
even though this tool does none of that maliciously. On the developer's machine,
Bitdefender quarantined an earlier build once.

If your AV quarantines it, add a **folder exclusion** for the install directory. The
code deliberately keeps persistence (the startup shortcut) out of the widget process
to reduce false positives, but an unsigned PyInstaller exe can still be flagged. If
you don't trust a prebuilt exe, run from source instead (Option B).

## Building the exe

```powershell
pip install pyinstaller
python -m PyInstaller --noconfirm --onedir --windowed --name "Tollgate" `
  --icon icon.ico --hidden-import pystray._win32 ai_usage_widget.pyw
```

`--onedir` (a folder), not `--onefile` — a packed single-file bootloader that reads
credentials trips far more AV false positives.

## Limitations (honest)

- Limits are **account-wide**, not per-project — the widget is project-agnostic.
- Claude exposes only utilization % to this tool (no per-session token counts), so
  Claude advice is utilization/trend/config based, with no fabricated token savings.
- Codex token diagnostics reflect the single most recent session, not a sum of
  parallel sessions.
- Windows only.

## License

MIT — see [LICENSE](LICENSE).
