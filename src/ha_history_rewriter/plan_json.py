"""A RewritePlan as JSON, to send it from the process that made it to the one that applies it."""

import json
from datetime import datetime

from .rewrite import ReplayedStates, RewritePlan, StatisticPlan


def plan_to_json(plan: RewritePlan) -> str:
    """Without the backtest."""
    replayed = plan.replayed_states
    return json.dumps({
        "statistics": [
            vars(statistic) | {
                "period_start": statistic.period_start.isoformat(),
                "period_end": statistic.period_end.isoformat(),
                "rows": _to_text_keys(statistic.rows),
                "existing_rows": _to_text_keys(statistic.existing_rows),
                "row_before": statistic.row_before
                and statistic.row_before | {"hour": statistic.row_before["hour"].isoformat()},
            }
            for statistic in plan.statistics
        ],
        "replayed_states": replayed and {
            "timeline": [(at.isoformat(), value) for at, value in replayed.timeline],
            "five_minute_rows": _to_text_keys(replayed.five_minute_rows),
            "end": replayed.end.isoformat(),
        },
        "to_now": plan.to_now,
        "template_sha256": plan.template_sha256,
        "refusals": plan.refusals,
    })


def plan_from_json(text: str) -> RewritePlan:
    saved = json.loads(text)
    replayed = saved["replayed_states"]
    return RewritePlan(**saved | {
        "statistics": [
            StatisticPlan(**statistic | {
                "period_start": datetime.fromisoformat(statistic["period_start"]),
                "period_end": datetime.fromisoformat(statistic["period_end"]),
                "rows": _from_text_keys(statistic["rows"]),
                "existing_rows": _from_text_keys(statistic["existing_rows"]),
                "row_before": statistic["row_before"]
                and statistic["row_before"] | {"hour": datetime.fromisoformat(statistic["row_before"]["hour"])},
            })
            for statistic in saved["statistics"]
        ],
        "replayed_states": replayed and ReplayedStates(
            timeline=[(datetime.fromisoformat(at), value) for at, value in replayed["timeline"]],
            five_minute_rows=_from_text_keys(replayed["five_minute_rows"]),
            end=datetime.fromisoformat(replayed["end"]),
        ),
    })


def _to_text_keys(rows: dict[datetime, dict]) -> dict[str, dict]:
    return {start.isoformat(): row for start, row in rows.items()}


def _from_text_keys(rows: dict[str, dict]) -> dict[datetime, dict]:
    return {datetime.fromisoformat(start): row for start, row in rows.items()}
