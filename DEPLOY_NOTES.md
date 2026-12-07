# Deploy notes — Earthquake Attestation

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

Sources (the URL encodes the location, radius, and time filter, so
each feed only returns events in the insured window):

- USGS:
  `https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson&starttime=2024-04-02T23:00:00&endtime=2024-04-03T03:00:00&minmagnitude=6.0&latitude=23.819&longitude=121.562&maxradiuskm=100`
- EMSC:
  `https://www.seismicportal.eu/fdsnws/event/1/query?format=json&starttime=2024-04-02T23:00:00&endtime=2024-04-03T03:00:00&minmagnitude=6.0&latitude=23.819&longitude=121.562&maxradius=0.9`

Pass both URLs as one comma-separated string to
`request_attestation`. Note the radius parameter differs between the
two catalogues: USGS takes `maxradiuskm=100`, EMSC takes
`maxradius=0.9` (degrees, about 100 km) — `maxradiuskm` on EMSC
returns HTTP 400. Expected agreed magnitude is 74 (M7.4 on both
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
  `quake_count` is `0`, `sources` is `[]`.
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

### 3. `request_attestation` — rejection cases (before the paid path)

Create a second policy first, with the same values as step 1 except
a window in the future (`window_start` 1796515200, `window_end`
1796688000 — 2026-12-06 to 2026-12-08), so the window has not ended
yet. Payout stays 5 GEN.

- One source only: reverts with
  `[EXPECTED] at least 2 source URLs are required`.
- Four sources: reverts with
  `[EXPECTED] at most 3 source URLs, got 4`.
- Two sources before the window ends: reverts with
  `[EXPECTED] policy window has not ended yet`.
- Unknown policy id `999`: reverts with
  `[EXPECTED] policy does not exist`.
- Cancel policy 2 afterwards from the insurer wallet
  (`cancel_policy(2)`) to keep the checklist tidy: expect `status`
  `CANCELLED`, `refunded` `5000000000000000000`.

### 4. `request_attestation` — Taiwan M7.4 pays 5 GEN

Call `request_attestation(1, "<USGS URL>,<EMSC URL>")` from any
wallet, with the two example URLs above. This is the consensus call,
so it takes longer than the other writes.

- Expected: returns `status` `PAID`, `outcome` `PAID`,
  `agreed_magnitude_tenths` `74`, `sources_loaded` `2`,
  `sources_failed` `0`. The agreed magnitude is the minimum across
  the two catalogues' maxima.
- Verify with `get_policy(1)`: `status` is `PAID`,
  `agreed_magnitude_tenths` is `74`, `quake_count` is at least `1`,
  `sources` lists the two URLs, `attested_at` is recent,
  `pool_balance` is `0`.
- Verify with `stats()`: `paid` is `1`, `total_paid` is
  `5000000000000000000`.
- Verify the **beneficiary wallet balance** increased by 5 GEN.
  (Direct-mode tests cannot check this; Studio is where the transfer
  is real.)
- If the attestation comes back `UNDETERMINED` or keeps failing
  consensus: retry once — consensus rounds occasionally fail on the
  network, and a single retry is the expected path, not a code
  problem. If it keeps failing, check the sources first: both URLs
  must be reachable by plain GET and return their events as JSON.
- Negative check, a second `request_attestation(1, ...)` reverts
  with `[EXPECTED] policy is not active`.
- Negative check, `cancel_policy(1)` now reverts with
  `[EXPECTED] policy is not active`.
- Negative check, `expire_policy(1)` now reverts with
  `[EXPECTED] policy cannot expire in its current status`.

### 5. `request_attestation` — no-payout path (threshold M8.0)

Create a third policy with the same Taiwan values but threshold `80`
(M8.0) and 3 GEN attached, then call `request_attestation(3, ...)`
with the same two URLs.

- Expected: returns `status` `NO_PAYOUT`, `outcome` `NO_PAYOUT`,
  `agreed_magnitude_tenths` `74`.
- Verify with `get_policy(3)`: `status` is `NO_PAYOUT`,
  `agreed_magnitude_tenths` is `74`, `pool_balance` is still
  `3000000000000000000` — the funds stay locked.
- Verify with `stats()`: `no_payout` is `1`, `paid` is still `1`,
  `total_paid` is still `5000000000000000000`.
- Negative check, a second `request_attestation(3, ...)` reverts
  with `[EXPECTED] policy is not active`.

### 6. `expire_policy` — NO_PAYOUT policy refunds after 7 days

Policy 3's window ended 2024-04-03, so more than 7 days have passed.
Call `expire_policy(3)` from any wallet.

- Expected: returns `status` `EXPIRED`, `refunded`
  `3000000000000000000`.
- Verify with `get_policy(3)`: `status` is `EXPIRED`,
  `pool_balance` is `0`.
- Verify the **insurer wallet balance** increased by 3 GEN.
- Verify with `stats()`: `expired` is `1`, `no_payout` is `0`.
- Negative check, `expire_policy(3)` again reverts with
  `[EXPECTED] policy cannot expire in its current status`.

### 7. `expire_policy` — too early reverts

Create a fourth policy with a recent window (`window_start`
1796083200, `window_end` 1796428800 — 2026-12-01 to 2026-12-05),
which ended less than 7 days ago.

- Call `expire_policy(4)`: reverts with
  `[EXPECTED] policy cannot expire yet`.
- Cancel it instead from the insurer wallet (`cancel_policy(4)`):
  expect `status` `CANCELLED`, `refunded`
  `5000000000000000000`.
- Negative check, `expire_policy(4)` now reverts with
  `[EXPECTED] policy cannot expire in its current status`.
- Negative check, `cancel_policy(4)` again reverts with
  `[EXPECTED] policy is not active`.

### 8. `cancel_policy` — only the insurer

Create a fifth policy, then call `cancel_policy(5)` from any other
wallet.

- Expected: reverts with
  `[EXPECTED] only the insurer can cancel a policy`.
- Cancel it from the insurer wallet and verify `status`
  `CANCELLED`, `pool_balance` `0`.

### 9. Views

- `list_policies()`: five policies, ids `[1, 2, 3, 4, 5]`, in
  creation order, with statuses `PAID`, `CANCELLED`, `EXPIRED`,
  `CANCELLED`, `CANCELLED`.
- `stats()`: `policies` is `5`, `active` is `0`, `paid` is `1`,
  `no_payout` is `0`, `cancelled` is `3`, `expired` is `1`,
  `total_paid` is `5000000000000000000`.

## After deploy

- Record the deployed address and the explorer link for the submission.
- Keep the insurer wallet funded with a little extra GEN for the
  attestation calls (consensus rounds cost more gas than plain
  writes).
- If an attestation comes back `UNDETERMINED` or keeps failing
  consensus on Studio, check the sources first: both URLs must be
  reachable by plain GET and return their events as JSON. A feed that
  renders only in JavaScript, or evidence split across many linked
  pages, is the usual cause. Retry once before concluding anything
  about the contract.
