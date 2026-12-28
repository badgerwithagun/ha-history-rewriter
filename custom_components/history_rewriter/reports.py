"""Backtest charts, kept in memory and opened through a signed link, as a browser tab sends no access token."""

from datetime import timedelta
from uuid import uuid4

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.network import NoURLAvailableError, get_url

LINK_EXPIRES_AFTER = timedelta(hours=24)
REPORTS_KEPT = 10


class Reports:
    def __init__(self):
        self._reports: dict[str, str] = {}

    @callback
    def async_add(self, hass: HomeAssistant, report: str) -> str:
        """The report's link."""
        report_id = uuid4().hex
        self._reports[report_id] = report
        for oldest in list(self._reports)[:-REPORTS_KEPT]:
            del self._reports[oldest]
        path = async_sign_path(hass, ReportView.url.format(report_id=report_id), LINK_EXPIRES_AFTER)
        return f"{_base_url(hass)}{path}"

    def get(self, report_id: str) -> str | None:
        return self._reports.get(report_id)


class ReportView(HomeAssistantView):
    url = "/api/history_rewriter/report/{report_id}"
    name = "api:history_rewriter:report"

    def __init__(self, reports: Reports):
        self._reports = reports

    async def get(self, request: web.Request, report_id: str) -> web.Response:
        if (report := self._reports.get(report_id)) is None:
            raise web.HTTPNotFound(text="This chart is no longer kept: run the backtest again")
        return web.Response(
            text=report, content_type="text/html",
            headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"},
        )


def _base_url(hass: HomeAssistant) -> str:
    """The address the action was called from if it's known, else the configured one."""
    for current_request in (True, False):
        try:
            return get_url(hass, require_current_request=current_request, prefer_external=True)
        except NoURLAvailableError:
            pass
    return ""
