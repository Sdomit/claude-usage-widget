import base64
import ctypes
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    import pystray
    from PIL import Image, ImageDraw
    HAS_TRAY = True
except Exception:
    HAS_TRAY = False

CLAUDE_DIR = os.path.join(os.path.expanduser("~"), ".claude")
CLAUDE_CRED_PATH = os.path.join(CLAUDE_DIR, ".credentials.json")
CLAUDE_CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".claude.json")
CLAUDE_SETTINGS_PATH = os.path.join(CLAUDE_DIR, "settings.json")
# Shared with the Tollgate hooks (github.com/Sdomit/claude-tollgate): they read the config and write the stats.
TOLLGATE_CONFIG = os.path.join(CLAUDE_DIR, "tollgate.json")
TOLLGATE_STATS = os.path.join(CLAUDE_DIR, "tollgate-stats.jsonl")
COMPACT_PRESETS = (150000, 200000, 300000, 400000)
CODEX_DIR = os.path.join(os.path.expanduser("~"), ".codex")
CODEX_AUTH_PATH = os.path.join(CODEX_DIR, "auth.json")
CODEX_CONFIG_PATH = os.path.join(CODEX_DIR, "config.toml")
CODEX_SESSIONS_DIR = os.path.join(CODEX_DIR, "sessions")

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLAUDE_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
CLAUDE_UA = "claude-cli/2.1.161 (external, cli)"
POLL_SECONDS = 60
WIDGET_WIDTH = 340
WARN_USED_PCT = 70.0
CRIT_USED_PCT = 85.0
FAST_POLL_SECONDS = 10
MEDIUM_POLL_SECONDS = 20
ADVISOR_HISTORY_LIMIT = 240
ADVISOR_MAX_LINES = 3
SCORE_HISTORY_LIMIT = 240

BG = "#16161c"
CARD = "#1f1f28"
FG = "#e8e6e3"
DIM = "#88869a"
BAR_BG = "#2e2e3a"
GREEN = "#4caf7d"
YELLOW = "#d9a441"
RED = "#e05c5c"
ACCENT = "#d97757"

CLAUDE_LIMIT_ROWS = [
    ("five_hour", "SESSION (5H)"),
    ("seven_day", "WEEK (ALL)"),
    ("seven_day_opus", "WEEK (OPUS)"),
    ("seven_day_sonnet", "WEEK (SONNET)"),
]
CODEX_LIMIT_ROWS = [
    ("primary", "SESSION (5H)"),
    ("secondary", "WEEK (ALL)"),
]

MODE_PORTS = {"both": 48917, "claude": 48918, "codex": 48919}
MODE_TITLES = {"both": "AI USAGE", "claude": "CLAUDE USAGE", "codex": "CODEX USAGE"}
MODE_PROVIDERS = {"both": ("claude", "codex"), "claude": ("claude",), "codex": ("codex",)}
STATUS_COLOR = {"on": GREEN, "cfg": YELLOW, "off": RED}
_rtk_available = None
_claude_optimizer_config_cache = (None, None)

# Run-at-startup is a Startup-folder shortcut (.lnk). The widget only READS
# whether that shortcut exists -- it never writes an autostart entry itself.
# A credential-reading, network-using process that also writes persistence is
# the exact behavioral pattern antivirus engines quarantine, so creation of
# the shortcut is delegated to install_startup.ps1 (run from a trusted shell).
STARTUP_DIR = os.path.join(
    os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs", "Startup"
)


# Frozen (PyInstaller exe) vs script. APP_DIR holds state/config beside the
# app; APP_LAUNCH is what a startup shortcut points at.
FROZEN = bool(getattr(sys, "frozen", False))
if FROZEN:
    APP_PATH = sys.executable
    APP_DIR = os.path.dirname(sys.executable)
else:
    APP_PATH = os.path.abspath(__file__)
    APP_DIR = os.path.dirname(APP_PATH)


def startup_shortcut_path(mode):
    suffix = "" if mode == "both" else "-" + mode
    return os.path.join(STARTUP_DIR, "Tollgate%s.lnk" % suffix)


def legacy_startup_shortcut_path(mode):
    suffix = "" if mode == "both" else "-" + mode
    return os.path.join(STARTUP_DIR, "AI Usage Widget%s.lnk" % suffix)


def state_path(mode):
    suffix = "" if mode == "both" else "_" + mode
    return os.path.join(APP_DIR, "widget_state%s.json" % suffix)


def advisor_history_path():
    return os.path.join(APP_DIR, "usage_advisor_history.json")


def pythonw_exe():
    candidate = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return candidate if os.path.exists(candidate) else sys.executable


def startup_launch(mode):
    # (target, arguments) for the autostart shortcut.
    flag = "" if mode == "both" else " --" + mode
    if FROZEN:
        return APP_PATH, flag.strip()
    return pythonw_exe(), '"%s"%s' % (APP_PATH, flag)


def startup_enabled(mode):
    return os.path.exists(startup_shortcut_path(mode))


def disable_startup(mode):
    for link in (startup_shortcut_path(mode), legacy_startup_shortcut_path(mode)):
        try:
            os.remove(link)
        except OSError:
            pass

CODEX_CREDIT_RATES = {
    "gpt-5.5": {"input": 125.0, "cached": 12.5, "output": 750.0},
    "gpt-5.4": {"input": 62.5, "cached": 6.25, "output": 375.0},
    "gpt-5.4-mini": {"input": 18.75, "cached": 1.875, "output": 113.0},
    "gpt-5.3-codex": {"input": 43.75, "cached": 4.375, "output": 350.0},
    "gpt-5.2": {"input": 43.75, "cached": 4.375, "output": 350.0},
}
CODEX_API_RATES = {
    "gpt-5.5": {"input": 5.0, "cached": 0.5, "output": 30.0},
    "gpt-5.4": {"input": 2.5, "cached": 0.25, "output": 15.0},
    "gpt-5.4-mini": {"input": 0.75, "cached": 0.075, "output": 4.5},
}
CODEX_BILLING_LABELS = {
    "plan": "included plan",
    "credits": "credit package",
    "api": "api paygo",
    "unknown": "billing unknown",
}


def scan_processes():
    try:
        out = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-CimInstance Win32_Process).CommandLine",
            ],
            capture_output=True,
            text=True,
            timeout=25,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ).stdout or ""
    except (OSError, subprocess.SubprocessError):
        out = ""
    return out


def rtk_available():
    global _rtk_available
    if _rtk_available is None:
        _rtk_available = False
        try:
            rtk = shutil.which("rtk")
            if not rtk or rtk.lower().endswith(".ps1"):
                rtk = shutil.which("rtk.cmd")
            if rtk and not rtk.lower().endswith(".ps1"):
                cmd = [rtk, "gain"]
                if rtk.lower().endswith(".cmd"):
                    cmd = f'cmd /d /s /c ""{rtk}" gain"'
                _rtk_available = subprocess.run(
                    cmd, capture_output=True, timeout=3,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                ).returncode == 0
        except Exception:
            pass
    return _rtk_available


def claude_optimizer_config():
    global _claude_optimizer_config_cache
    paths = (CLAUDE_CONFIG_PATH, CLAUDE_SETTINGS_PATH)
    mtimes = []
    for path in paths:
        try:
            mtimes.append(os.stat(path).st_mtime_ns)
        except OSError:
            mtimes.append(None)
    if mtimes == _claude_optimizer_config_cache[0]:
        return _claude_optimizer_config_cache[1]

    configs = []
    for path, mtime in zip(paths, mtimes):
        try:
            config = read_json(path) if mtime is not None else {}
        except (OSError, ValueError, RecursionError):
            config = {}
        configs.append(config if isinstance(config, dict) else {})
    config, settings = configs
    servers = config.get("mcpServers")
    plugins = settings.get("enabledPlugins")
    permissions = settings.get("permissions")
    deny = permissions.get("deny") if isinstance(permissions, dict) else None
    codebase_mem = isinstance(servers, dict) and any("codebase-memory" in name for name in servers)
    if isinstance(plugins, dict):
        codebase_mem = codebase_mem or any(
            name.startswith("codebase-memory@") and enabled is True for name, enabled in plugins.items())
    read_deny = isinstance(deny, list) and any(isinstance(rule, str) and rule.startswith("Read(") for rule in deny)
    tollgate = isinstance(plugins, dict) and plugins.get("tollgate@tollgate") is True
    result = (codebase_mem, read_deny, tollgate)
    _claude_optimizer_config_cache = (mtimes, result)
    return result


def claude_optimizer_checks():
    procs = scan_processes()
    checks = []

    level = ""
    try:
        with open(os.path.join(CLAUDE_DIR, ".caveman-active"), encoding="utf-8") as f:
            level = f.read().strip()
    except OSError:
        pass
    checks.append(("caveman " + level if level and level != "caveman" else "caveman", "on" if level else "off"))

    checks.append(("rtk", "on" if rtk_available() else "off"))
    checks.append(("headroom", "on" if "headroom" in procs else "off"))

    codebase_mem, read_deny, tollgate = claude_optimizer_config()
    cm = ("on" if "codebase-memory" in procs else "cfg") if codebase_mem else "off"
    checks.append(("codebase mem", cm))
    checks.append(("ccr router", "on" if "claude-code-router" in procs else "off"))
    checks.append(("read deny", "on" if read_deny else "off"))
    checks.append(("tollgate", "on" if tollgate else "off"))
    return checks


def decode_jwt_payload(token):
    if not token:
        return {}
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        data = base64.urlsafe_b64decode(payload.encode("ascii"))
        return json.loads(data.decode("utf-8"))
    except (ValueError, OSError, UnicodeError):
        return {}


