"""Optional loopback test. Requires amqtt, pytest-asyncio, mosquitto and evcc on PATH."""

import asyncio
import json
from datetime import timedelta
from pathlib import Path

from amqtt.client import MQTTClient

from chargeutils.energy import (
    ExternalManager,
    Message,
    Source,
    Supply,
    evcc,
    negotiate,
    telemetry,
)
from chargeutils.simulator import Simulator, utcnow


def test_evcc(tmp_path: Path, unused_tcp_port: int) -> None:
    asyncio.run(exchange(tmp_path, unused_tcp_port))


async def exchange(directory: Path, port: int) -> None:
    address = f"127.0.0.1:{port}"
    broker = await asyncio.create_subprocess_exec(
        "mosquitto", "-p", str(port), cwd=directory
    )
    client = MQTTClient()
    try:
        await asyncio.sleep(0.1)
        await client.connect("mqtt://" + address)
        await client.subscribe([("lab/1/set/#", 0)])
        sim = Simulator()

        async def report() -> None:
            for field, value in telemetry(
                Source.EVCC, await sim.snapshot(sim.target)
            ).items():
                payload = value if isinstance(value, str) else json.dumps(value)
                await client.publish(
                    f"lab/1/{field}", payload.encode(), qos=1, retain=True
                )

        await report()
        config = directory / "evcc.yaml"
        config.write_text(f"""mqtt:
  broker: {address}
chargers:
  - name: outlet
    type: custom
    status: {{source: mqtt, topic: lab/1/status}}
    enabled: {{source: mqtt, topic: lab/1/enabled}}
    power: {{source: mqtt, topic: lab/1/power}}
    enable: {{source: mqtt, topic: lab/1/set/enable}}
    maxcurrent: {{source: mqtt, topic: lab/1/set/maxcurrent}}
""")

        async def launch(*options: str) -> asyncio.subprocess.Process:
            return await asyncio.create_subprocess_exec(
                "evcc",
                "charger",
                "outlet",
                "--config",
                str(config),
                "--database",
                str(directory / "test.db"),
                "--ignore-db",
                *options,
                cwd=directory,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )

        async def receive() -> Message:
            event = await client.deliver_message(timeout_duration=8)
            assert event is not None
            return Message(
                event.topic, event.data.decode(), utcnow(), bool(event.retain)
            )

        # Wait for both MQTT deliveries before allowing the publisher to exit.
        sender = await launch("--current", "10", "--enable", "--heartbeat")
        try:
            messages = [await receive(), await receive()]
            by_topic = {m.topic: m for m in messages}
            maximum = by_topic["lab/1/set/maxcurrent"]
            enable = by_topic["lab/1/set/enable"]
        finally:
            if sender.returncode is None:
                sender.terminate()
            await sender.communicate()
        now = utcnow()
        ceiling = evcc(
            enable,
            maximum,
            Supply(3, 230),
            prefix="lab/1/set",
            now=now,
            max_age=timedelta(seconds=30),
        )
        manager = ExternalManager(
            ceiling, sim.context, revision=1, expires_at=now + timedelta(seconds=10)
        )
        await negotiate(sim, sim.target, manager, now=now)
        assert [c.watts for c in sim.sent] == [6900]
        await report()
        reader = await launch()
        try:
            raw, _ = await asyncio.wait_for(reader.communicate(), timeout=15)
        finally:
            if reader.returncode is None:
                reader.kill()
                await reader.wait()
        output = raw.decode()
        assert reader.returncode == 0, output
        normalized = " ".join(output.split())
        assert "Power: 6900W" in normalized, output
        assert "Charge status: C" in normalized, output
        assert "Enabled: true" in normalized, output
    finally:
        await client.disconnect()
        if broker.returncode is None:
            broker.terminate()
            await broker.wait()
