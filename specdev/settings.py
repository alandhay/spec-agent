"""The workbench's settings, from the environment; on your own machine the hosted ones are all unset.

Read as ``settings.NAME`` when they are used (not copied at import), so a test can change one
in one place.
"""

from __future__ import annotations

import os
from pathlib import Path

from .bench import ROOT

# Hosted settings; all unset on your own machine.
POOL = os.environ.get("SPECDEV_COGNITO_POOL", "")             # e.g. us-east-1_AbCdEf
CLIENT = os.environ.get("SPECDEV_COGNITO_CLIENT", "")
AUTH_DOMAIN = os.environ.get("SPECDEV_COGNITO_DOMAIN", "")    # e.g. name.auth.us-east-1.amazoncognito.com
BUCKET = os.environ.get("SPECDEV_BUCKET", "") if POOL else ""  # where the library of projects is kept
DATA = Path(os.environ.get("SPECDEV_DATA") or ROOT / "data")
STARTING_BUDGET = float(os.environ.get("SPECDEV_STARTING_BUDGET", "10"))  # the old dollar budgets (carried over as cycles)
MAX_RUNNING = int(os.environ.get("SPECDEV_MAX_RUNNING", "6"))  # requests being worked on at once
IDLE_S = float(os.environ.get("SPECDEV_IDLE_MINUTES", "30")) * 60
IDLE_DESK_S = float(os.environ.get("SPECDEV_DESK_IDLE_MINUTES", "30")) * 60   # a project left idle this long stops
MAX_DESKS = int(os.environ.get("SPECDEV_MAX_DESKS", "4"))     # projects with their own emulator and agent, per person
MCP_KEY = os.environ.get("SPECDEV_MCP_KEY", "")                # the assistants' way in is /mcp/<this>; unset = none
MCP_USER = os.environ.get("SPECDEV_MCP_USER", "") or "local"  # the person assistants act as
PUBLIC_URL = os.environ.get("SPECDEV_URL", "").rstrip("/")    # how the outside world reaches this server
ACTIVITY = os.environ.get("SPECDEV_ACTIVITY", "")             # touched while in use; the instance stops when it goes stale
# Who may use the admin page (sign-in addresses, comma-separated). On your own machine, you.
ADMINS = {a.strip().lower() for a in os.environ.get("SPECDEV_ADMINS", "").split(",") if a.strip()}
# There is no payment step yet, so a pack "bought" on the page is free. Only admins may add one
# (to try the page) unless this is set, e.g. on a test stack where nobody spends real money.
FREE_PACKS = os.environ.get("SPECDEV_FREE_PACKS", "") == "1"
