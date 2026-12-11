#!/usr/bin/env python3
"""Send a concise Pokemon LeafGreen AI status update via Discord DM."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
import requests

BASE_DIR = Path("/home/calvin/pokemon-leafgreen-ai")
ENV_PATH = Path("/home/calvin/.hermes/.env")
USER_ID = "290956927347851265"


def load_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip("'\"")
    return out


def main() -> int:
    env = load_env(ENV_PATH)
    token = env.get("DISCORD_BOT_TOKEN", "")
    if not token:
        print("Missing DISCORD_BOT_TOKEN", file=sys.stderr)
        return 1

    hdr = {"Authorization": f"Bot {token}"}

    # Check if run.py is alive
    ps = subprocess.run(["pgrep", "-f", "/home/calvin/pokemon-leafgreen-ai/run.py"], capture_output=True, text=True)
    running = ps.returncode == 0

    plan_path = BASE_DIR / "state" / "plan_state.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8")) if plan_path.exists() else {}

    log_path = BASE_DIR / "state" / "run_log.jsonl"
    last_log = {}
    if log_path.exists():
        lines = [ln for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            last_log = json.loads(lines[-1])

    status_word = "RUNNING" if running else "STOPPED"
    milestone = plan.get("milestone_id", "unknown")
    objective = plan.get("objective", "N/A")
    cur_map = last_log.get("map", "unknown")
    pos = last_log.get("pos", "?")
    explored = last_log.get("explored_pct", 0)
    step = last_log.get("step", 0)
    last_act = last_log.get("summary", "N/A")

    msg = (
        f"**LeafGreen AI Update ({status_word})**\n"
        f"- **Milestone:** `{milestone}`\n"
        f"- **Objective:** {objective}\n"
        f"- **Location:** `{cur_map}` {pos} ({explored}% explored)\n"
        f"- **Step #{step}:** `{last_act}`"
    )

    dm_resp = requests.post(
        "https://discord.com/api/v10/users/@me/channels",
        headers=hdr,
        json={"recipient_id": USER_ID},
        timeout=10,
    )
    dm_resp.raise_for_status()
    dm_chan_id = dm_resp.json()["id"]

    shot = BASE_DIR / "state" / "latest_screen.png"
    if shot.exists():
        with shot.open("rb") as f:
            r = requests.post(
                f"https://discord.com/api/v10/channels/{dm_chan_id}/messages",
                headers=hdr,
                data={"content": msg},
                files={"file": ("latest_screen.png", f, "image/png")},
                timeout=15,
            )
    else:
        r = requests.post(
            f"https://discord.com/api/v10/channels/{dm_chan_id}/messages",
            headers=hdr,
            json={"content": msg},
            timeout=10,
        )
    r.raise_for_status()
    print(f"Sent Discord DM to {USER_ID} (channel {dm_chan_id}, msg {r.json().get('id')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
