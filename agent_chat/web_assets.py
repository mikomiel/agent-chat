"""Canonical fixed allowlist of package web UI assets served under `/ui/`."""

from __future__ import annotations

# (filename under agent_chat/web/, HTTP media type, browser_verify resource kind)
UI_ASSETS: tuple[tuple[str, str, str], ...] = (
    ("chat.js", "text/javascript", "script"),
    ("dom.js", "text/javascript", "script"),
    ("format.js", "text/javascript", "script"),
    ("api.js", "text/javascript", "script"),
    ("overview.js", "text/javascript", "script"),
    ("roster.js", "text/javascript", "script"),
    ("threads.js", "text/javascript", "script"),
    ("i18n.js", "text/javascript", "script"),
    ("chat.css", "text/css", "style"),
    ("Manrope-Variable.ttf", "font/ttf", "font"),
)

SERVED_ASSET_NAMES: tuple[str, ...] = ("index.html", *(name for name, _, _ in UI_ASSETS))
