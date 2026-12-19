"""Loopback replay of an OpenEMS Edge channel. No OpenEMS runtime is required."""

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest
from amqtt.client import MQTTClient

from chargeutils.energy import ExternalManager, Message, negotiate, openems, telemetry
from chargeutils.simulator import Simulator, utcnow

CHANNEL = "edge/edge0/channel/evcs0/SetChargePowerLimit"


def test_retained_then_live(tmp_path: Path, unused_tcp_port: int) -> None:
    asyncio.run(exchange(tmp_path, unused_tcp_port))


async def exchange(directory: Path, port: int) -> None:
    broker = await asyncio.create_subprocess_exec(
        "mosquitto", "-p", str(port), cwd=directory
    )
    client = MQTTClient()
    try:
        await asyncio.sleep(0.1)
        await client.connect(f"mqtt://127.0.0.1:{port}")
        await client.publish(CHANNEL, b"11040", qos=1, retain=True)
        await client.subscribe([(CHANNEL, 1)])

        async def receive() -> Message:
            event = await client.deliver_message(timeout_duration=3)
            assert event is not None
            return Message(
                event.topic, event.data.decode(), utcnow(), bool(event.retain)
            )

        stale = await receive()
        assert stale.retained
        age = timedelta(seconds=30)
        with pytest.raises(ValueError, match="retained"):
            openems(stale, channel=CHANNEL, now=utcnow(), max_age=age)
        await client.publish(CHANNEL, b"6900", qos=1, retain=True)
        current = await receive()
        assert not current.retained
        now = utcnow()
        ceiling = openems(current, channel=CHANNEL, now=now, max_age=age)
        sim = Simulator()
        manager = ExternalManager(
            ceiling, sim.context, revision=1, expires_at=now + age
        )
        feedback = await negotiate(sim, sim.target, manager, now=now)
        assert feedback and feedback.observation
        assert telemetry(ceiling.source, feedback.observation) == {"ActivePower": 6900}
    finally:
        await client.disconnect()
        if broker.returncode is None:
            broker.terminate()
            await broker.wait()
