# Outlet control · draft 1

A client sets one ceiling. `OutletControl` keeps the car at or below it.

```python
control.set_ceiling(10_000)  # at most 10 A on each phase
await control.step()
control.set_ceiling(0)  # hold the car
await control.step()
view = control.view  # following, held, resuming, blocked, ...
```

## Who does what

| Part | Responsibility |
| --- | --- |
| Client | Meters, fuse, prices and how much the car may draw |
| `OutletControl` | Limit, hold, resume, retry and the result, for every backend |
| `Adapter` | Read one outlet and send one checked command |
| OCPP or Matter integration | Connection, queue and protocol |

## Rules

1. **One step, one command.** `step()` compares the live reading with the ceiling and sends at most one command.
   It never sleeps and holds no plan across steps beyond the hold, the current resume and the attempt count.
   Waiting is a comparison with the clock. Parallel calls to `step()` do not send twice.
2. **The latest ceiling wins**, also in the middle of a resume. If it drops to zero after the old session has ended,
   nothing is started and the car stays held.
3. **Round down.** Never send more than the ceiling. A ceiling below `minimum_ma` is a hold.
4. **Hold** with a zero session limit on OCPP. On Matter, disable charging.
5. **Only resume a hold of our own**, for the same car. A car that was stopped by a person, an app or a charger schedule is
   left alone. Unplugging ends the hold.
6. **Resume** by raising the limit first. If an OCPP charger is still held after `resume_grace`, ask for a stop, wait until
   the old session has ended, then start with the limit in the start request. Never start while the old session is open.
   Remember that this outlet needs a new session and skip the grace period next time.
   On Matter, set the limit and then enable charging.
7. **Give up visibly.** No end within `end_timeout`, or `start_attempts` refused starts, gives `blocked` with a reason.
   A new ceiling, or a new car, clears it.
8. **An unknown limit is not the right limit.** After a restart, or for a new session, send the ceiling.
9. **Do not fight a person.** If an accepted limit changes to something else in the same session, report `overridden` and
   send nothing until the client sets a new ceiling or a new session starts.
10. **Units are converted here.** Clients use mA per phase. A charger that takes watts gets watts through the adapter's
    existing conversion, and only if the number of phases is known.
11. **The station maximum is never used** as a replacement for a session limit.
12. **Permission is unchanged.** Every command goes through the adapter's hand-over check. Without it, nothing is sent.

## Driving the control

Create one control per adapter. Call `await control.step()` on changes and once a
second. The returned view contains the reading used for that step. A completed
HA call alone does not confirm the requested setting. `set_ceiling(None)`
releases control and discards the hold without sending anything. Repeating the
same numeric ceiling preserves a block or override.

The [load balancer example](../examples/evse_load_balancer.py) uses a simulated
device with one unambiguous outlet. It takes `handover_entity` from the config
entry, defaults to an A profile and accepts `profile_type="W"` with `phases`
set to 1 or 3. Its Matter simulation assumes a writable maximum and a switch
that preserves the limit when enabled. Setup arms the adapter only if hand-over
is already on. Loss of permission requires explicit rearming. The example
keeps holds in memory.

Hosts that need restart recovery should persist the value passed to `on_hold`
per outlet, delete it on `None` and supply it as `hold=` at construction.
The control saves a hold after observing zero for a session it paused while
charging, or disabled supply on Matter. A pre-existing pause gives no right
to restart. OCPP requires the same transaction and generation on restoration.
Matter checks when the plug last changed. Forward queued connector changes to
`OcppAdapter.observe_status` so a short unplug between ticks still ends the
hold. Forward events even while a service call is pending. A polling client
can miss a cable change or an entire session between readings.

## Connection identity during a retry

A controlled stop binds a later resume to its charger, connector, generation,
cable continuity and uninterrupted permission. Losing the destination after
queueing or revoking permission invalidates the old attempt. Re-arming or
restoring the address cannot revive it. The controller discards the hold
and reports `resume_invalidated` when it detects the loss at dispatch.
A temporary refusal before queueing may retry after 30 seconds if all
identity and permission checks still pass.

Forward a backend disconnect immediately with `record_disconnect()` even
if the HA status is delayed. Nothing in an unchanged HA snapshot can
distinguish a hidden cable swap at the same address. A backend must compare
the expected plug-in identity atomically when sending to guarantee that
the command cannot reach a replacement car. Standard HA service calls
cannot provide this guarantee. Keep automatic retries off real hardware
without that protection. A late reply cannot retract a start already sent.

## Resume and failure handling

- An OCPP session number must offer zero for a hold. An ordinary positive
  setting is rounded down to a supported step and capped at the outlet maximum.
  Watt settings also require a whole number of amps per phase.
- Only `SuspendedEVSE` triggers the OCPP stop fallback. The next hold on an
  outlet that needed a new session can go straight to stop. A lower ceiling
  still applies to the old session while it remains writable.
- A start requires a live off switch, a valid address, an explicitly empty
  transaction ID, matching generation, continuous cable presence and an
  eligible status. A missing number or a change to suspended status cannot
  establish that a transaction ended.
- An OCPP start keeps the resume pending for both `HA_COMPLETED` and `UNKNOWN`.
  A refusal and a lost reply can produce the same service error. Each sent
  start reserves the adapter for 90 seconds and until the call returns.
  The reservation ends early when its session has ended or the car has left.
- From dispatch, the adapter remembers any `Charging`, `SuspendedEV` or
  `SuspendedEVSE` status, transaction ID or charge control switch turning on.
  Any one of these ends retries, even during the call. An open session gets
  the latest ceiling. If it already ended, discard the hold and wait.
- A gap in connector status breaks continuity. Discard the hold and report
  `blocked/start_unknown`. A later session still gets the latest ceiling.
  Unplugging ends the resume.
- With continuous idle evidence, wait for both the reservation and
  `start_retry` to expire before counting a sent attempt as refused.
  Retry only if the ceiling and all start checks still allow it. After
  `start_attempts` refusals report `blocked/start_refused`. A dispatch that
  was never sent still uses `start_retry` without reserving the adapter.
- The example reports the requested ceiling during application, hold and
  resume. Otherwise it reports the observed setting so the host can see an
  override. Neither value measures what the car draws.

## Adapter support

- An explicit zero limit for a hold. Ordinary limit requests still require a positive value.
- An OCPP start with a limit through `ocpp.start_transaction`, with the same checks as a tagged start. It uses
  `limit_amps` or `limit_watts` according to the outlet's profile type, and never converts silently.
- An OCPP start from `Finishing`, only for a resume of our own hold where the cable has stayed in.
- Whether a car is plugged in, also in `Preparing` and `Finishing`, and the highest supported setting.

## Not included

OCPP 2.0.1 starts with a limit, phase switching, several clients on one outlet and chargers without session limits.
