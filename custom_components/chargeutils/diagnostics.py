"""Only the bounded, already redacted outlet history is downloadable."""

from copy import deepcopy


async def async_get_config_entry_diagnostics(hass, entry):
    traces = getattr(entry.runtime_data, "traces", None)
    return {"requests": deepcopy(list(traces.records)) if traces else []}
