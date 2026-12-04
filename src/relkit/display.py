"""Formatting for humans. Times are stored in UTC and only converted here."""

from __future__ import annotations

from datetime import datetime, tzinfo


def fmt_time(value: datetime | None, tz: tzinfo | None = None) -> str:
    """Show a UTC datetime in `tz` (default: this machine's local time zone)."""
    if value is None:
        return "never"
    local = value.astimezone(tz)
    name = local.tzname() or ""
    if not name or len(name) > 5:  # Windows gives long names like "Pacific Standard Time"
        offset = local.strftime("%z")  # e.g. -0800
        name = f"UTC{offset[:3]}:{offset[3:]}" if offset else ""
    return f"{local:%Y-%m-%d %H:%M} {name}".strip()


def table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        widths = [max(w, len(cell)) for w, cell in zip(widths, row, strict=True)]

    def line(cells: list[str]) -> str:
        return "  ".join(c.ljust(w) for c, w in zip(cells, widths, strict=True)).rstrip()

    out = [line(headers), line(["-" * w for w in widths])]
    out.extend(line(r) for r in rows)
    return "\n".join(out)
