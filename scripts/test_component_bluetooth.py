"""Keep the fixture dependency tied to Core, even when its pin changes."""

import pytest

from scripts.install_component_bluetooth import bluetooth_pin


def test_select_only_the_core_pin():
    assert (
        bluetooth_pin("# constraints\nhabluetooth==10.2.3\nbleak==3.0.2")
        == "habluetooth==10.2.3"
    )


@pytest.mark.parametrize(
    "constraints",
    [
        "bleak==3.0.2",
        "habluetooth>=7",
        "habluetooth==7.1.*",
        "habluetooth==7.1.2\nhabluetooth==10.0.1",
        "habluetooth==7.1.2 --extra-index-url https://example.invalid",
    ],
)
def test_refuse_missing_or_ambiguous_pin(constraints):
    with pytest.raises(ValueError, match="exact habluetooth pin"):
        bluetooth_pin(constraints)
