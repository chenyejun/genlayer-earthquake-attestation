# Deploy notes — Earthquake Attestation

> **Version note (settlement-safety revision).** This version binds
> the catalogue sources to the policy: `request_attestation` takes
> no URL from the caller, and the contract builds the USGS and EMSC
> query URLs itself from the stored coordinates, radius, threshold,
> and window, so no caller can settle against an arbitrary or
> misleading feed. Both bound catalogues must load or the round
> fails closed. Extraction scans the complete feed, so the maximum
> magnitude is never missed because it sits late in a long
> catalogue. The insurer can no longer cancel once coverage has
> started. A below-threshold reading inside 7 days after the window
> ends is only an observation and stays retryable; expiry opens 30
> days after the window ends. Deploy this version fresh and run the
> checklist below; the direct tests cover the cases a live catalogue
> cannot stage (a qualifying event beyond the 40th catalogue entry,
> one bound source failing).

## Constructor

The constructor takes **no arguments**. Deploy with the constructor
fields empty. The first policy created will be id 1.

Target network: **StudioNet** (GenLayer testnet), via
https://studio.genlayer.com/contracts. Use testnet GEN only.

## Example policy: 2024-04-03 Taiwan M7.4

A real past quake, so the attestation has a known answer. On
2024-04-02 at 23:58:11 UTC a Mw 7.4 earthquake struck 18 km SSW of
Hualien City, Taiwan. The USGS epicenter is 23.819 N, 121.562 E, at
34.8 km depth. Use a small policy so every step is cheap to verify.
Amounts are whole GEN for `payout_gen`; the contract converts to atto
GEN (1 GEN = 10^18) and the attached value must equal the payout
exactly.

- Latitude (microdegrees): `23819000` (23.819 deg)
- Longitude (microdegrees): `121562000` (121.562 deg)
- Radius: `100` km
- Magnitude threshold (tenths): `60` (M6.0)
- Payout: **5 GEN**
- Window start: `1712098800` (2024-04-02 23:00:00 UTC)
- Window end: `1712113200` (2024-04-03 03:00:00 UTC)
- Beneficiary: the insured wallet

The contract builds the two bound catalogue URLs itself from these
fields; for this policy they are:

- USGS:
  `https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson&starttime=2024-04-02T23:00:00&endtime=2024-04-03T03:00:00&minmagnitude=4.0&latitude=23.819&longitude=121.562&maxradiuskm=100`
- EMSC:
  `https://www.seismicportal.eu/fdsnws/event/1/query?format=json&starttime=2024-04-02T23:00:00&endtime=2024-04-03T03:00:00&minmagnitude=4.0&latitude=23.819&longitude=121.562&maxradius=0.900`

The magnitude filter is the threshold minus 2.0, bound to the
policy. The radius parameter differs between the catalogues: USGS
takes `maxradiuskm=100`, EMSC takes `maxradius=0.900` (degrees,
about 100 km). Expected agreed magnitude is 74 (M7.4 on both
catalogues, so the minimum across sources is 74), which is at or
above the 60 threshold, so the policy pays out. If either catalogue
has since revised its magnitude, the agreed value is the minimum of
the two current readings; the payout still follows the threshold.

## Checklist

Run the steps in order, from the insurer wallet unless stated
otherwise. After each step, check the state with the view noted.

### 1. `create_policy` — happy path

Call with the example values above and 5 GEN attached.

- Expected: returns policy id `1`, `status` `ACTIVE`,
  `payout_amount` `5000000000000000000`.
- Verify with `get_policy(1)`: `insurer` is your wallet,
  `beneficiary` is the insured wallet, `lat_micro` is `23819000`,
  `lon_micro` is `121562000`, `radius_km` is `100`,
  `threshold_tenths` is `60`, `payout_amount` is
  `5000000000000000000`, `pool_balance` is `5000000000000000000`,
  `window_start` is `1712098800`, `window_end` is `1712113200`,
  `status` is `ACTIVE`, `agreed_magnitude_tenths` is `0`,
  `quake_count` is `0`, `sources` is `[]`, `has_observation` is
  `false`, `attempts` is `0`.
- Verify with `list_policies()`: one policy, id `1`.
- Verify with `stats()`: `policies` is `1`, `active` is `1`,
  `paid` is `0`, `no_payout` is `0`, `total_paid` is `0`.

