import os
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def env(name, default=None):
    return os.environ.get(name, default)


TMS_BASE_URL = env("TMS_BASE_URL", "http://127.0.0.1:9100").rstrip("/")
TMS_API_KEY = env("TMS_API_KEY", "")          # default tenant key for the poller/webhook
DB_PATH = env("DB_PATH", str(ROOT / "data" / "rescue.db"))
ENABLE_EVAL_HOOKS = env("ENABLE_EVAL_HOOKS", "0") == "1"
REMINDER_AFTER_SECS = int(env("REMINDER_AFTER_SECS", "1800"))
HANDOFF_AFTER_SECS = int(env("HANDOFF_AFTER_SECS", "3600"))   # silence after the reminder -> ops queue
POLL_SECS = int(env("POLL_SECS", "0"))         # 0 = don't poll, rely on webhook / manual sync
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY", "")
LLM_MODEL = env("LLM_MODEL", "claude-haiku-4-5")
TMS_RPM = int(env("TMS_RPM", "28"))            # stay a hair under the 30/min limit
TMS_TIMEOUT = float(env("TMS_TIMEOUT", "8"))
CONSOLE_TOKEN = env("CONSOLE_TOKEN", "")       # if set, console API needs ?token= or X-Console-Token

# rough unit costs in rupees, used for the cost-per-rescue number
COST_PER_WA_MSG = float(env("COST_PER_WA_MSG", "0.35"))
COST_PER_LLM_CALL = float(env("COST_PER_LLM_CALL", "0.05"))
RTO_COST_RS = float(env("RTO_COST_RS", "175"))  # midpoint of the 150-200 in the brief

# actions that wait for an ops click before they reach the TMS, for every brand (e.g. APPROVE_ACTIONS=rto).
# Brands can also set approve_actions in config/brands.toml. opt_out is never held back.
APPROVE_ACTIONS = [a.strip() for a in env("APPROVE_ACTIONS", "").split(",") if a.strip()]


def load_brands():
    p = ROOT / "config" / "brands.toml"
    if not p.exists():
        return {"default": {}}
    with open(p, "rb") as f:
        return tomllib.load(f)


BRANDS = load_brands()


def brand_cfg(brand):
    base = dict(BRANDS.get("default", {}))
    if brand and brand in BRANDS:
        base.update(BRANDS[brand])
    return base