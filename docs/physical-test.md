# Physical test of manual control · phase 6b

Status: **protocol only. Nothing here has been run on hardware.** The library
and custom component can write only after explicit per-outlet opt-in and live
hand-over. The owner decided on 19 December 2026 that chargeutils must not
write to the house charger for now and that the physical test runs the
following week.

## What the offline work already shows

- **Two-stage per-outlet opt-in + hand-over guard.** Both `allow_manual=True`
  and a configured hand-over entity (`manual_guard`) are required. In the HA
  custom component, every outlet is strictly read-only after install, reload
  and HA restart: enabling manual control in Options exposes a runtime-only
  per-outlet `Manual control` switch (always starts `off`, never restored)
  alongside explicit Start/Stop buttons, limit request controls and a
  `Last manual request` sensor. The hand-over entity must be exactly `on`;
  missing, `off`, `unavailable` and `unknown` all give zero service calls. The
  check runs again under the per-adapter lock, so disarming or withdrawing
  hand-over while a request waits stops the second request. Dispatch checks
  the live guard again after the synchronous `on_send` callback.
- **Explicit Watt path (`W = A × phases × 230`).** On a W-only charger
  (`profile_type="W"`), `request_current` is refused (zero service calls; a
  value in A is never sent) and the component omits the current-limit write
  entity. A selected watt source that disappears from the registry still
  blocks amp writes after reload. `request_power` / `request_power_for_amps` floors to whole-amp steps
  in W that never exceed the requested ceiling, requires a session-scoped W
  entity (`TxProfile` with `transaction_id` and `charger_generation`, never
  station maximum `ChargePointMaxProfile` or `TxDefaultProfile`), and refuses
  whenever phase count (`1` or `3`) or profile type (`W`) is unknown.
- **Separated evidence of effect.** `chargeutils.verify.assess` and `judge`
  keep four facts apart: HA reply (`Handoff`), protocol acceptance
  (`ProtocolStatus`, always `not_observed` for plain HA service calls), offered
  limit (`offered_limit_ma` / `offered_limit_w`), and measured power
  (`measured_power_w` / `power_evidence`, requiring a post-send
  `source_timestamp`). Re-reading the same old value or stale timestamp cannot
  confirm a request. A bare HA snapshot cannot confirm status or current.
  Use `sample_from_reading(adapter.read(), for_action=True)` for Start/Stop
  and omit `for_action` for limits. Once the adapter sees a future timestamp,
  that channel needs a newer, non-future report. Timeout (`Handoff.UNKNOWN` / `ProtocolStatus.UNKNOWN`)
  stays `unknown`. Reconnects and reused transaction IDs yield
  `context_changed`. A legitimate session created by `Action.START` from an
  idle context (`session_id=None`) is unambiguously bound to the start (same
  outlet, no disconnect, no generation change, non-reused transaction ID,
  single new session inside the deadline) before confirming. OCPP status and
  transaction events may arrive in either order. Charging without a transaction
  stays pending and expires as `unknown`.
- **Offline tests only.** Tests use fake Home Assistant objects, the built
  component ZIP and the simulator. Real Home Assistant Core, the installed
  `lbbrhzn/ocpp` integration and physical hardware have not been run here.

## Conditions before the test

1. **One writer (owner decision, not in phase 6a scope).** The house
   controller (`ev_charger_shell.py` and its write discipline) must not write
   to the charger during the test. Today it does not read a hand-over entity.
   Before the test, the owner either stops it for the window or adds the
   hand-over rule to it, then shows in HA history that no `set_charge_rate`
   or switch call came from it during the window.
2. **Quiet house.** The deploy gate reports nothing charging, no appliance
   running and no planned window within 10 minutes. The vehicle is connected
   and the owner is present.
3. **Backup.** A fresh HA backup, and a note of the charger profile and the
   session limit before the test.
