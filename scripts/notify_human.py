#!/usr/bin/env python3
"""Cross-platform human intervention sound + desktop notification support.

Provides rate-limited, headless-safe notifications via:
  - macOS: osascript + afplay
  - Linux: notify-send + terminal bell
  - Headless/CI: silent no-op

Usage:
    from notify_human import notify_human
    notify_human("Alert Title", "Message body", level="urgent", rate_limit_key="auth_fail")
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

_last_alert_time: dict[str, float] = {}
RATE_LIMIT_SEC = 900  # 15 minutes


def is_headless() -> bool:
    """Detect if running in headless/CI environment."""
    headless_indicators = [
        "CI" in os.environ,
        "GITHUB_ACTIONS" in os.environ,
        "GITLAB_CI" in os.environ,
        "CIRCLECI" in os.environ,
        "TRAVIS" in os.environ,
        "BUILD_ID" in os.environ,
        os.environ.get("DISPLAY", "") == "",
    ]
    return any(headless_indicators)


def play_sound_macos(level: str) -> None:
    """Play macOS alert sound via afplay."""
    sound_map = {
        "info": "Glass",
        "urgent": "Sosumi",
        "done": "Hero",
    }
    sound = sound_map.get(level, "Sosumi")
    sound_path = f"/System/Library/Sounds/{sound}.aiff"
    if Path(sound_path).exists():
        try:
            subprocess.run(
                ["afplay", sound_path],
                timeout=5,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (subprocess.TimeoutExpired, Exception):
            pass


def play_sound_linux(level: str) -> None:
    """Play Linux alert via terminal bell + optional notify-send."""
    sys.stdout.write("\a")
    sys.stdout.flush()
    level_map = {"info": "info", "urgent": "critical", "done": "normal"}
    urgency = level_map.get(level, "normal")
    try:
        subprocess.run(
            ["notify-send", "--urgency", urgency, ""],
            timeout=3,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, Exception):
        pass


def notify_human(
    title: str,
    message: str,
    level: str = "urgent",
    rate_limit_key: Optional[str] = None,
) -> None:
    """Fire a cross-platform desktop notification with optional rate limiting.

    Args:
        title: Notification title
        message: Notification body
        level: 'info', 'urgent', or 'done' (affects sound/urgency)
        rate_limit_key: Optional key for rate limiting (e.g., 'auth_fail')
                       If set, fires at most once per RATE_LIMIT_SEC
    """
    if is_headless():
        return

    if rate_limit_key:
        global _last_alert_time
        now = time.time()
        last_fire = _last_alert_time.get(rate_limit_key, 0.0)
        if (now - last_fire) < RATE_LIMIT_SEC:
            return
        _last_alert_time[rate_limit_key] = now

    system = sys.platform
    try:
        if system == "darwin":
            subprocess.run(
                [
                    "osascript",
                    "-e",
                    f'display notification "{message}" with title "{title}" sound name "{"Glass" if level == "info" else "Sosumi" if level == "urgent" else "Hero"}"',
                ],
                timeout=5,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            play_sound_macos(level)
        elif system == "linux":
            play_sound_linux(level)
    except Exception:
        pass


def notify_on_block(title: str, message: str = "", rate_limit_key: str = "block") -> None:
    """Notify when wave loop needs human intervention (blocking condition)."""
    notify_human(
        title,
        message or "Wave loop requires human intervention",
        level="urgent",
        rate_limit_key=rate_limit_key,
    )


if __name__ == "__main__":
    notify_human("Test Title", "This is a test notification", level="urgent")