def read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json_atomic(path, obj):
    tmp = path + ".widget-tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:  # LF, as Claude Code writes settings.json
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def read_tollgate():
    try:
        cfg = read_json(TOLLGATE_CONFIG)
    except (OSError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def set_auto_cleanup(enabled, compact_at):
    """Two switches for one feature. Tollgate's Stop hook reads tollgate.json and has Claude write a
    handoff at 80% of compact_at; Claude Code itself compacts at autoCompactWindow in settings.json.
    Turning it off removes autoCompactWindow only if this function wrote that value."""
    cfg = read_tollgate()
    ours = cfg.get("compact_at")
    cfg.update(auto_cleanup=bool(enabled), cleanup_threshold=int(compact_at * 0.8), compact_at=int(compact_at))
    write_json_atomic(TOLLGATE_CONFIG, cfg)
    try:
        settings = read_json(CLAUDE_SETTINGS_PATH)
    except (OSError, ValueError):
        return  # missing or not valid JSON: never create or repair settings.json from here
    if not isinstance(settings, dict):
        return
    current = settings.get("autoCompactWindow")
    if enabled and current != compact_at:
        settings["autoCompactWindow"] = int(compact_at)
    elif not enabled and current is not None and current == ours:
        del settings["autoCompactWindow"]
    else:
        return
    backup = CLAUDE_SETTINGS_PATH + ".widget-bak"
    if not os.path.exists(backup):
        shutil.copy2(CLAUDE_SETTINGS_PATH, backup)
    write_json_atomic(CLAUDE_SETTINGS_PATH, settings)


def tollgate_headline(days=7):
    """Measured by the Tollgate hooks: median session baseline (input tokens of the first model call),
    denied oversized reads and auto-cleanup triggers over the last days."""
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    bases, denied, cleanups = [], 0, 0
    try:
        with open(TOLLGATE_STATS, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(e, dict) or str(e.get("t", "")) < since:
                    continue
                if e.get("e") == "base" and isinstance(e.get("n"), int):
                    bases.append(e["n"])
                denied += e.get("e") == "deny"
                cleanups += e.get("e") == "cleanup"
    except OSError:
        return ""
    if not (bases or denied or cleanups):
        return ""
    base = "baseline %dk" % (sorted(bases)[len(bases) // 2] // 1000) if bases else "no baseline yet"
    return "%dd: %s, %d reads denied, %d cleanups" % (days, base, denied, cleanups)


def read_claude_creds():
    return read_json(CLAUDE_CRED_PATH)


def write_claude_creds(cred):
    tmp = CLAUDE_CRED_PATH + ".widget-tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cred, f, separators=(",", ":"))
    os.replace(tmp, CLAUDE_CRED_PATH)


def refresh_claude_token(cred):
    oauth = cred["claudeAiOauth"]
    body = json.dumps(
        {
            "grant_type": "refresh_token",
            "refresh_token": oauth["refreshToken"],
            "client_id": CLAUDE_CLIENT_ID,
            "scope": " ".join(oauth.get("scopes", [])),
        }
    ).encode()
    req = urllib.request.Request(
        CLAUDE_TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": CLAUDE_UA},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        refreshed = json.load(resp)
    oauth["accessToken"] = refreshed["access_token"]
    if refreshed.get("refresh_token"):
        oauth["refreshToken"] = refreshed["refresh_token"]
    oauth["expiresAt"] = int(time.time() * 1000) + refreshed["expires_in"] * 1000
    write_claude_creds(cred)
    return oauth["accessToken"]


def get_claude_token(force=False):
    cred = read_claude_creds()
    oauth = cred["claudeAiOauth"]
    if not force and oauth.get("expiresAt", 0) > time.time() * 1000 + 120000:
        return oauth["accessToken"]
    try:
        return refresh_claude_token(cred)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 401, 429):
            oauth = read_claude_creds()["claudeAiOauth"]
            if oauth.get("expiresAt", 0) > time.time() * 1000:
                return oauth["accessToken"]
        if exc.code == 400:
            # invalid_grant: refresh token expired/revoked -- only a re-login fixes it.
            raise RuntimeError("login expired - run: claude")
        raise


def fetch_claude_usage():
    def hit(token):
        req = urllib.request.Request(
            CLAUDE_USAGE_URL,
            headers={
                "Authorization": "Bearer " + token,
                "anthropic-beta": "oauth-2025-04-20",
                "Content-Type": "application/json",
                "User-Agent": CLAUDE_UA,
            },
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.load(resp)

    try:
        return hit(get_claude_token())
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return hit(get_claude_token(force=True))
        raise


def read_codex_auth():
    auth = {"auth_mode": None, "plan_type": None}
    try:
        raw = read_json(CODEX_AUTH_PATH)
    except OSError:
        return auth
    auth["auth_mode"] = raw.get("auth_mode")
    tokens = raw.get("tokens") or {}
    claims = decode_jwt_payload(tokens.get("id_token")) or decode_jwt_payload(tokens.get("access_token"))
    openai_auth = claims.get("https://api.openai.com/auth") or {}
    auth["plan_type"] = openai_auth.get("chatgpt_plan_type")
    return auth


def read_codex_config():
    config = {"model": None, "fast_mode": False}
    try:
        with open(CODEX_CONFIG_PATH, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return config

    model_match = re.search(r'^\s*model\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if model_match:
        config["model"] = model_match.group(1).strip()

    service_tier = re.search(r'^\s*service_tier\s*=\s*"([^"]+)"', text, re.MULTILINE)
    fast_mode = re.search(r"^\s*fast_mode\s*=\s*true\b", text, re.MULTILINE)
    if service_tier and service_tier.group(1).strip().lower() == "fast":
        config["fast_mode"] = True
    if fast_mode:
        config["fast_mode"] = True
    return config


def recent_codex_session_files(limit=8):
    files = []
    for root, _, names in os.walk(CODEX_SESSIONS_DIR):
        for name in names:
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(root, name)
            try:
                files.append((os.path.getmtime(path), path))
            except OSError:
                pass
    files.sort(reverse=True)
    return [path for _, path in files[:limit]]


def parse_latest_codex_session():
    latest_model = None
    latest_model_ts = ""
    latest_token = None
    latest_token_ts = ""
    latest_limits = None
    latest_limits_ts = ""

    for path in recent_codex_session_files():
        try:
            with open(path, "r", encoding="utf-8") as f:
                for raw in f:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        item = json.loads(raw)
                    except ValueError:
                        continue
                    ts = item.get("timestamp") or ""
                    payload = item.get("payload") or {}
                    item_type = item.get("type")
                    if item_type == "turn_context":
                        model = payload.get("model")
                        if model and ts >= latest_model_ts:
                            latest_model = model
                            latest_model_ts = ts
                    elif item_type == "event_msg" and payload.get("type") == "token_count":
                        if ts >= latest_token_ts:
                            latest_token = payload
                            latest_token_ts = ts
                        # some events (limit_id "premium") carry null primary/secondary;
                        # keep the newest event that actually has window data
                        limits = payload.get("rate_limits") or {}
                        if (limits.get("primary") or limits.get("secondary")) and ts >= latest_limits_ts:
                            latest_limits = limits
                            latest_limits_ts = ts
        except OSError:
            continue

    return {
        "model": latest_model,
        "token_count": latest_token or {},
        "rate_limits": latest_limits or {},
        "timestamp": latest_token_ts,
    }


def coerce_datetime(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            pass
    return None


def fmt_countdown(resets_at):
    dt = coerce_datetime(resets_at)
    if not dt:
        return ""
    secs = (dt - datetime.now(timezone.utc)).total_seconds()
    if secs <= 0:
        return "resetting..."
    local_dt = dt.astimezone()
    clock = "%02d:%02d" % (local_dt.hour, local_dt.minute)
    h, m = int(secs // 3600), int(secs % 3600 // 60)
    if h >= 24:
        return "resets %s %s" % (local_dt.strftime("%a"), clock)
    if h > 0:
        return "resets in %dh %02dm (%s)" % (h, m, clock)
    return "resets in %dm %02ds (%s)" % (m, int(secs % 60), clock)


def severity_color(used_pct):
    if used_pct >= 80:
        return RED
    if used_pct >= 50:
        return YELLOW
    return GREEN


# Window length per Claude limit -- used to drain the recovery bar over time.
CLAUDE_WINDOW_SECONDS = {
    "five_hour": 5 * 3600,
    "seven_day": 7 * 86400,
    "seven_day_opus": 7 * 86400,
    "seven_day_sonnet": 7 * 86400,
}

_RGB_PURPLE = (163, 113, 247)
_RGB_GREEN = (76, 175, 125)


def _lerp_rgb(c1, c2, t):
    return tuple(int(round(c1[i] + (c2[i] - c1[i]) * t)) for i in range(3))


def recovery_color(progress):
    # progress 0.0 = limit just hit (purple) -> 1.0 = reset reached (green)
    progress = max(0.0, min(1.0, progress))
    r, g, b = _lerp_rgb(_RGB_PURPLE, _RGB_GREEN, progress)
    return "#%02x%02x%02x" % (r, g, b)


def short_num(value):
    value = float(value or 0)
    if value >= 1_000_000:
        return "%.2fM" % (value / 1_000_000.0)
    if value >= 100_000:
        return "%.0fK" % (value / 1_000.0)
    if value >= 10_000:
        return "%.1fK" % (value / 1_000.0)
    return "%.0f" % value


def short_rate(value):
    value = float(value or 0)
    if value >= 1_000_000:
        return "%.2fM/min" % (value / 1_000_000.0)
    if value >= 100_000:
        return "%.0fK/min" % (value / 1_000.0)
    if value >= 10_000:
        return "%.1fK/min" % (value / 1_000.0)
    return "%.0f/min" % value


def limit_display_name(provider, key):
    labels = {
        "claude": dict(CLAUDE_LIMIT_ROWS),
        "codex": dict(CODEX_LIMIT_ROWS),
    }
    return labels.get(provider, {}).get(key, key.upper())


def most_urgent_limit(rows):
    best = None
    for key, row in rows.items():
        dt = coerce_datetime(row.resets_at)
        urgency = (
            float(getattr(row, "used_pct", 0.0)),
            -(dt.timestamp() if dt else float("inf")),
        )
        if best is None or urgency > best[0]:
            best = (urgency, key, row, dt)
    return None if best is None else {
        "key": best[1],
        "row": best[2],
        "resets_at": best[3],
    }


def billable_token_mix(usage):
    input_tokens = float(usage.get("input_tokens") or 0)
    cached_tokens = float(usage.get("cached_input_tokens") or 0)
    output_tokens = float(usage.get("output_tokens") or 0)
    reasoning_tokens = float(usage.get("reasoning_output_tokens") or 0)
    uncached_tokens = max(0.0, input_tokens - cached_tokens)
    billable_output = output_tokens + reasoning_tokens
    return {
        "input": input_tokens,
        "cached": cached_tokens,
        "uncached": uncached_tokens,
        "output": output_tokens,
        "reasoning": reasoning_tokens,
        "billable_output": billable_output,
    }


def normalize_model_name(model):
    if not model:
        return ""
    norm = model.strip().lower().replace("_", "-")
    if norm == "gpt-5.4 mini":
        return "gpt-5.4-mini"
    return norm


def estimate_codex_usage(model, usage):
    norm_model = normalize_model_name(model)
    billable = billable_token_mix(usage)

    estimate = {"credits": None, "usd": None}
    credit_rates = CODEX_CREDIT_RATES.get(norm_model)
    if credit_rates:
        estimate["credits"] = (
            billable["uncached"] / 1_000_000.0 * credit_rates["input"]
            + billable["cached"] / 1_000_000.0 * credit_rates["cached"]
            + billable["billable_output"] / 1_000_000.0 * credit_rates["output"]
        )

    api_rates = CODEX_API_RATES.get(norm_model)
    if api_rates:
        estimate["usd"] = (
            billable["uncached"] / 1_000_000.0 * api_rates["input"]
            + billable["cached"] / 1_000_000.0 * api_rates["cached"]
            + billable["billable_output"] / 1_000_000.0 * api_rates["output"]
        )
    return estimate


def infer_codex_billing_mode(auth, rate_limits):
    if auth.get("auth_mode") == "api_key":
        return "api"
    credits = rate_limits.get("credits") or {}
    if credits.get("has_credits") or credits.get("unlimited"):
        return "credits"
    if rate_limits.get("primary") or rate_limits.get("secondary") or rate_limits.get("plan_type") or auth.get("plan_type"):
        return "plan"
    return "unknown"


def fetch_codex_usage():
    if not os.path.exists(CODEX_AUTH_PATH) and not os.path.isdir(CODEX_SESSIONS_DIR):
        return None
    auth = read_codex_auth()
    config = read_codex_config()
    session = parse_latest_codex_session()
    token_count = session.get("token_count") or {}
    rate_limits = session.get("rate_limits") or token_count.get("rate_limits") or {}
    info = token_count.get("info") or {}
    total_usage = info.get("total_token_usage") or {}
    model = session.get("model") or config.get("model")
    plan_type = rate_limits.get("plan_type") or auth.get("plan_type")
    billing_mode = infer_codex_billing_mode(auth, rate_limits)
    estimate = estimate_codex_usage(model, total_usage) if total_usage else {"credits": None, "usd": None}

    return {
        "auth_mode": auth.get("auth_mode"),
        "billing_mode": billing_mode,
        "plan_type": plan_type,
        "model": model,
        "fast_mode": config.get("fast_mode"),
        "timestamp": session.get("timestamp"),
        "rate_limits": rate_limits,
        "total_usage": total_usage,
        "estimate": estimate,
    }


def codex_optimizer_checks(data):
    if not data or not data.get("total_usage"):
        return []
    usage = data.get("total_usage") or {}
    mix = billable_token_mix(usage)
    checks = []

    input_tokens = mix["input"]
    cached_pct = 0.0 if input_tokens <= 0 else mix["cached"] * 100.0 / input_tokens
    if cached_pct >= 10:
        cache_state = "on"
    elif cached_pct > 0:
        cache_state = "cfg"
    else:
        cache_state = "off"
    checks.append(("prompt cache %.0f%%" % cached_pct, cache_state))

    model = normalize_model_name(data.get("model"))
    checks.append(("mini model", "on" if "mini" in model else "off"))
    checks.append(("standard mode", "off" if data.get("fast_mode") else "on"))
    return checks


def load_advisor_history():
    base = {"codex": [], "claude": [], "codex_scores": [], "claude_scores": []}
    try:
        with open(advisor_history_path(), "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return base
    if not isinstance(raw, dict):
        return base
    for key in base:
        items = raw.get(key)
        if isinstance(items, list):
            base[key] = [item for item in items if isinstance(item, dict)]
    return base


def save_advisor_history(history):
    tmp = advisor_history_path() + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(history, f, separators=(",", ":"))
        os.replace(tmp, advisor_history_path())
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def codex_snapshot(data):
    if not data or not data.get("total_usage"):
        return None
    mix = billable_token_mix(data.get("total_usage") or {})
    est = data.get("estimate") or {}
    rate_limits = data.get("rate_limits") or {}
    snapshot = {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "session_ts": data.get("timestamp"),
        "model": normalize_model_name(data.get("model")),
        "fast_mode": bool(data.get("fast_mode")),
        "billing_mode": data.get("billing_mode"),
        "input": mix["input"],
        "cached": mix["cached"],
        "uncached": mix["uncached"],
        "output": mix["output"],
        "reasoning": mix["reasoning"],
        "billable_output": mix["billable_output"],
        "estimate_usd": est.get("usd"),
        "estimate_credits": est.get("credits"),
    }
    for key in ("primary", "secondary"):
        limit = rate_limits.get(key) or {}
        if limit.get("used_percent") is not None:
            snapshot[key + "_used_pct"] = float(limit.get("used_percent") or 0)
    return snapshot


def append_codex_history(history, snapshot):
    items = [item for item in history if isinstance(item, dict)]
    if not snapshot:
        return items
    signature = (
        snapshot.get("session_ts"),
        snapshot.get("model"),
        snapshot.get("input"),
        snapshot.get("cached"),
        snapshot.get("billable_output"),
        snapshot.get("reasoning"),
        snapshot.get("primary_used_pct"),
        snapshot.get("secondary_used_pct"),
        snapshot.get("fast_mode"),
    )
    if items:
        last = items[-1]
        last_signature = (
            last.get("session_ts"),
            last.get("model"),
            last.get("input"),
            last.get("cached"),
            last.get("billable_output"),
            last.get("reasoning"),
            last.get("primary_used_pct"),
            last.get("secondary_used_pct"),
            last.get("fast_mode"),
        )
        if last_signature == signature:
            return items[-ADVISOR_HISTORY_LIMIT:]
    items.append(snapshot)
    return items[-ADVISOR_HISTORY_LIMIT:]


def codex_recent_baseline(history, current, min_minutes=3, max_minutes=30):
    current_dt = coerce_datetime(current.get("observed_at"))
    if not current_dt:
        return None
    current_signature = (
        current.get("session_ts"),
        current.get("model"),
        current.get("input"),
        current.get("cached"),
        current.get("billable_output"),
        current.get("reasoning"),
        current.get("primary_used_pct"),
        current.get("secondary_used_pct"),
        current.get("fast_mode"),
    )
    for item in reversed(history):
        if item.get("session_ts") != current.get("session_ts"):
            continue
        if item.get("model") != current.get("model"):
            continue
        item_signature = (
            item.get("session_ts"),
            item.get("model"),
            item.get("input"),
            item.get("cached"),
            item.get("billable_output"),
            item.get("reasoning"),
            item.get("primary_used_pct"),
            item.get("secondary_used_pct"),
            item.get("fast_mode"),
        )
        if item_signature == current_signature:
            continue
        prior_dt = coerce_datetime(item.get("observed_at"))
        if not prior_dt:
            continue
        minutes = (current_dt - prior_dt).total_seconds() / 60.0
        if min_minutes <= minutes <= max_minutes:
            return item, minutes
    return None


def estimate_codex_amounts_for_mix(model, input_tokens, cached_tokens, billable_output):
    norm_model = normalize_model_name(model)
    uncached_tokens = max(0.0, float(input_tokens or 0) - float(cached_tokens or 0))
    cached_tokens = max(0.0, float(cached_tokens or 0))
    billable_output = max(0.0, float(billable_output or 0))
    estimate = {"credits": None, "usd": None}

    credit_rates = CODEX_CREDIT_RATES.get(norm_model)
    if credit_rates:
        estimate["credits"] = (
            uncached_tokens / 1_000_000.0 * credit_rates["input"]
            + cached_tokens / 1_000_000.0 * credit_rates["cached"]
            + billable_output / 1_000_000.0 * credit_rates["output"]
        )

    api_rates = CODEX_API_RATES.get(norm_model)
    if api_rates:
        estimate["usd"] = (
            uncached_tokens / 1_000_000.0 * api_rates["input"]
            + cached_tokens / 1_000_000.0 * api_rates["cached"]
            + billable_output / 1_000_000.0 * api_rates["output"]
        )
    return estimate


def fmt_estimate_delta(data, value):
    if value is None or abs(value) < 0.005:
        return ""
    if data.get("billing_mode") == "api":
        return "$%.2f" % value
    return "%.2f cr" % value


def infer_codex_task_profile(data, history):
    current = codex_snapshot(data)
    if not current:
        return {}

    input_tokens = current["input"]
    uncached_tokens = current["uncached"]
    cached_tokens = current["cached"]
    billable_output = current["billable_output"]
    reasoning_tokens = current["reasoning"]
    cached_pct = 0.0 if input_tokens <= 0 else cached_tokens * 100.0 / input_tokens
    output_ratio = 0.0 if input_tokens <= 0 else billable_output / input_tokens
    reasoning_ratio = 0.0 if billable_output <= 0 else reasoning_tokens / billable_output
    baseline = codex_recent_baseline(history, current)
    burn_per_min = None
    if baseline:
        previous, minutes = baseline
        delta_input = max(0.0, input_tokens - float(previous.get("input") or 0))
        delta_output = max(0.0, billable_output - float(previous.get("billable_output") or 0))
        if minutes > 0:
            burn_per_min = (delta_input + delta_output) / minutes

    profile = {"kind": "mixed", "label": "mixed session", "confidence": "low"}

    if reasoning_tokens > max(12_000, billable_output * 0.40):
        profile.update({"kind": "deep_reasoning", "label": "deep reasoning", "confidence": "high"})
    elif uncached_tokens > 120_000 and cached_pct < 20 and output_ratio < 0.50:
        profile.update({"kind": "repo_context", "label": "repo context load", "confidence": "high"})
    elif billable_output > max(40_000, input_tokens * 0.90) and reasoning_ratio < 0.35:
        profile.update({"kind": "drafting", "label": "output-heavy drafting", "confidence": "high"})
    elif input_tokens > 30_000 and output_ratio < 0.35 and reasoning_tokens < max(10_000, billable_output * 0.25):
        profile.update({"kind": "search_triage", "label": "search / triage", "confidence": "medium"})
    elif cached_pct >= 70 and uncached_tokens < 100_000 and output_ratio < 0.50:
        profile.update({"kind": "edit_loop", "label": "in-thread edit loop", "confidence": "medium"})
    elif burn_per_min and burn_per_min >= 100_000 and output_ratio < 0.40:
        profile.update({"kind": "bulk_scan", "label": "bulk scanning", "confidence": "medium"})

    return profile


def codex_session_diagnostics(data, history):
    current = codex_snapshot(data)
    if not current:
        return {}

    diagnostics = {}
    profile = infer_codex_task_profile(data, history)
    if profile.get("label"):
        diagnostics["task_text"] = "task: " + profile["label"]
    baseline = codex_recent_baseline(history, current)
    if baseline:
        previous, minutes = baseline
        delta_input = max(0.0, current["input"] - float(previous.get("input") or 0))
        delta_output = max(0.0, current["billable_output"] - float(previous.get("billable_output") or 0))
        delta_reasoning = max(0.0, current["reasoning"] - float(previous.get("reasoning") or 0))
        total_burn_per_min = (delta_input + delta_output) / minutes if minutes > 0 else 0.0
        delta_bits = ["%dm burn" % int(round(minutes))]
        if delta_input > 0:
            delta_bits.append("+%s in" % short_num(delta_input))
        if delta_output > 0:
            delta_bits.append("+%s out" % short_num(delta_output))
        if delta_reasoning > 0:
            delta_bits.append("+%s reason" % short_num(delta_reasoning))
        if total_burn_per_min > 0:
            delta_bits.append(short_rate(total_burn_per_min))
        diagnostics["delta_text"] = ": ".join((delta_bits[0], ", ".join(delta_bits[1:]))) if len(delta_bits) > 1 else ""

    input_tokens = current["input"]
    cached_tokens = current["cached"]
    billable_output = current["billable_output"]
    if input_tokens > 0:
        floor_cache_pct = 40.0
        floor_cached_tokens = min(input_tokens, input_tokens * floor_cache_pct / 100.0)
        current_est = estimate_codex_amounts_for_mix(current.get("model"), input_tokens, cached_tokens, billable_output)
        floor_est = estimate_codex_amounts_for_mix(current.get("model"), input_tokens, floor_cached_tokens, billable_output)
        cached_pct = cached_tokens * 100.0 / input_tokens if input_tokens > 0 else 0.0

        key = "usd" if data.get("billing_mode") == "api" else "credits"
        if current_est.get(key) is not None and floor_est.get(key) is not None:
            if cached_tokens < floor_cached_tokens:
                delta = current_est[key] - floor_est[key]
                delta_text = fmt_estimate_delta(data, delta)
                if delta_text:
                    diagnostics["savings_text"] = "40%% cache would save about %s this session" % delta_text
            elif cached_tokens > floor_cached_tokens:
                delta = floor_est[key] - current_est[key]
                delta_text = fmt_estimate_delta(data, delta)
                if delta_text:
                    diagnostics["savings_text"] = "%.0f%% cache is already saving about %s vs a 40%% baseline" % (
                        cached_pct,
                        delta_text,
                    )

    return diagnostics


def advice_entry(priority, color, text):
    return {"priority": int(priority), "color": color, "text": text}


def codex_usage_advice(data, history):
    current = codex_snapshot(data)
    if not current:
        return []

    input_tokens = current["input"]
    cached_tokens = current["cached"]
    cached_pct = 0.0 if input_tokens <= 0 else cached_tokens * 100.0 / input_tokens
    billable_output = current["billable_output"]
    reasoning_tokens = current["reasoning"]
    primary_used = current.get("primary_used_pct")
    secondary_used = current.get("secondary_used_pct")
    model = current.get("model") or "current model"
    profile = infer_codex_task_profile(data, history)
    profile_kind = profile.get("kind")

    advice = []

    if profile_kind == "repo_context":
        advice.append(
            advice_entry(
                94,
                YELLOW,
                "This looks like repo-context loading. Narrow the file set and avoid restarting the thread.",
            )
        )
    elif profile_kind == "drafting":
        advice.append(
            advice_entry(
                90,
                YELLOW,
                "This looks output-heavy. Ask for one patch, short bullets, or capped options to shrink output.",
            )
        )
    elif profile_kind == "search_triage" and "mini" not in model:
        advice.append(
            advice_entry(
                86,
                YELLOW,
                "This looks like search or triage work. A mini model should handle most of it cheaper.",
            )
        )
    elif profile_kind == "deep_reasoning":
        advice.append(
            advice_entry(
                78,
                GREEN if (primary_used or 0) < 70 else YELLOW,
                "This looks reasoning-heavy. The full model is justified; batch questions before another deep pass.",
            )
        )
    elif profile_kind == "edit_loop":
        advice.append(
            advice_entry(
                42,
                GREEN,
                "This looks like an in-thread edit loop. Warm cache is doing useful work here.",
            )
        )
    elif profile_kind == "bulk_scan" and "mini" not in model:
        advice.append(
            advice_entry(
                80,
                YELLOW,
                "This looks like bulk scanning. A mini model is usually enough for broad passes and summaries.",
            )
        )

    if primary_used is not None and primary_used >= 85:
        text = "Primary window is tight. Keep asks narrow until reset."
        if "mini" not in model:
            text = "Primary window is tight. Shift search and cleanup passes to a mini model until reset."
        advice.append(advice_entry(100, RED, text))
    elif secondary_used is not None and secondary_used >= 85:
        advice.append(advice_entry(96, RED, "Weekly window is tight. Save full-model work for must-do tasks."))

    if input_tokens >= 50_000 and cached_pct < 5:
        advice.append(
            advice_entry(
                92,
                YELLOW,
                "Cache is %.0f%%. Reuse one thread and refer back to prior context instead of repasting it." % cached_pct,
            )
        )
    elif input_tokens >= 50_000 and cached_pct < 20:
        advice.append(
            advice_entry(
                76,
                YELLOW,
                "Cache is only %.0f%%. Staying in the same thread should cut uncached input." % cached_pct,
            )
        )

    if billable_output > max(25_000, input_tokens * 1.15):
        advice.append(
            advice_entry(
                88,
                YELLOW,
                "Output is larger than input. Ask for diff-only changes, short bullets, or capped options.",
            )
        )

    if reasoning_tokens > max(15_000, billable_output * 0.45):
        advice.append(
            advice_entry(
                84,
                YELLOW,
                "Reasoning tokens are high. Ask for direct answers unless deep analysis is really needed.",
            )
        )

    if "mini" not in model and profile_kind != "deep_reasoning" and ((primary_used or 0) >= 50 or billable_output >= 40_000):
        advice.append(
            advice_entry(
                74,
                YELLOW,
                "You're on %s. Use a mini model for triage, search, and formatting passes." % model,
            )
        )

    if data.get("fast_mode"):
        advice.append(
            advice_entry(
                66,
                YELLOW,
                "Fast mode is enabled. Standard mode is steadier when you're close to limits.",
            )
        )

    baseline = codex_recent_baseline(history, current)
    if baseline:
        previous, minutes = baseline
        delta_input = max(0.0, current["input"] - float(previous.get("input") or 0))
        delta_output = max(0.0, current["billable_output"] - float(previous.get("billable_output") or 0))
        total_burn_per_min = (delta_input + delta_output) / minutes if minutes > 0 else 0.0
        if total_burn_per_min >= 120_000:
            color = RED if (primary_used or 0) >= 70 else YELLOW
            advice.append(
                advice_entry(
                    82,
                    color,
                    "Current burn is about %s. Batch related asks or split heavy jobs." % short_rate(total_burn_per_min),
                )
            )
        prev_input = float(previous.get("input") or 0)
        prev_cached = float(previous.get("cached") or 0)
        prev_cache_pct = 0.0 if prev_input <= 0 else prev_cached * 100.0 / prev_input
        cache_delta = cached_pct - prev_cache_pct
        if input_tokens >= 50_000 and cache_delta <= -12:
            advice.append(
                advice_entry(
                    72,
                    YELLOW,
                    "Cache reuse is slipping by %.0f points. Keep follow-ups in-thread while the context is warm."
                    % abs(cache_delta),
                )
            )

    if not advice:
        summary = "Healthy mix: %.0f%% cache, %s model." % (cached_pct, model)
        if cached_pct >= 40:
            summary = "Healthy mix: %.0f%% cache and good thread reuse." % cached_pct
        advice.append(advice_entry(20, GREEN, summary))

    advice.sort(key=lambda item: item["priority"], reverse=True)
    return advice[:ADVISOR_MAX_LINES]


# --- Claude advisor -------------------------------------------------------
# Honest-data note: Claude's usage API exposes only per-window utilization %
# and reset times (plus paygo). It does NOT expose per-session token counts to
# this app, so there is no truthful token mix, cache %, or $ estimate for
# Claude. The Claude advisor instead derives signals that ARE real: a
# utilization-trend burn rate (% points per minute) with an ETA to the limit,
# the Opus-vs-Sonnet weekly split, and the local optimizer/config state.


def claude_snapshot(data):
    if not data:
        return None

    def util(key):
        node = data.get(key) or {}
        value = node.get("utilization")
        return float(value) if value is not None else None

    snapshot = {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "five_hour": util("five_hour"),
        "seven_day": util("seven_day"),
        "seven_day_opus": util("seven_day_opus"),
        "seven_day_sonnet": util("seven_day_sonnet"),
        "five_hour_resets": (data.get("five_hour") or {}).get("resets_at"),
        "seven_day_resets": (data.get("seven_day") or {}).get("resets_at"),
    }
    if all(snapshot.get(k) is None for k in
           ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet")):
        return None
    extra = data.get("extra_usage") or {}
    if extra.get("is_enabled") and extra.get("monthly_limit"):
        snapshot["paygo_used"] = float(extra.get("used_credits") or 0)
        snapshot["paygo_limit"] = float(extra.get("monthly_limit") or 0)
    return snapshot


def _claude_signature(snapshot):
    return (
        snapshot.get("five_hour"),
        snapshot.get("seven_day"),
        snapshot.get("seven_day_opus"),
        snapshot.get("seven_day_sonnet"),
        snapshot.get("five_hour_resets"),
    )


def append_claude_history(history, snapshot):
    items = [item for item in history if isinstance(item, dict)]
    if not snapshot:
        return items
    if items and _claude_signature(items[-1]) == _claude_signature(snapshot):
        return items[-ADVISOR_HISTORY_LIMIT:]
    items.append(snapshot)
    return items[-ADVISOR_HISTORY_LIMIT:]


def claude_recent_baseline(history, current, min_minutes=2, max_minutes=40):
    # Most recent prior snapshot inside the SAME 5h window (so the utilization
    # delta reflects real burn, not a window reset), 2-40 min back.
    if not current:
        return None
    current_dt = coerce_datetime(current.get("observed_at"))
    if not current_dt or current.get("five_hour") is None:
        return None
    for item in reversed(history):
        if item.get("five_hour_resets") != current.get("five_hour_resets"):
            continue
        if item.get("five_hour") is None:
            continue
        if _claude_signature(item) == _claude_signature(current):
            continue
        prior_dt = coerce_datetime(item.get("observed_at"))
        if not prior_dt:
            continue
        minutes = (current_dt - prior_dt).total_seconds() / 60.0
        if min_minutes <= minutes <= max_minutes:
            return item, minutes
    return None


def claude_five_hour_burn(current, baseline):
    # Real signal: utilization % points per minute on the 5h window, plus an
    # ETA to 100% and the time left until the window resets.
    if not current or not baseline:
        return None
    previous, minutes = baseline
    cur_u = current.get("five_hour")
    prev_u = previous.get("five_hour")
    if cur_u is None or prev_u is None or minutes <= 0:
        return None
    burn = (cur_u - prev_u) / minutes
    eta = None
    if burn > 0.01:
        eta = max(0.0, 100.0 - cur_u) / burn
    ttr = None
    reset_dt = coerce_datetime(current.get("five_hour_resets"))
    if reset_dt:
        ttr = max(0.0, (reset_dt - datetime.now(timezone.utc)).total_seconds() / 60.0)
    return {"burn": burn, "eta": eta, "ttr": ttr}


def claude_session_diagnostics(data, history):
    current = claude_snapshot(data)
    if not current:
        return {}
    diagnostics = {}

    burn = claude_five_hour_burn(current, claude_recent_baseline(history, current))
    if burn and burn["burn"] > 0.05:
        bits = ["5h burn ~%.1f%%/min" % burn["burn"]]
        if burn["eta"] is not None and burn["ttr"] is not None:
            if burn["eta"] < burn["ttr"]:
                bits.append("~%dm to limit" % int(round(burn["eta"])))
            else:
                bits.append("resets first")
        diagnostics["trend_text"] = ", ".join(bits)

    opus = current.get("seven_day_opus")
    sonnet = current.get("seven_day_sonnet")
    if opus is not None and sonnet is not None and (opus > 0 or sonnet > 0):
        diagnostics["split_text"] = "weekly split: opus %.0f%%, sonnet %.0f%%" % (opus, sonnet)

    return diagnostics


def claude_usage_advice(data, checks, history=None):
    snapshot = claude_snapshot(data)
    if not snapshot:
        return []
    history = history or []
    check_map = {name if name == "read deny" else name.split(" ", 1)[0]: state
                 for name, state in checks}
    five_hour = snapshot.get("five_hour") or 0.0
    week_all = snapshot.get("seven_day") or 0.0
    week_opus = snapshot.get("seven_day_opus") or 0.0
    week_sonnet = snapshot.get("seven_day_sonnet") or 0.0

    advice = []
    burn = claude_five_hour_burn(snapshot, claude_recent_baseline(history, snapshot))

    # 1. Trend projection -- will the current burn hit the 5h limit before reset?
    if burn and burn["burn"] > 0.1 and burn["eta"] is not None and burn["ttr"] is not None:
        if burn["eta"] < burn["ttr"] and burn["eta"] <= 90:
            color = RED if burn["eta"] <= 30 else YELLOW
            advice.append(advice_entry(
                100, color,
                "5h burn ~%.1f%%/min. On track to hit the limit in ~%dm, before reset. "
                "Batch asks or pause heavy work." % (burn["burn"], int(round(burn["eta"]))),
            ))

    # 2. Hard limit pressure.
    if five_hour >= CRIT_USED_PCT:
        advice.append(advice_entry(
            98, RED,
            "5h window tight (%.0f%% used). Keep asks short and files small until reset." % five_hour,
        ))
    if week_all >= CRIT_USED_PCT:
        advice.append(advice_entry(
            96, RED,
            "Weekly window tight (%.0f%% used). Save full-model work for must-do tasks." % week_all,
        ))

    # 3. Opus looks expensive relative to Sonnet.
    if week_opus >= 60 and week_opus >= max(week_sonnet, 1.0) * 1.5:
        advice.append(advice_entry(
            90, YELLOW,
            "Opus weekly %.0f%% vs Sonnet %.0f%%. Route routine passes to Sonnet; "
            "save Opus for deep work." % (week_opus, week_sonnet),
        ))
    elif week_opus >= 80:
        advice.append(advice_entry(
            88, YELLOW,
            "Opus weekly %.0f%% used. Switch to Sonnet for routine work until it resets." % week_opus,
        ))

    # 4. Saver / config opportunities, but only when usage is under load.
    hot = five_hour >= WARN_USED_PCT or week_all >= WARN_USED_PCT or (burn and burn["burn"] > 0.3)
    if hot:
        if check_map.get("caveman") == "off":
            advice.append(advice_entry(
                86, YELLOW,
                "Caveman mode is off. Enabling it trims output tokens on every turn."))
        if check_map.get("read deny") == "off":
            advice.append(advice_entry(
                84, YELLOW,
                "No Read deny rules in settings.json. They keep binaries and dependency folders out of reads."))
        if check_map.get("codebase") == "off":
            advice.append(advice_entry(
                78, YELLOW,
                "Codebase-memory MCP is off; it avoids re-reading the same files each turn."))

    # 5. Paygo / overage note when the included weekly window is nearly gone.
    if snapshot.get("paygo_limit") and week_all >= 90:
        advice.append(advice_entry(
            82, YELLOW,
            "Weekly nearly used; extra-usage billing (%.0f/%.0f) applies beyond the plan."
            % (snapshot.get("paygo_used") or 0, snapshot["paygo_limit"]),
        ))

    # 6. Healthy fallbacks.
    if not advice:
        on_count = sum(1 for _, state in checks if state == "on")
        if burn and burn["eta"] is not None and burn["ttr"] is not None and burn["eta"] >= burn["ttr"]:
            advice.append(advice_entry(
                24, GREEN, "Pace is fine: the 5h window resets before this burn rate would hit the limit."))
        elif on_count >= 3:
            advice.append(advice_entry(
                20, GREEN, "Claude savers look healthy (%d on). Setup should keep context lean." % on_count))
        else:
            advice.append(advice_entry(18, GREEN, "Claude usage looks comfortable right now."))

    advice.sort(key=lambda item: item["priority"], reverse=True)
    return advice[:ADVISOR_MAX_LINES]


# --- Efficiency score (heuristic) -----------------------------------------
# A 0-100 nudge score per provider built ONLY from real signals. It is a
# heuristic, not a measurement of dollars saved -- it rewards the levers the
# user actually controls (savers on, model discipline, cache reuse, steady
# pace) so the scoreboard trends up as habits improve.


def _clamp(value, low, high):
    return max(low, min(high, value))


def score_color(score):
    if score >= 75:
        return GREEN
    if score >= 50:
        return YELLOW
    return RED


def claude_efficiency_score(data, checks, history):
    snapshot = claude_snapshot(data)
    if not snapshot:
        return None

    # Savers (0-45): on = full, cfg = half, off = none.
    if checks:
        unit = 45.0 / len(checks)
        savers = sum(
            unit * (1.0 if state == "on" else 0.5 if state == "cfg" else 0.0)
            for _, state in checks
        )
    else:
        savers = 22.5

    # Model discipline (0-25): Opus-heavy weeks score lower than Sonnet-led.
    opus = snapshot.get("seven_day_opus") or 0.0
    sonnet = snapshot.get("seven_day_sonnet") or 0.0
    if opus <= 0 and sonnet <= 0:
        model = 25.0
    else:
        opus_share = opus / (opus + sonnet) if (opus + sonnet) > 0 else 0.0
        model = 25.0 - opus_share * (25.0 - 6.0)
        if opus < 30:
            model = max(model, 20.0)

    # Pace (0-30): from the 5h utilization burn; neutral when unknown.
    burn = claude_five_hour_burn(snapshot, claude_recent_baseline(history, snapshot))
    if not burn or burn.get("burn") is None:
        pace = 21.0
    else:
        pace = _clamp(30.0 - (max(0.0, burn["burn"]) / 4.0) * 30.0, 0.0, 30.0)

    return int(round(_clamp(savers + model + pace, 0.0, 100.0)))


def codex_efficiency_score(data, history):
    snapshot = codex_snapshot(data)
    if not snapshot:
        return None
    input_tokens = snapshot.get("input") or 0.0
    if input_tokens <= 0:
        return None
    cached = snapshot.get("cached") or 0.0
    billable_output = snapshot.get("billable_output") or 0.0

    # Cache reuse (0-45): the biggest Codex lever.
    cache_pct = cached * 100.0 / input_tokens
    cache = _clamp(cache_pct / 80.0 * 45.0, 0.0, 45.0)

    # Output discipline (0-25): output much larger than input scores lower.
    ratio = billable_output / input_tokens
    output = 25.0 if ratio <= 0.5 else _clamp(25.0 - (ratio - 0.5) * 25.0, 0.0, 25.0)

    # Pace (0-30): token burn per minute; neutral when no baseline yet.
    baseline = codex_recent_baseline(history, snapshot)
    if baseline:
        previous, minutes = baseline
        delta = max(0.0, (input_tokens - float(previous.get("input") or 0))
                    + (billable_output - float(previous.get("billable_output") or 0)))
        burn = delta / minutes if minutes > 0 else 0.0
        pace = 30.0 if burn <= 50_000 else _clamp(30.0 - (burn - 50_000) / 150_000.0 * 30.0, 0.0, 30.0)
    else:
        pace = 20.0

    penalty = 5.0 if snapshot.get("fast_mode") else 0.0
    return int(round(_clamp(cache + output + pace - penalty, 0.0, 100.0)))


def append_score(scores, score, now_dt):
    items = [s for s in scores if isinstance(s, dict)]
    if score is None:
        return items
    entry = {"t": now_dt.isoformat(), "s": int(round(score))}
    if items:
        last = items[-1]
        last_dt = coerce_datetime(last.get("t"))
        if last_dt and (now_dt - last_dt).total_seconds() < 240 \
                and abs(int(last.get("s") or 0) - entry["s"]) < 2:
            return items[-SCORE_HISTORY_LIMIT:]
    items.append(entry)
    return items[-SCORE_HISTORY_LIMIT:]


def score_trend(scores, min_minutes=6, max_minutes=60):
    if not scores:
        return None
    current = scores[-1]
    current_dt = coerce_datetime(current.get("t"))
    if not current_dt:
        return None
    for item in reversed(scores[:-1]):
        item_dt = coerce_datetime(item.get("t"))
        if not item_dt:
            continue
        minutes = (current_dt - item_dt).total_seconds() / 60.0
        if min_minutes <= minutes <= max_minutes:
            return int(current.get("s") or 0) - int(item.get("s") or 0)
    return None


class Row:
    def __init__(self, parent, title):
        self.frame = tk.Frame(parent, bg=BG)
        top = tk.Frame(self.frame, bg=BG)
        top.pack(fill="x")
        self.title = tk.Label(top, text=title, bg=BG, fg=DIM, font=("Segoe UI", 8, "bold"), anchor="w")
        self.title.pack(side="left")
        self.pct = tk.Label(top, text="", bg=BG, fg=FG, font=("Segoe UI", 10, "bold"), anchor="e")
        self.pct.pack(side="right")
        self.bar = tk.Canvas(self.frame, height=7, bg=BAR_BG, highlightthickness=0)
        self.bar.pack(fill="x", pady=(3, 2))
        self.sub = tk.Label(self.frame, text="", bg=BG, fg=DIM, font=("Segoe UI", 8), anchor="w")
        self.sub.pack(fill="x")
        self.resets_at = None
        self.used_pct = 0.0
        self.window_seconds = None
        self.recovery = False
        self.bar.bind("<Configure>", lambda e: self.draw_bar())

    def update(self, used_pct, resets_at, window_seconds=None):
        if resets_at != self.resets_at:
            self._reset_polled = False
        self.resets_at = resets_at
        self.used_pct = used_pct
        self.window_seconds = window_seconds
        # Limit hit: enter recovery mode -- the bar drains and recolors toward
        # green as the reset countdown elapses.
        self.recovery = used_pct >= 99.5 and bool(window_seconds) and bool(resets_at)
        self.draw_bar()
        self.tick()

    def recovery_state(self):
        # (frac_remaining, progress); frac_remaining 1.0 at hit -> 0.0 at reset.
        dt = coerce_datetime(self.resets_at)
        if not dt or not self.window_seconds:
            return None
        remaining = (dt - datetime.now(timezone.utc)).total_seconds()
        remaining = max(0.0, min(float(self.window_seconds), remaining))
        frac_remaining = remaining / float(self.window_seconds)
        return frac_remaining, 1.0 - frac_remaining

    def draw_bar(self):
        self.bar.delete("all")
        width = self.bar.winfo_width()
        if width <= 1:
            width = WIDGET_WIDTH - 28
        if self.recovery:
            state = self.recovery_state()
            if state:
                frac_remaining, progress = state
                fill_w = int(width * frac_remaining)
                color = recovery_color(progress)
            else:
                fill_w, color = width, RED
        else:
            fill_w = int(width * min(self.used_pct, 100.0) / 100.0)
            color = severity_color(self.used_pct)
        if fill_w > 0:
            self.bar.create_rectangle(0, 0, fill_w, 8, fill=color, width=0)

    def update_pct_label(self):
        if self.recovery:
            state = self.recovery_state()
            progress = state[1] if state else 0.0
            self.pct.config(text="%.0f%% back" % (progress * 100.0), fg=recovery_color(progress))
        else:
            left = max(0.0, 100.0 - self.used_pct)
            self.pct.config(text="%.0f%% left" % left, fg=severity_color(self.used_pct))

    def tick(self):
        self.sub.config(text=fmt_countdown(self.resets_at) if self.resets_at else "")
        self.update_pct_label()
        if self.recovery:
            self.draw_bar()


class UsageSection:
    def __init__(self, parent, title):
        self.frame = tk.Frame(parent, bg=BG)
        header = tk.Frame(self.frame, bg=BG)
        header.pack(fill="x")
        self.title = tk.Label(header, text=title, bg=BG, fg=ACCENT, font=("Segoe UI", 8, "bold"), anchor="w")
        self.title.pack(side="left")
        self.meta = tk.Label(header, text="", bg=BG, fg=DIM, font=("Segoe UI", 8), anchor="e")
        self.meta.pack(side="right")
        self.rows_frame = tk.Frame(self.frame, bg=BG)
        self.rows_frame.pack(fill="x", pady=(4, 0))
        self.extra = tk.Label(
            self.frame,
            text="",
            bg=BG,
            fg=DIM,
            font=("Segoe UI", 8),
            anchor="w",
            justify="left",
            wraplength=WIDGET_WIDTH - 28,
        )
        self.extra.pack(fill="x", pady=(2, 0))
        self.rows = {}

    def clear_rows(self):
        for row in self.rows.values():
            row.frame.destroy()
        self.rows.clear()

    def set_meta(self, text):
        self.meta.config(text=text)

    def set_extra(self, text):
        self.extra.config(text=text)

    def apply_rows(self, row_defs, data):
        active = set()
        for key, title in row_defs:
            limit = data.get(key)
            row = self.rows.get(key)
            if limit and limit.get("used_pct") is not None:
                if not row:
                    row = self.rows[key] = Row(self.rows_frame, title)
                    row.frame.pack(fill="x", pady=(0, 7))
                row.update(float(limit.get("used_pct") or 0), limit.get("resets_at"),
                           limit.get("window_seconds"))
                active.add(key)
            elif row:
                row.frame.pack_forget()

        for key in list(self.rows):
            if key not in active:
                self.rows[key].frame.destroy()
                del self.rows[key]

    def tick(self):
        for row in self.rows.values():
            row.tick()


class EfficiencyRow:
    def __init__(self, parent, title):
        self.frame = tk.Frame(parent, bg=BG)
        self.title = tk.Label(self.frame, text=title, bg=BG, fg=DIM,
                              font=("Segoe UI", 8, "bold"), width=7, anchor="w")
        self.title.pack(side="left")
        self.score = tk.Label(self.frame, text="--", bg=BG, fg=DIM,
                              font=("Segoe UI", 11, "bold"), width=3, anchor="w")
        self.score.pack(side="left")
        self.trend = tk.Label(self.frame, text="", bg=BG, fg=DIM,
                              font=("Segoe UI", 8), width=4, anchor="w")
        self.trend.pack(side="left")
        self.spark = tk.Canvas(self.frame, width=72, height=16, bg=BG, highlightthickness=0)
        self.spark.pack(side="right", pady=1)

    def update(self, score, trend, series):
        if score is None:
            self.score.config(text="--", fg=DIM)
            self.trend.config(text="")
            self.spark.delete("all")
            return
        color = score_color(score)
        self.score.config(text="%d" % score, fg=color)
        if trend is None:
            self.trend.config(text="~", fg=DIM)
        elif trend > 0:
            self.trend.config(text="▲%d" % trend, fg=GREEN)
        elif trend < 0:
            self.trend.config(text="▼%d" % abs(trend), fg=RED)
        else:
            self.trend.config(text="•", fg=DIM)
        self.draw_spark(series, color)

    def draw_spark(self, series, color):
        canvas = self.spark
        canvas.delete("all")
        values = [int(v) for v in series[-24:]]
        width = int(canvas["width"])
        height = int(canvas["height"])
        if len(values) < 2:
            return
        n = len(values)
        points = []
        for i, value in enumerate(values):
            x = 1 + i * (width - 2) / (n - 1)
            y = (height - 1) - _clamp(value, 0, 100) / 100.0 * (height - 2)
            points.extend((x, y))
        canvas.create_line(*points, fill=color, width=1, smooth=True)


def tray_image():
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([2, 2, 61, 61], radius=14, fill=(22, 22, 28, 255))
    # three usage bars in the brand/status palette
    d.rounded_rectangle([14, 16, 50, 23], radius=3, fill=(217, 119, 87, 255))
    d.rounded_rectangle([14, 29, 42, 36], radius=3, fill=(76, 175, 125, 255))
    d.rounded_rectangle([14, 42, 34, 49], radius=3, fill=(217, 164, 65, 255))
    return img


class Widget:
    def __init__(self, mode="both"):
        self.mode = mode
        self.providers = MODE_PROVIDERS[mode]
        self.state_path = state_path(mode)
        self.tray_icon = None
        state = None
        try:
            with open(state_path(mode), "r", encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError):
            state = {}
        self.topmost = bool(state.get("topmost", True))
        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", self.topmost)
        self.root.configure(bg=BG)

        header = tk.Frame(self.root, bg=BG)
        header.pack(fill="x", padx=12, pady=(10, 6))
        tk.Label(header, text=MODE_TITLES[mode], bg=BG, fg=ACCENT, font=("Segoe UI", 9, "bold")).pack(side="left")
        close = tk.Label(header, text="X", bg=BG, fg=DIM, font=("Segoe UI", 9, "bold"), cursor="hand2")
        close.pack(side="right")
        close.bind("<Button-1>", lambda e: self.on_close())

        refresh = tk.Label(header, text="R", bg=BG, fg=DIM, font=("Segoe UI", 8, "bold"), cursor="hand2")
        refresh.pack(side="right", padx=(0, 8))
        refresh.bind("<Button-1>", lambda e: self.poll_now())

        self.body = tk.Frame(self.root, bg=BG)
        self.body.pack(fill="x", padx=12)
        self.sections = {}
        for i, provider in enumerate(self.providers):
            section = UsageSection(self.body, provider.upper())
            section.frame.pack(fill="x", pady=(0, 8) if i < len(self.providers) - 1 else 0)
            self.sections[provider] = section
        self.alert = tk.Label(
            self.root,
            text="",
            bg=BG,
            fg=DIM,
            font=("Segoe UI", 8, "bold"),
            anchor="w",
            justify="left",
        )
        self.alert.pack(fill="x", padx=12, pady=(8, 0))

        eff_header = tk.Frame(self.root, bg=BG)
        eff_header.pack(fill="x", padx=12, pady=(10, 2))
        tk.Label(eff_header, text="EFFICIENCY", bg=BG, fg=DIM,
                 font=("Segoe UI", 8, "bold"), anchor="w").pack(side="left")
        tk.Label(eff_header, text="heuristic 0-100", bg=BG, fg=DIM,
                 font=("Segoe UI", 7), anchor="e").pack(side="right")
        self.eff_box = tk.Frame(self.root, bg=BG)
        self.eff_box.pack(fill="x", padx=12)
        self.eff_rows = {}
        for provider in self.providers:
            eff_row = EfficiencyRow(self.eff_box, provider.upper())
            eff_row.frame.pack(fill="x", pady=(0, 1))
            self.eff_rows[provider] = eff_row

        tk.Label(
            self.root,
            text="TOKEN SAVERS",
            bg=BG,
            fg=DIM,
            font=("Segoe UI", 8, "bold"),
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 2))
        self.opt_grid = tk.Frame(self.root, bg=BG)
        self.opt_grid.pack(fill="x", padx=12)
        self.opt_grid.columnconfigure(0, weight=1)
        self.opt_grid.columnconfigure(1, weight=1)

        tk.Label(
            self.root,
            text="ADVICE",
            bg=BG,
            fg=DIM,
            font=("Segoe UI", 8, "bold"),
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 2))
        self.advice_box = tk.Frame(self.root, bg=BG)
        self.advice_box.pack(fill="x", padx=12)

        self.tollgate = tk.Label(self.root, text="", bg=BG, fg=DIM, font=("Segoe UI", 7), anchor="w",
                                 justify="left", wraplength=WIDGET_WIDTH - 24)
        self.tollgate.pack(fill="x", padx=12, pady=(6, 0))
        self.status = tk.Label(self.root, text="loading...", bg=BG, fg=DIM, font=("Segoe UI", 7), anchor="w")
        self.status.pack(fill="x", padx=12, pady=(6, 8))
        self.advisor_history = load_advisor_history()

        for widget in (self.root, header):
            widget.bind("<Button-1>", self.drag_start)
            widget.bind("<B1-Motion>", self.drag_move)
            widget.bind("<ButtonRelease-1>", lambda e: self.save_state())

        menu = tk.Menu(self.root, tearoff=0, bg=CARD, fg=FG, activebackground=ACCENT)
        menu.add_command(label="Refresh now", command=self.poll_now)
        menu.add_separator()
        self.startup_var = tk.BooleanVar(value=self.ensure_startup_default())
        menu.add_checkbutton(label="Run at startup", variable=self.startup_var, command=self.toggle_startup)
        self.tray_var = tk.BooleanVar(value=bool(state.get("tray", False)) and HAS_TRAY)
        menu.add_checkbutton(
            label="Run in tray" if HAS_TRAY else "Run in tray (needs pystray)",
            variable=self.tray_var, command=self.toggle_tray,
            state="normal" if HAS_TRAY else "disabled",
        )
        self.topmost_var = tk.BooleanVar(value=self.topmost)
        menu.add_checkbutton(label="Always on top", variable=self.topmost_var, command=self.toggle_topmost)
        menu.add_separator()
        cleanup = read_tollgate()
        self.cleanup_var = tk.BooleanVar(value=cleanup.get("auto_cleanup") is True)
        menu.add_checkbutton(label="Claude auto-cleanup (handoff, then compact)",
                             variable=self.cleanup_var, command=self.apply_cleanup)
        self.compact_var = tk.IntVar(
            value=cleanup["compact_at"] if cleanup.get("compact_at") in COMPACT_PRESETS else 200000)
        points = tk.Menu(menu, tearoff=0, bg=CARD, fg=FG, activebackground=ACCENT)
        for tokens in COMPACT_PRESETS:
            points.add_radiobutton(label="Compact at %dk tokens" % (tokens // 1000), variable=self.compact_var,
                                   value=tokens, command=self.apply_cleanup)
        menu.add_cascade(label="Auto-cleanup point", menu=points)
        menu.add_separator()
        menu.add_command(label="Close", command=self.quit)
        self.menu = menu
        self.root.bind("<Button-3>", lambda e: menu.tk_popup(e.x_root, e.y_root))

        self.root.geometry(self.initial_geometry())
        self.polling = False
        self._poll_after_id = None
        if self.tray_var.get():
            self.start_tray()
        self.poll_now()
        self.root.after(1000, self.tick)

    def initial_geometry(self):
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            return "%dx160+%d+%d" % (WIDGET_WIDTH, state["x"], state["y"])
        except (OSError, ValueError, KeyError):
            screen_w = self.root.winfo_screenwidth()
            return "%dx160+%d+%d" % (WIDGET_WIDTH, screen_w - WIDGET_WIDTH - 24, 24)

    def load_state(self):
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def save_state(self, **extra):
        state = self.load_state()
        state.update({"x": self.root.winfo_x(), "y": self.root.winfo_y()})
        state.update(extra)
        try:
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump(state, f)
        except OSError:
            pass

    def ensure_startup_default(self):
        # Read-only: the checkbox reflects whether the Startup shortcut exists.
        # The shortcut is created by install_startup.ps1 (trusted shell), never
        # by this process -- writing autostart from here trips antivirus.
        return startup_enabled(self.mode)

    def toggle_startup(self):
        if self.startup_var.get():
            # Best-effort: ask a trusted shell (powershell) to create the
            # shortcut. May be blocked by AV; revert the checkbox if it is.
            try:
                self.create_startup_shortcut()
                self.save_state(startup_optout=False)
            except (OSError, subprocess.SubprocessError):
                pass
            self.startup_var.set(startup_enabled(self.mode))
        else:
            disable_startup(self.mode)
            self.save_state(startup_optout=True)
            self.startup_var.set(False)

    def create_startup_shortcut(self):
        target, args = startup_launch(self.mode)
        link = startup_shortcut_path(self.mode)
        try:
            os.remove(legacy_startup_shortcut_path(self.mode))
        except FileNotFoundError:
            pass
        ps = (
            "$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%s');"
            "$s.TargetPath='%s';$s.Arguments='%s';"
            "$s.WorkingDirectory='%s';$s.Save()"
            % (link, target, args.replace("'", "''"), APP_DIR)
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, timeout=15,
            creationflags=0x08000000,
        )

    def apply_cleanup(self):
        try:
            set_auto_cleanup(self.cleanup_var.get(), self.compact_var.get())
        except OSError:
            pass
        self.refresh_tollgate()
        self.resize()

    def refresh_tollgate(self):
        cfg = read_tollgate()  # re-read: the file can also be edited by hand
        on = cfg.get("auto_cleanup") is True
        self.cleanup_var.set(on)
        if cfg.get("compact_at") in COMPACT_PRESETS:
            self.compact_var.set(cfg["compact_at"])
        state = "ON at %dk" % (self.compact_var.get() // 1000) if on else "off"
        self.tollgate.config(text=" | ".join(filter(None, ["auto-cleanup " + state, tollgate_headline()])),
                             fg=GREEN if on else DIM)

    def toggle_topmost(self):
        self.topmost = bool(self.topmost_var.get())
        self.root.attributes("-topmost", self.topmost)
        if self.topmost:
            self.root.lift()
        self.save_state(topmost=self.topmost)

    def toggle_tray(self):
        if self.tray_var.get():
            self.start_tray()
        else:
            self.stop_tray()
            self.show_window()
        self.save_state(tray=self.tray_var.get())

    def start_tray(self):
        if not HAS_TRAY or self.tray_icon is not None:
            return
        menu = pystray.Menu(
            pystray.MenuItem("Show / hide", self._tray_toggle, default=True),
            pystray.MenuItem("Refresh now", lambda i: self.root.after(0, self.poll_now)),
            pystray.MenuItem("Quit", lambda i: self.root.after(0, self.quit)),
        )
        self.tray_icon = pystray.Icon(
            "ai_usage_widget", tray_image(), MODE_TITLES[self.mode], menu
        )
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def stop_tray(self):
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None

    def _tray_toggle(self, icon=None, item=None):
        self.root.after(0, self.toggle_visibility)

    def toggle_visibility(self):
        if self.root.state() == "withdrawn":
            self.show_window()
        else:
            self.root.withdraw()

    def show_window(self):
        self.root.deiconify()
        self.root.attributes("-topmost", self.topmost)
        self.root.lift()

    def on_close(self):
        # X hides to tray when tray is active; otherwise it quits.
        if self.tray_icon is not None:
            self.root.withdraw()
        else:
            self.quit()

    def drag_start(self, event):
        self._dx = event.x_root - self.root.winfo_x()
        self._dy = event.y_root - self.root.winfo_y()

    def drag_move(self, event):
        self.root.geometry("+%d+%d" % (event.x_root - self._dx, event.y_root - self._dy))

    def poll_now(self):
        if self.polling:
            return
        if self._poll_after_id is not None:
            try:
                self.root.after_cancel(self._poll_after_id)
            except tk.TclError:
                pass
            self._poll_after_id = None
        self.polling = True
        threading.Thread(target=self._poll, daemon=True).start()

    def _poll(self):
        data = {}
        errors = {}
        fetchers = {"claude": fetch_claude_usage, "codex": fetch_codex_usage}

        for provider in self.providers:
            try:
                data[provider] = fetchers[provider]()
            except Exception as exc:
                data[provider] = None
                errors[provider] = str(exc)

        self.root.after(0, self.apply, data, errors)

    def resize(self):
        self.root.update_idletasks()
        self.root.geometry("%dx%d" % (WIDGET_WIDTH, self.root.winfo_reqheight()))

    def schedule_next_poll(self):
        delay = self.next_poll_seconds() * 1000
        self._poll_after_id = self.root.after(delay, self.poll_now)

    def next_poll_seconds(self):
        urgent = []
        warning = []
        for provider in self.providers:
            section = self.sections.get(provider)
            if not section:
                continue
            info = most_urgent_limit(section.rows)
            if not info:
                continue
            used_pct = float(getattr(info["row"], "used_pct", 0.0))
            if used_pct >= WARN_USED_PCT:
                warning.append(provider)
            if used_pct >= CRIT_USED_PCT:
                urgent.append(provider)
        if len(warning) >= 2 or urgent:
            return FAST_POLL_SECONDS
        if warning:
            return MEDIUM_POLL_SECONDS
        return POLL_SECONDS

    def refresh_alert(self):
        warning_providers = []
        critical_provider = False
        parts = []
        for provider in self.providers:
            section = self.sections.get(provider)
            if not section:
                continue
            info = most_urgent_limit(section.rows)
            if not info:
                continue
            row = info["row"]
            used_pct = float(getattr(row, "used_pct", 0.0))
            if used_pct < WARN_USED_PCT:
                continue
            warning_providers.append(provider)
            if used_pct >= CRIT_USED_PCT:
                critical_provider = True
            left_pct = max(0.0, 100.0 - used_pct)
            countdown = fmt_countdown(info["resets_at"]) if info["resets_at"] else ""
            bit = "%s %s %.0f%% left" % (
                provider,
                limit_display_name(provider, info["key"]).lower(),
                left_pct,
            )
            if countdown:
                bit += " | " + countdown
            parts.append(bit)

        if len(warning_providers) >= 2:
            prefix = "both near limits: "
            color = RED if critical_provider else YELLOW
            text = prefix + " || ".join(parts)
        elif len(warning_providers) == 1:
            prefix = warning_providers[0] + " near limit: "
            color = RED if critical_provider else YELLOW
            text = prefix + parts[0]
        else:
            text = "live countdown active"
            color = DIM

        self.alert.config(text=text, fg=color)

    def update_codex_history(self, data, err):
        if err:
            return
        snapshot = codex_snapshot(data)
        if not snapshot:
            return
        current = self.advisor_history.get("codex") or []
        updated = append_codex_history(current, snapshot)
        if updated != current:
            self.advisor_history["codex"] = updated
            save_advisor_history(self.advisor_history)

    def update_claude_history(self, data, err):
        if err:
            return
        snapshot = claude_snapshot(data)
        if not snapshot:
            return
        current = self.advisor_history.get("claude") or []
        updated = append_claude_history(current, snapshot)
        if updated != current:
            self.advisor_history["claude"] = updated
            save_advisor_history(self.advisor_history)

    def update_efficiency(self, data, checks):
        now_dt = datetime.now(timezone.utc)
        changed = False
        scorers = {
            "claude": lambda: claude_efficiency_score(
                data.get("claude"), checks.get("claude") or [], self.advisor_history.get("claude") or []),
            "codex": lambda: codex_efficiency_score(
                data.get("codex"), self.advisor_history.get("codex") or []),
        }
        for provider in self.providers:
            row = self.eff_rows.get(provider)
            if not row:
                continue
            score = scorers[provider]()
            series_key = provider + "_scores"
            series = self.advisor_history.get(series_key) or []
            if score is not None:
                updated = append_score(series, score, now_dt)
                if updated != series:
                    self.advisor_history[series_key] = updated
                    series = updated
                    changed = True
            trend = score_trend(series)
            row.update(score, trend, [int(item.get("s") or 0) for item in series])
        if changed:
            save_advisor_history(self.advisor_history)

    def apply(self, data, errors):
        self.polling = False
        try:
            if "claude" in self.providers:
                self.update_claude_history(data.get("claude"), errors.get("claude"))
            if "codex" in self.providers:
                self.update_codex_history(data.get("codex"), errors.get("codex"))

            if "claude" in self.providers:
                self.apply_claude(data.get("claude"), errors.get("claude"))
            if "codex" in self.providers:
                self.apply_codex(data.get("codex"), errors.get("codex"))

            checks = {}
            advice = {}
            if "claude" in self.providers:
                checks["claude"] = claude_optimizer_checks()
                advice["claude"] = claude_usage_advice(
                    data.get("claude"), checks["claude"], self.advisor_history.get("claude") or [])
            if "codex" in self.providers:
                checks["codex"] = codex_optimizer_checks(data.get("codex") or {})
                advice["codex"] = codex_usage_advice(data.get("codex") or {}, self.advisor_history.get("codex") or [])
            self.apply_checks(checks)
            self.apply_advice(advice)
            self.update_efficiency(data, checks)

            now_text = datetime.now().strftime("%H:%M:%S")
            if errors and len(errors) == len(self.providers):
                msg = " | ".join("%s: %s" % (name, err[:36]) for name, err in errors.items())
                self.status.config(text=msg, fg=RED)
            elif errors:
                failed = ",".join(errors)
                self.status.config(text="updated %s | %s err" % (now_text, failed), fg=YELLOW)
            else:
                self.status.config(text="updated " + now_text, fg=DIM)

            self.refresh_alert()
            self.refresh_tollgate()
            self.resize()
        finally:
            self.schedule_next_poll()

    def apply_claude(self, data, err):
        section = self.sections["claude"]
        if err:
            # keep last known rows visible; just flag the section
            section.set_meta("offline")
            section.set_extra(err[:64])
            return
        if not data:
            section.clear_rows()
            section.set_meta("not found")
            section.set_extra("")
            return

        row_data = {}
        for key, _ in CLAUDE_LIMIT_ROWS:
            limit = data.get(key) or {}
            if "utilization" in limit:
                row_data[key] = {
                    "used_pct": float(limit.get("utilization") or 0),
                    "resets_at": limit.get("resets_at"),
                    "window_seconds": CLAUDE_WINDOW_SECONDS.get(key),
                }
        section.apply_rows(CLAUDE_LIMIT_ROWS, row_data)

        extra = data.get("extra_usage") or {}
        has_paygo = bool(extra.get("is_enabled") and extra.get("monthly_limit"))
        section.set_meta("included + paygo" if has_paygo else "included plan")

        extra_lines = []
        if has_paygo:
            extra_lines.append(
                "paygo: %.0f / %.0f %s"
                % (
                    extra.get("used_credits") or 0,
                    extra.get("monthly_limit") or 0,
                    extra.get("currency") or "",
                )
            )
        diagnostics = claude_session_diagnostics(data, self.advisor_history.get("claude") or [])
        if diagnostics.get("trend_text"):
            extra_lines.append(diagnostics["trend_text"])
        if diagnostics.get("split_text"):
            extra_lines.append(diagnostics["split_text"])
        section.set_extra("\n".join(extra_lines))

    def apply_codex(self, data, err):
        section = self.sections["codex"]
        if err:
            section.set_meta("offline")
            section.set_extra(err[:64])
            return
        if not data:
            section.clear_rows()
            section.set_meta("not installed")
            section.set_extra("")
            return

        rate_limits = data.get("rate_limits") or {}
        row_data = {}
        for key, _ in CODEX_LIMIT_ROWS:
            limit = rate_limits.get(key) or {}
            if limit.get("used_percent") is not None:
                window_minutes = limit.get("window_minutes")
                row_data[key] = {
                    "used_pct": float(limit.get("used_percent") or 0),
                    "resets_at": limit.get("resets_at"),
                    "window_seconds": int(window_minutes) * 60 if window_minutes else None,
                }
        section.apply_rows(CODEX_LIMIT_ROWS, row_data)

        meta_bits = []
        if data.get("model"):
            meta_bits.append(data["model"])
        if data.get("plan_type"):
            meta_bits.append(str(data["plan_type"]))
        meta_bits.append(CODEX_BILLING_LABELS.get(data.get("billing_mode"), "billing unknown"))
        section.set_meta(" | ".join(meta_bits))

        mix = billable_token_mix(data.get("total_usage") or {})
        token_text = ""
        if mix["input"] > 0:
            token_text = "session: %s in, %s cache, %s out" % (
                short_num(mix["input"]),
                short_num(mix["cached"]),
                short_num(mix["billable_output"]),
            )

        est = data.get("estimate") or {}
        est_text = ""
        if data.get("billing_mode") == "api" and est.get("usd") is not None:
            est_text = "est: $%.2f" % est["usd"]
        elif est.get("credits") is not None:
            est_text = "base est: %.2f cr" % est["credits"]
            if data.get("fast_mode"):
                est_text += " (fast varies)"

        extra_lines = []
        if token_text and est_text:
            extra_lines.append(token_text + " | " + est_text)
        elif token_text or est_text:
            extra_lines.append(token_text or est_text)

        diagnostics = codex_session_diagnostics(data, self.advisor_history.get("codex") or [])
        if diagnostics.get("task_text"):
            extra_lines.append(diagnostics["task_text"])
        if diagnostics.get("delta_text"):
            extra_lines.append(diagnostics["delta_text"])
        if diagnostics.get("savings_text"):
            extra_lines.append(diagnostics["savings_text"])

        section.set_extra("\n".join(extra_lines))

    def apply_checks(self, checks_by_provider):
        for widget in self.opt_grid.winfo_children():
            widget.destroy()

        row_idx = 0
        for provider, title in (("claude", "CLAUDE"), ("codex", "CODEX")):
            checks = checks_by_provider.get(provider) or []
            if not checks:
                continue
            tk.Label(
                self.opt_grid,
                text=title,
                bg=BG,
                fg=DIM,
                font=("Segoe UI", 8, "bold"),
                anchor="w",
            ).grid(row=row_idx, column=0, columnspan=2, sticky="w", pady=(0, 2))
            row_idx += 1
            for i, (name, state) in enumerate(checks):
                text = "o " + name + (" (cfg)" if state == "cfg" else "")
                tk.Label(
                    self.opt_grid,
                    text=text,
                    bg=BG,
                    fg=STATUS_COLOR[state],
                    font=("Segoe UI", 8),
                    anchor="w",
                ).grid(row=row_idx + i // 2, column=i % 2, sticky="w", pady=(0, 1))
            row_idx += (len(checks) + 1) // 2

        self.resize()

    def update_efficiency(self, data, checks):
        now_dt = datetime.now(timezone.utc)
        changed = False
        for provider, row in self.eff_rows.items():
            if provider == "claude":
                score = claude_efficiency_score(
                    data.get("claude"), checks.get("claude") or [],
                    self.advisor_history.get("claude") or [])
            else:
                score = codex_efficiency_score(
                    data.get("codex") or {}, self.advisor_history.get("codex") or [])
            key = provider + "_scores"
            series = self.advisor_history.get(key) or []
            updated = append_score(series, score, now_dt)
            if updated != series:
                self.advisor_history[key] = updated
                changed = True
            row.update(score, score_trend(updated), [s["s"] for s in updated])
        if changed:
            save_advisor_history(self.advisor_history)

    def apply_advice(self, advice_by_provider):
        for widget in self.advice_box.winfo_children():
            widget.destroy()

        row_idx = 0
        for provider, title in (("claude", "CLAUDE"), ("codex", "CODEX")):
            advice = advice_by_provider.get(provider) or []
            if not advice:
                continue
            tk.Label(
                self.advice_box,
                text=title,
                bg=BG,
                fg=DIM,
                font=("Segoe UI", 8, "bold"),
                anchor="w",
            ).grid(row=row_idx, column=0, sticky="w", pady=(0, 2))
            row_idx += 1
            for item in advice:
                tk.Label(
                    self.advice_box,
                    text="o " + item["text"],
                    bg=BG,
                    fg=item["color"],
                    font=("Segoe UI", 8),
                    anchor="w",
                    justify="left",
                    wraplength=WIDGET_WIDTH - 32,
                ).grid(row=row_idx, column=0, sticky="w", pady=(0, 2))
                row_idx += 1

    def tick(self):
        now_utc = datetime.now(timezone.utc)
        for section in self.sections.values():
            section.tick()
            for row in section.rows.values():
                dt = coerce_datetime(row.resets_at)
                if dt and dt < now_utc and not getattr(row, "_reset_polled", False) and not self.polling:
                    row._reset_polled = True
                    self.poll_now()
        self.refresh_alert()
        self._tickn = getattr(self, "_tickn", 0) + 1
        if self.topmost and self._tickn % 5 == 0 and self.root.state() != "withdrawn":
            self.root.attributes("-topmost", True)
            self.root.lift()
        self.root.after(1000, self.tick)

    def quit(self):
        self.stop_tray()
        try:
            self.save_state()
        except tk.TclError:
            pass
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    if "--once" in sys.argv:
        claude = None
        codex = None
        try:
            claude = fetch_claude_usage()
        except Exception as exc:
            claude = {"error": str(exc)}
        try:
            codex = fetch_codex_usage()
        except Exception as exc:
            codex = {"error": str(exc)}
        print(json.dumps({"claude": claude, "codex": codex}, indent=2))
        print(
            json.dumps(
                {
                    "claude": claude_optimizer_checks(),
                    "codex": codex_optimizer_checks(codex if isinstance(codex, dict) else {}),
                },
                indent=2,
            )
        )
        history = load_advisor_history()
        if isinstance(codex, dict):
            history["codex"] = append_codex_history(history.get("codex") or [], codex_snapshot(codex))
        if isinstance(claude, dict):
            history["claude"] = append_claude_history(history.get("claude") or [], claude_snapshot(claude))
        claude_checks = claude_optimizer_checks()
        print(
            json.dumps(
                {
                    "claude_efficiency": claude_efficiency_score(
                        claude if isinstance(claude, dict) else None,
                        claude_checks, history.get("claude") or []),
                    "codex_efficiency": codex_efficiency_score(
                        codex if isinstance(codex, dict) else None,
                        history.get("codex") or []),
                    "codex_diagnostics": codex_session_diagnostics(
                        codex if isinstance(codex, dict) else {},
                        history.get("codex") or [],
                    ),
                    "claude_diagnostics": claude_session_diagnostics(
                        claude if isinstance(claude, dict) else {},
                        history.get("claude") or [],
                    ),
                    "claude": claude_usage_advice(
                        claude if isinstance(claude, dict) else {},
                        claude_checks,
                        history.get("claude") or [],
                    ),
                    "codex": codex_usage_advice(
                        codex if isinstance(codex, dict) else {},
                        history.get("codex") or [],
                    ),
                },
                indent=2,
            )
        )
        sys.exit(0)

    if "--claude" in sys.argv:
        run_mode = "claude"
    elif "--codex" in sys.argv:
        run_mode = "codex"
    else:
        run_mode = "both"

    _guard = socket.socket()
    try:
        _guard.bind(("127.0.0.1", MODE_PORTS[run_mode]))
        _guard.listen(1)
    except OSError:
        sys.exit(0)
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    Widget(run_mode).run()