### 2. `create_policy` — rejection cases (optional, costs gas each)

- Value 4 GEN with payout 5 GEN: reverts with
  `[EXPECTED] locked value must equal the payout amount`.
- Payout 0 GEN: reverts with
  `[EXPECTED] payout must be greater than zero`.
- Threshold 29 or 96: reverts with
  `[EXPECTED] magnitude threshold must be between 30 and 95 tenths`.
- Window end before window start: reverts with
  `[EXPECTED] window end must be after window start`.
- Latitude 90000001: reverts with
  `[EXPECTED] latitude must be between -90000000 and 90000000 microdegrees`.
- Radius 0 or 1001: reverts with
  `[EXPECTED] radius must be between 1 and 1000 km`.
- Zero beneficiary: reverts with
  `[EXPECTED] beneficiary must not be the zero address`.

### 3. Cancellation timing and attestation preconditions

Policy 1's coverage window started in 2024, so the insurer cannot
pull the cover back:

- Call `cancel_policy(1)` from the insurer wallet: reverts with
  `[EXPECTED] policy cannot be cancelled once coverage has started`.
  `get_policy(1)` still shows `ACTIVE` with `pool_balance`
  `5000000000000000000` — a covered loss cannot be cancelled away
  before attestation.

Create a second policy with the same Taiwan values, payout 2 GEN,
and a window that has not started yet (`window_start` 1797724800,
`window_end` 1797811200 — 2026-12-20 to 2026-12-21; move both
forward if you deploy after those dates).

- Call `request_attestation(2)`: reverts with
  `[EXPECTED] policy window has not ended yet`. Note the call takes
  no source argument — there is no way to hand the contract a
  different feed.
- Call `request_attestation(999)`: reverts with
  `[EXPECTED] policy does not exist`.
- Cancel policy 2 from the insurer wallet (`cancel_policy(2)`):
  coverage has not started, so this succeeds. Expect `status`
  `CANCELLED`, `refunded` `2000000000000000000`.

### 4. `request_attestation` — Taiwan M7.4 pays 5 GEN

Call `request_attestation(1)` from any wallet. This is the consensus
call, so it takes longer than the other writes.

- Expected: returns `status` `PAID`, `outcome` `PAID`,
  `agreed_magnitude_tenths` `74`, `sources_loaded` `2`,
  `sources_failed` `0`, `attempts` `1`. The agreed magnitude is the
  minimum across the two bound catalogues' maxima, taken over each
  complete feed.
- Verify with `get_policy(1)`: `status` is `PAID`,
  `agreed_magnitude_tenths` is `74`, `quake_count` is at least `1`,
  `attested_at` is recent, `pool_balance` is `0`, and `sources` is
  exactly the two bound URLs listed in the example above — USGS
  first, EMSC second, carrying the policy's own coordinates, radius,
  window, and magnitude filter. No caller-supplied or altered source
  can appear there, because the attestation call accepts no URL.
- Verify with `stats()`: `paid` is `1`, `total_paid` is
  `5000000000000000000`.
- Verify the **beneficiary wallet balance** increased by 5 GEN.
  (Direct-mode tests cannot check this; Studio is where the transfer
  is real.)
- If the attestation comes back `UNDETERMINED` or keeps failing
  consensus: retry once — consensus rounds occasionally fail on the
  network, and a single retry is the expected path, not a code
  problem. The policy stays ACTIVE between retries, so nothing is
  lost.
- Negative check, a second `request_attestation(1)` reverts with
  `[EXPECTED] policy is not active`.
- Negative check, `cancel_policy(1)` now reverts with
  `[EXPECTED] policy is not active`.
- Negative check, `expire_policy(1)` now reverts with
  `[EXPECTED] policy cannot expire in its current status`.

### 5. `request_attestation` — no-payout path (threshold M8.0)

Create a third policy with the same Taiwan values but threshold `80`
(M8.0) and 3 GEN attached, then call `request_attestation(3)`. The
window ended long ago, so a below-threshold reading finalizes.

- Expected: returns `status` `NO_PAYOUT`, `outcome` `NO_PAYOUT`,
  `agreed_magnitude_tenths` `74`.
