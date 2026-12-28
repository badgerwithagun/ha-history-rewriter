"""A self-contained HTML report of a backtest: a line chart of old vs new, and the summary."""

import html
from datetime import datetime

WIDTH = 960
HEIGHT = 360
MARGIN = 48


def html_report(comparison: list[dict], summary: dict, field: str) -> str:
    """field is the column charted: mean for measurements, state for sums."""
    title = html.escape(f"Backtest of {summary['statistic_id']}")
    summary_rows = "\n".join(
        f"<tr><th>{html.escape(name.replace('_', ' ').capitalize())}</th>\n<td>{html.escape(_format(value))}</td></tr>"
        for name, value in summary.items()
        if name not in ("input_coverage", "held_inputs", "warnings", "new_reset_hours", "setting_changes")
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  body {{ font-family: system-ui, sans-serif; margin: 2rem; color: #1f2328; }}
  .old {{ stroke: #8c959f; }}
  .new {{ stroke: #0969da; }}
  polyline {{ fill: none; stroke-width: 1.5; }}
  .axis {{ stroke: #d0d7de; }}
  text {{ font-size: 12px; fill: #57606a; }}
  th {{ text-align: left; padding-right: 1.5rem; font-weight: normal; color: #57606a; }}
  .warning {{ color: #9a6700; }}
  .key span {{ display: inline-block; width: 1.5rem; height: 0.2rem; vertical-align: middle; margin: 0 0.4rem 0 1rem; }}
</style>
</head>
<body>
<h1>{title}</h1>
{_warnings(summary.get("warnings", []))}<p class="key"><span style="background:#8c959f"></span>Old {html.escape(field)}<span style="background:#0969da"></span>New {html.escape(field)}</p>
{_chart(comparison, field)}
{_reset_hours(summary.get("new_reset_hours", []))}{_setting_changes(summary.get("setting_changes", []))}<table>
{summary_rows}
</table>
{_input_coverage(summary.get("input_coverage", {}))}</body>
</html>
"""


def _warnings(warnings: list[str]) -> str:
    return "".join(f'<p class="warning">{html.escape(warning)}</p>\n' for warning in warnings)


def _reset_hours(reset_hours: list[str]) -> str:
    if not reset_hours:
        return ""
    return f"<p>Hours the new sum counted a reset: {html.escape(', '.join(reset_hours))}</p>\n"


def _setting_changes(setting_changes: list[dict]) -> str:
    if not setting_changes:
        return ""
    changes = "; ".join(f"{change['entity_id']} to {change['state']} at {change['hour']}" for change in setting_changes)
    return f"<p>Settings changed: {html.escape(changes)}</p>\n"


def _input_coverage(input_coverage: dict[str, dict]) -> str:
    if not input_coverage:
        return ""
    rows = "\n".join(
        f"<tr><td>{html.escape(entity_id)}</td>\n<td>{html.escape(_format(coverage['first_hour']))}</td>\n"
        f"<td>{html.escape(_format(coverage['last_hour']))}</td>\n<td>{coverage['missing_hours']}</td></tr>"
        for entity_id, coverage in input_coverage.items()
    )
    return f"""<h2>Inputs with statistics</h2>
<table>
<tr><th>Entity</th><th>First hour</th><th>Last hour</th><th>Hours missing from the period</th></tr>
{rows}
</table>
"""


def _chart(comparison: list[dict], field: str) -> str:
    starts = [datetime.fromisoformat(row["start"]).timestamp() for row in comparison]
    values = [row[key] for row in comparison for key in (f"old_{field}", f"new_{field}") if row[key] is not None]
    if not values:
        return "<p>No values to chart.</p>"
    first, last = min(starts), max(starts)
    lowest, highest = min(values), max(values)

    def x(start):
        return MARGIN + (WIDTH - 2 * MARGIN) * ((start - first) / (last - first) if last > first else 0.5)

    def y(value):
        return HEIGHT - MARGIN - (HEIGHT - 2 * MARGIN) * ((value - lowest) / (highest - lowest) if highest > lowest else 0.5)

    def line(css_class):
        points = " ".join(
            f"{x(start):.1f},{y(row[f'{css_class}_{field}']):.1f}"
            for start, row in zip(starts, comparison)
            if row[f"{css_class}_{field}"] is not None
        )
        return f'<polyline class="{css_class}" points="{points}"/>'

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" viewBox="0 0 {WIDTH} {HEIGHT}">
<line class="axis" x1="{MARGIN}" y1="{HEIGHT - MARGIN}" x2="{WIDTH - MARGIN}" y2="{HEIGHT - MARGIN}"/>
<text x="{MARGIN}" y="{HEIGHT - MARGIN / 3:.0f}">{html.escape(comparison[0]['start'])}</text>
<text x="{WIDTH - MARGIN}" y="{HEIGHT - MARGIN / 3:.0f}" text-anchor="end">{html.escape(comparison[-1]['start'])}</text>
<text x="4" y="{MARGIN}">{_format(highest)}</text>
<text x="4" y="{HEIGHT - MARGIN}">{_format(lowest)}</text>
{line("old")}
{line("new")}
</svg>"""


def _format(value) -> str:
    if isinstance(value, float):
        return f"{value:.6g}"
    return "" if value is None else str(value)
