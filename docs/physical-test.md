# Physical test of manual control

Status: **protocol only. Nothing here has been run on hardware.** The library
and custom component can write only after explicit per-outlet opt-in and live
hand-over. Read the whole protocol and decide your own limits before you start.

## What the offline work already shows

- **Two-stage per-outlet opt-in + hand-over guard.** Both `allow_manual=True`
  and a configured hand-over entity (`manual_guard`) are required. In the HA
  custom component, every outlet is strictly read-only after install, reload
  and HA restart: enabling manual control in Options exposes a runtime-only
  per-outlet `Manual control` switch (always starts `off`, never restored)
  alongside explicit Start/Stop buttons, limit request controls and a
  `Last request` sensor (`Last manual request` in 0.2.0-beta.1).
  The hand-over entity must be exactly `on`. If it is missing, `off`,
  `unavailable` or `unknown`, Chargeutils makes no service calls. The
  check runs again under the per-adapter lock, so disarming or withdrawing
  hand-over while a request waits stops the second request. Dispatch checks
  the live guard again after the synchronous `on_send` callback.
- **Legacy watt number path (`W = A × phases × 230`).** On a W-only charger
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
  `source_timestamp` or `measured_at`). Re-reading the same old value or stale timestamp cannot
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
- **Synthetic sources only.** Tests use fake Home Assistant objects, the built
  component ZIP, the simulator and real Home Assistant Core with synthetic
  entities. The `lbbrhzn/ocpp` integration itself and physical hardware have
  not been run.

## Conditions before the test

1. **One writer.** No other controller may write to the charger during the
   test. Stop the one that normally does, or make it obey the hand-over
   entity. Afterwards, check in the HA history that it sent no limit or switch
   call during the window.
2. **Quiet installation.** No other large load is running or about to start.
   The vehicle is connected, and somebody who can stop the charger by hand
   stays beside it.
3. **Backup.** A fresh HA backup, and a note of the charger profile and the
   session limit before the test.
4. **Mapping and session target.** Know which unit your charger accepts. If it
   accepts power limits in **W only**, never send it a value in **A**. Never
   use the station maximum (`number.ocpp.<id>.maximum_current`,
   `ChargePointMaxProfile`, `TxDefaultProfile`) as a session limit. The legacy watt
   path needs a session-scoped W `number` entity
   (`number.ocpp.<id>.session_power_limit`, `unit_of_measurement: W`,
   `transaction_id`, `charger_generation`, `confirmed_power`,
   `charging_profile_purpose: TxProfile`). `lbbrhzn/ocpp` 0.15.0 only exposes
   `session_current_limit` in A. On a W-only charger, **do not test limits**
   with that release. Keep `profile_type="W"` so the A path stays blocked.
5. **Known phase count and profile type.** Set the fixed phase count (`1` or
   `3`) and the profile type in the outlet's Options before arming `Manual
   control` for the legacy watt number. The separate [native session action](home-assistant.md#native-ocpp-session-watts) requires W and local watt bounds, with no phase conversion. The number-based test below covers the legacy route only.
6. **Limits of the installation.** Write down the highest current each phase
   may carry, from the installation and its protective devices. Decide how you
   will measure it. Chargeutils does not measure or protect the phases.

## Steps

**Any 10 A / 6,900 W figure below is an arithmetic example only
(`10 A × 3 phases × 230 V = 6,900 W`), not a recommended value.** Choose the
ceiling for your installation before starting.

| # | Step | Expected | Stop if |
| --- | --- | --- | --- |
| 1 | Hand-over off (or `Manual control` switch off). Request a W ceiling (e.g. arithmetic example `6,900 W`). | The action fails with `Request not sent` (`not_sent`), zero service calls in the HA log. | Any call is sent. |
| 2 | Hand-over on, `Manual control` on, W-only profile, session running. Attempt an A request (if tested via Python) or inspect UI. | A request refused (`not_sent`); no A write entity in UI. | Any value in A is sent. |
| 3 | Hand-over on, `Manual control` on, session running, verified W session entity. Request your chosen W ceiling (e.g. arithmetic example `7,000 W` → floors to `6,900 W` on 3 phases). | `ha_reply=ha_completed`, `protocol_acceptance=not_observed`. Verdict `confirmed` within 90 s if the entity supplies a fresh `source_timestamp` or `measured_at` with `confirmed_power`. Without that timestamp, expect `unknown` and check the limit on the charger. | `not_confirmed`, `context_changed`, or sent W > requested ceiling. |
| 4 | Compare fresh measured power (with source time) over two minutes against the sent W limit. | `power_evidence=within_limit` and within your tolerance. | `power_evidence=above_limit`, or any phase above the limit you wrote down. Restore the previous limit at once. |
| 5 | Stop, then start. | Verify the stop independently on the charger. Without an explicit end event, expect `unknown` or `context_changed`. Start binds the new session ID unambiguously (`bound_session_id` populated) and reports `confirmed` (a new session may take 45–90 s). | A pause alone confirms a stop, or an old transaction confirms a start. |
| 6 | Withdraw hand-over (or turn `Manual control` off) while a request waits. | The waiting request is refused (`not_sent`). | A call is sent after withdrawal. |
| 7 | Unplug and replug between request and readback. | `context_changed`. | `confirmed` from the old session. |
| 8 | Reload the Chargeutils entry or restart HA while hand-over is still on. | `Manual control` switch resets to `off`; every outlet is read-only again (`not_sent`, zero calls). | Any write succeeds after reload/restart without re-arming. |

Record for each step: request time, `ha_reply`, `protocol_acceptance`,
`offered_limit_w`, `measured_power_w`, `power_evidence`, `bound_session_id`,
`verdict`, and raw HA history.

## Restore

Turn `Manual control` off and set the hand-over entity to `off`. Restore the
previous session limit and your normal controller. Check that the controller
writes again and that its own protections are active.