4. **Mapping and W-only session target.** The house charger accepts power
   limits in **W only**; a value in **A** must not be sent to it, and the
   station maximum (`number.ocpp.<id>.maximum_current`,
   `ChargePointMaxProfile`, `TxDefaultProfile`) must never be used as a
   session limit. On the installed `lbbrhzn/ocpp 0.15.0`, verify BEFORE any
   physical regulation whether a session-scoped W `number` entity
   (`number.ocpp.<id>.session_power_limit`, `unit_of_measurement: W`,
   `transaction_id`, `charger_generation`, `confirmed_power`,
   `charging_profile_purpose: TxProfile`) exists. If the installed integration
   only exposes `session_current_limit` (in A), **do not run physical
   regulation** — keep `profile_type="W"` so the A path stays blocked until a
   verified session W target is available.
5. **Known phase count and profile type.** Confirm the fixed phase count
   (`1` or `3`) and `profile_type="W"` in the outlet's Options before arming
   `Manual control`. Leaving either as `unknown` intentionally blocks all W
   regulation.

## Steps

Run each step only with the owner present. **Any 10 A / 6,900 W figure below
is an arithmetic example only (`10 A × 3 phases × 230 V = 6,900 W`), NOT
permission to send that value.** The owner chooses the concrete ceiling
before starting.

| # | Step | Expected | Stop if |
| --- | --- | --- | --- |
| 1 | Hand-over off (or `Manual control` switch off). Request a W ceiling (e.g. arithmetic example `6,900 W`). | Refused (`not_sent`), zero service calls in the HA log. | Any call is sent. |
| 2 | Hand-over on, `Manual control` on, W-only profile, session running. Attempt an A request (if tested via Python) or inspect UI. | A request refused (`not_sent`); no A write entity in UI. | Any value in A is sent. |
| 3 | Hand-over on, `Manual control` on, session running, verified W session entity. Request owner-chosen W ceiling (e.g. arithmetic example `7,000 W` → floors to `6,900 W` on 3 phases). | `ha_reply=ha_completed`, `protocol_acceptance=not_observed`. Verdict `confirmed` within 90 s on fresh `confirmed_power` (not a stale re-read). | `not_confirmed`, `context_changed`, or sent W > requested ceiling. |
| 4 | Compare fresh measured power (with source time) over two minutes against the sent W limit. | `power_evidence=within_limit` and within the owner's tolerance. | `power_evidence=above_limit` or > 25 A on any phase. Restore the previous limit at once. |
| 5 | Stop, then start. | Verify the stop independently on the charger. Without an explicit end event, expect `unknown` or `context_changed`. Start binds the new session ID unambiguously (`bound_session_id` populated) and reports `confirmed` (a new session may take 45–90 s). | A pause alone confirms a stop, or an old transaction confirms a start. |
| 6 | Withdraw hand-over (or turn `Manual control` off) while a request waits. | The waiting request is refused (`not_sent`). | A call is sent after withdrawal. |
| 7 | Unplug and replug between request and readback. | `context_changed`. | `confirmed` from the old session. |
| 8 | Reload the Chargeutils entry or restart HA while hand-over is still on. | `Manual control` switch resets to `off`; every outlet is read-only again (`not_sent`, zero calls). | Any write succeeds after reload/restart without re-arming. |

Record for each step: request time, `ha_reply`, `protocol_acceptance`,
`offered_limit_w`, `measured_power_w`, `power_evidence`, `bound_session_id`,
`verdict`, and raw HA history.

## Restore

Turn `Manual control` off and set the hand-over entity to `off`. Restore the
previous session limit and the house controller. Check that the house
controller writes again and that the phase relief limits (plan 23 A, regulate
down at 25 A) are active.

## Open before phase 6b

- Verify on the live HA host whether `lbbrhzn/ocpp 0.15.0` exposes a session
  W number entity or requires a future `TxProfile`-in-W adapter path (not
  guessed offline without the installed service schema).
- Run `integration_tests/component.py`, `integration_tests/ha_core.py` and
  `integration_tests/restart.py` in a Python 3.14 Home Assistant test
  environment.
- Owner decision on pausing or gating `ev_charger_shell.py` during the test
  window.
