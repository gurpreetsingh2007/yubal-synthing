#!/usr/bin/env python3
"""Refresh Yubal's YouTube cookies from the local Firefox profile."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

HOSTNAME = "yubal.local.proqwerty.fyi"
BASE_URL = f"https://{HOSTNAME}"
HEALTH_URL = f"{BASE_URL}/api/health"
COOKIES_URL = f"{BASE_URL}/api/cookies"
MUSIC_URL = "https://music.youtube.com/"


def yubal_is_healthy() -> bool:
    request = urllib.request.Request(HEALTH_URL, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.loads(response.read(4096))
        return payload.get("status") == "healthy"
    except (AttributeError, OSError, TypeError, ValueError, urllib.error.URLError):
        return False


def is_youtube_domain(domain: str) -> bool:
    domain = domain.removeprefix("#HttpOnly_").lstrip(".").lower()
    return domain == "youtube.com" or domain.endswith(".youtube.com")


def youtube_cookie_lines(cookie_file: Path) -> list[str]:
    lines = cookie_file.read_text(encoding="utf-8").splitlines()
    comments = [
        line
        for line in lines
        if line.startswith("#")
        and not line.startswith("#HttpOnly_")
        and line != "# Netscape HTTP Cookie File"
    ]
    cookie_rows = [
        line
        for line in lines
        if line
        and (not line.startswith("#") or line.startswith("#HttpOnly_"))
        and len(line.split("\t")) >= 7
        and is_youtube_domain(line.split("\t", 1)[0])
    ]
    if not cookie_rows:
        return []
    return ["# Netscape HTTP Cookie File", *comments, *cookie_rows]


def main() -> int:
    firefox = shutil.which("firefox")
    yt_dlp = shutil.which("yt-dlp")
    if not firefox:
        print("Firefox was not found on PATH.", file=sys.stderr)
        return 1
    if not yt_dlp:
        print("yt-dlp was not found on PATH. Install yt-dlp and retry.", file=sys.stderr)
        return 1

    if not yubal_is_healthy():
        print(f"Yubal at {HOSTNAME} is not healthy yet. Start it and retry.", file=sys.stderr)
        return 1

    try:
        subprocess.Popen(
            [firefox, "--new-window", MUSIC_URL],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        print("Could not open Firefox.", file=sys.stderr)
        return 1

    print("Sign in to YouTube Music if needed, then close Firefox completely.")
    try:
        input("Press Enter here to continue, or Ctrl+C to cancel. ")
    except (EOFError, KeyboardInterrupt):
        print("Cancelled.")
        return 130

    with tempfile.TemporaryDirectory(prefix="yubal-cookies-") as temp_dir:
        cookie_file = Path(temp_dir) / "firefox-cookies.txt"
        result = subprocess.run(
            [
                yt_dlp,
                "--cookies-from-browser",
                "firefox",
                "--cookies",
                str(cookie_file),
                "--ignore-config",
                "--no-cache-dir",
                "--no-warnings",
                "--no-progress",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if result.returncode != 0 or not cookie_file.is_file():
            print("Firefox cookie extraction failed. Close Firefox and retry.", file=sys.stderr)
            return 1

        os.chmod(cookie_file, 0o600)
        cookies = youtube_cookie_lines(cookie_file)
        if not cookies:
            print("No YouTube cookies were found in the Firefox profile.", file=sys.stderr)
            return 1

        if not yubal_is_healthy():
            print(f"Yubal at {HOSTNAME} is no longer healthy. Nothing was uploaded.", file=sys.stderr)
            return 1

        try:
            confirmation = input(
                f"Type {HOSTNAME} to confirm uploading YouTube cookies to that host: "
            ).strip()
        except (EOFError, KeyboardInterrupt):
            print("Cancelled. Nothing was uploaded.")
            return 130
        if confirmation != HOSTNAME:
            print("Hostname did not match. Nothing was uploaded.", file=sys.stderr)
            return 1

        body = json.dumps({"content": "\n".join(cookies) + "\n"}).encode("utf-8")
        request = urllib.request.Request(
            COOKIES_URL,
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.loads(response.read(4096))
        except (AttributeError, OSError, TypeError, ValueError, urllib.error.URLError):
            print("Cookie upload failed. No cookie contents were written to the terminal.", file=sys.stderr)
            return 1

        if payload.get("status") != "ok":
            print("Yubal did not confirm the cookie upload.", file=sys.stderr)
            return 1

    print("YouTube cookies refreshed in Yubal.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