- Verify with `get_policy(3)`: `status` is `NO_PAYOUT`,
  `agreed_magnitude_tenths` is `74`, `pool_balance` is still
  `3000000000000000000` — the funds stay locked. Its `sources` carry
  `minmagnitude=6.0`, the filter bound to the M8.0 threshold.
- Verify with `stats()`: `no_payout` is `1`, `paid` is still `1`,
  `total_paid` is still `5000000000000000000`.
- Negative check, a second `request_attestation(3)` reverts with
  `[EXPECTED] policy is not active`.

### 6. `expire_policy` — NO_PAYOUT policy refunds after 30 days

Policy 3's window ended 2024-04-03, so more than 30 days have
passed. Call `expire_policy(3)` from any wallet.

- Expected: returns `status` `EXPIRED`, `refunded`
  `3000000000000000000`.
- Verify with `get_policy(3)`: `status` is `EXPIRED`,
  `pool_balance` is `0`.
- Verify the **insurer wallet balance** increased by 3 GEN.
- Verify with `stats()`: `expired` is `1`, `no_payout` is `0`.
- Negative check, `expire_policy(3)` again reverts with
  `[EXPECTED] policy cannot expire in its current status`.

### 7. Early reading is an observation; expiry and cancel stay shut

Create a fourth policy over a quiet location with a window that
ended one day before you deploy: latitude `51507000`, longitude
`-128000` (London), radius `100`, threshold `60`, payout 2 GEN,
`window_start` = deploy day minus 2 days at 00:00 UTC,
`window_end` = deploy day minus 1 day at 00:00 UTC. (Deploying on
2026-12-15: `window_start` 1797120000, `window_end` 1797206400.)

- Call `request_attestation(4)`. Expected: `outcome` `OBSERVED`,
  `status` `ACTIVE`, `attempts` `1`, agreed magnitude below `60`
  (likely `0`). The reading is recorded but does not settle: the
  policy stays ACTIVE and can be re-attested if the catalogues
  revise. Verify with `get_policy(4)`: `has_observation` is `true`,
  `attested_at` is `0`, `pool_balance` is `2000000000000000000`.
- Call `expire_policy(4)`: reverts with
  `[EXPECTED] policy cannot expire yet` — expiry opens 30 days
  after the window ends.
- Call `cancel_policy(4)` from the insurer wallet: reverts with
  `[EXPECTED] policy cannot be cancelled once coverage has started`.

### 8. `cancel_policy` — only the insurer

Create a fifth policy with a window that has not started yet (same
values as policy 2), then call `cancel_policy(5)` from any other
wallet.

- Expected: reverts with
  `[EXPECTED] only the insurer can cancel a policy`.
- Cancel it from the insurer wallet and verify `status`
  `CANCELLED`, `pool_balance` `0`.

### 9. Views

- `list_policies()`: five policies, ids `[1, 2, 3, 4, 5]`, in
  creation order, with statuses `PAID`, `CANCELLED`, `EXPIRED`,
  `ACTIVE`, `CANCELLED`.
- `stats()`: `policies` is `5`, `active` is `1`, `paid` is `1`,
  `no_payout` is `0`, `cancelled` is `2`, `expired` is `1`,
  `total_paid` is `5000000000000000000`.

## Covered by direct tests instead

A live catalogue cannot be staged to order, so two demonstrations
live in `tests/direct/test_earthquake_attestation.py`:

- A qualifying M7.4 sitting at entry 41 of a 45-event catalogue is
  found and pays (`test_qualifying_event_beyond_entry_40_is_not_missed`).
- Either bound catalogue failing (503, 404, or an empty body) fails
  the round closed with the policy still ACTIVE
  (`test_one_bound_source_failing_fails_closed`), and a
  caller-controlled feed showing a huge quake cannot force a
  settlement (`test_altered_source_cannot_force_settlement`).

## After deploy

- Record the deployed address and the explorer link for the submission.
- Keep the insurer wallet funded with a little extra GEN for the
  attestation calls (consensus rounds cost more gas than plain
  writes).
- If an attestation comes back `UNDETERMINED` or keeps failing
  consensus on Studio, retry once before concluding anything about
  the contract; the policy stays ACTIVE between attempts.
