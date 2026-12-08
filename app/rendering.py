"""Small template filters: the why-now brief, dates, scores."""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Any

from markupsafe import Markup

_BOLD = re.compile(r"\*\*(.+?)\*\*")


def _inline(text: str) -> str:
    escaped = html.escape(text, quote=True)
    return _BOLD.sub(r"<strong>\1</strong>", escaped)


def brief_html(text: str | None) -> str:
    """Render the markdown-lite brief as safe HTML (all input escaped)."""
    if not text:
        return ""
    out: list[str] = []
    in_list = False
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if line.startswith("### "):
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append(f"<h4>{_inline(line[4:])}</h4>")
        elif line.startswith("- "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline(line[2:])}</li>")
        elif line.strip() == "":
            if in_list:
                out.append("</ul>")
                in_list = False
        elif line.startswith("**") and line.endswith("**"):
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append(f"<p class='brief-section'>{_inline(line)}</p>")
        else:
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append(f"<p>{_inline(line)}</p>")
    if in_list:
        out.append("</ul>")
    return Markup("\n".join(out))


def time_ago(value: Any) -> str:
    if not value:
        return "unknown"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - value
    seconds = int(delta.total_seconds())
    if seconds < 0:
        return "just now"
    if seconds < 3600:
        return f"{max(1, seconds // 60)}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    if seconds < 86400 * 30:
        return f"{seconds // 86400}d ago"
    return value.strftime("%b %d, %Y")


def money(value: float | None) -> str:
    if not value:
        return "-"
    if value >= 1e9:
        return f"${value / 1e9:.1f}B"
    if value >= 1e6:
        return f"${value / 1e6:.1f}M"
    if value >= 1e3:
        return f"${value / 1e3:.0f}K"
    return f"${value:,.0f}"


def short(text: str | None, length: int = 160) -> str:
    if not text:
        return ""
    clean = " ".join(text.split())
    return clean if len(clean) <= length else clean[: length - 1].rstrip() + "…"


def register_filters(templates) -> None:
    templates.env.filters["brief_html"] = brief_html
    templates.env.filters["time_ago"] = time_ago
    templates.env.filters["money"] = money
    templates.env.filters["short"] = short
