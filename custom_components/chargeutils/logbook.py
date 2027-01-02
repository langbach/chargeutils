"""Describe completed requests for the Home Assistant activity feed."""

from homeassistant.core import callback

from . import DOMAIN, EVENT_REQUEST

_RESULTS = {
    "accepted": ("Accepted", "Accepteret"),
    "rejected": ("Rejected", "Afvist"),
    "not_sent": ("Not sent", "Ikke sendt"),
    "unknown": ("Unknown", "Ukendt"),
    "confirmed": ("Confirmed", "Bekræftet"),
    "not_confirmed": ("Unconfirmed", "Ikke bekræftet"),
    "pending": ("Pending", "Afventer"),
    "context_changed": ("Context changed", "Kontekst ændret"),
}


@callback
def async_describe_events(hass, async_describe_event):
    @callback
    def describe(event):
        data = event.data or {}
        danish = hass.config.language == "da"
        label = "Anmodning" if danish else "Request"
        result = data.get("verdict") or data.get("outcome")
        if not isinstance(result, str):
            result = "unknown"
        text = _RESULTS.get(result, _RESULTS["unknown"])[int(danish)]
        trace_id = data.get("trace_id")
        if isinstance(trace_id, str) and trace_id:
            label = f"{label} {trace_id}"
        return {
            "name": "Chargeutils",
            "message": f"{label} · {text}",
        }

    async_describe_event(DOMAIN, EVENT_REQUEST, describe)
