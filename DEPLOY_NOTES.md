# Deploy notes — Earthquake Attestation

> **Version note (settlement revision).** This version records an
> evidence digest on each policy that settles: a SHA-256 over the
> insured parameters (place, radius, threshold, window), the two
> bound source URLs, each catalogue's own maximum and count, and
> the agreed readings. The digest lives on that policy alone —
> there is no global registry of used digests — so a later
> independent policy over the same place and window settles on the
> same evidence with the same digest and is never blocked by an
> earlier policy. Coverage windows are validated against the
> current time at creation (at most 366 days long, starting at most
> 31 days ahead and at most 31 days ago), and settlement closes 30
> days after a window ends: past that, attestation is rejected as
> stale evidence and the policy can only be expired. USGS FDSN is
> the configured primary source and must load before a round can
> settle; the EMSC catalogue must load too, or the round fails
> closed with the policy ACTIVE. Earlier settlement-safety
> behaviour is unchanged: sources are bound to the policy (the
> attestation call takes no URL), extraction parses the complete
> feed as JSON in deterministic code — every
> `features[].properties.mag` entry, no entry cap, no truncation,
> null magnitudes skipped, malformed catalogue JSON failing the
> round closed with the policy ACTIVE — the insurer cannot cancel
> once coverage has started, and a
> below-threshold reading inside 7 days after the window ends is a
> retryable observation. Deploy this version fresh and run the
> checklist below. The checklist stages a later independent policy
> settling on the same digest and stale-window rejection live; a
> primary-source outage cannot be staged against the live USGS
> catalogue and is covered by direct tests instead (see the end).

## Constructor

The constructor takes **no arguments**. Deploy with the constructor
fields empty. The first policy created will be id 1.

Target network: **StudioNet** (GenLayer testnet), via
https://studio.genlayer.com/contracts. Use testnet GEN only.

## Example event: a recent M6+ quake

Windows must be current — started at most 31 days ago — and
settlement closes 30 days after a window ends, so the worked
example uses a real recent quake rather than a historic one. Pick
an earthquake that meets all of these, on the day you deploy:

- Magnitude at least M6.0 on **both** the USGS and EMSC catalogues.
- Occurred **8 to 20 days before deploy day**. At least 8 days, so
  a below-threshold reading finalizes as NO_PAYOUT immediately
  instead of recording an observation; at most 20 days, so the
  window start is comfortably inside the 31-day backdate limit and
  settlement (window end + 30 days) is still at least 10 days away.

Fill in the policy fields from the event (amounts are whole GEN for
`payout_gen`; the contract converts to atto GEN, 1 GEN = 10^18, and
the attached value must equal the payout exactly):

- Latitude / longitude: the epicentre in integer microdegrees
  (degrees × 1,000,000, so 23.819 deg is `23819000`).
- Radius: `100` km.
- Magnitude threshold (tenths): the lower of the two catalogues'
  magnitudes in tenths, minus 10 (so a M7.4 / M7.3 event gives
  threshold `63`). This leaves headroom for a small catalogue
  revision while still paying only on a genuinely strong quake.
- Payout: **5 GEN** for the first policy.
- Window start: event time minus 1 hour, in unix seconds.
- Window end: event time plus 3 hours, in unix seconds.
- Beneficiary: the insured wallet.

The contract builds the two bound catalogue URLs itself from these
fields, primary USGS first:

```
https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson&starttime=<window start>&endtime=<window end>&minmagnitude=<threshold - 2.0>&latitude=<lat>&longitude=<lon>&maxradiuskm=100
https://www.seismicportal.eu/fdsnws/event/1/query?format=json&starttime=<window start>&endtime=<window end>&minmagnitude=<threshold - 2.0>&latitude=<lat>&longitude=<lon>&maxradius=0.900
```

(Timestamps in `2026-12-01T00:00:00` form; the magnitude filter is
the threshold minus 2.0, bound to the policy; EMSC takes the radius
in degrees, USGS in kilometres.) Before creating anything, open
both URLs and confirm each catalogue lists the event at or above
the threshold — that is the answer the attestation should agree
on. The agreed magnitude will be the minimum across the two
catalogues' maxima.

## Checklist

Run the steps in order, from the insurer wallet unless stated
otherwise. After each step, check the state with the view noted.

### 1. `create_policy` — happy path

Call with the example values above and 5 GEN attached.

- Expected: returns policy id `1`, `status` `ACTIVE`,
  `payout_amount` `5000000000000000000`.
- Verify with `get_policy(1)`: `insurer` is your wallet,
  `beneficiary` is the insured wallet, the coordinates, radius,
  threshold, and window are the values you entered,
  `pool_balance` is `5000000000000000000`, `status` is `ACTIVE`,
  `agreed_magnitude_tenths` is `0`, `quake_count` is `0`,
  `sources` is `[]`, `evidence_digest` is `""`, `has_observation`
  is `false`, `attempts` is `0`.
- Verify with `list_policies()`: one policy, id `1`.
- Verify with `stats()`: `policies` is `1`, `active` is `1`,
  `paid` is `0`, `no_payout` is `0`, `total_paid` is `0`.

### 2. Stale-window rejection (live)

Try to insure a period that is already long settled: same values
as policy 1, but `window_start` 40 days before deploy day and
`window_end` 39 days before deploy day (unix seconds at 00:00 UTC),
5 GEN attached.

- Expected: reverts with
  `[EXPECTED] coverage window is stale: it started more than 31 days ago`.
- Verify with `stats()`: still `policies` `1` — the rejected
  creation consumed no policy id and locked no funds.

Optional, same step, each reverts and consumes no id:

- `window_start` 32 days ahead, `window_end` 33 days ahead:
  `[EXPECTED] coverage window starts more than 31 days ahead`.
- `window_start` tomorrow, `window_end` 367 days after the start:
  `[EXPECTED] coverage window must be 366 days or shorter`.
- Value 4 GEN with payout 5 GEN:
  `[EXPECTED] locked value must equal the payout amount`.
- Payout 0 GEN: `[EXPECTED] payout must be greater than zero`.
- Threshold 29 or 96:
  `[EXPECTED] magnitude threshold must be between 30 and 95 tenths`.
- Window end before window start:
  `[EXPECTED] window end must be after window start`.
- Latitude 90000001:
  `[EXPECTED] latitude must be between -90000000 and 90000000 microdegrees`.
- Radius 0 or 1001:
  `[EXPECTED] radius must be between 1 and 1000 km`.
- Zero beneficiary:
  `[EXPECTED] beneficiary must not be the zero address`.

### 3. A second, independent policy on the same terms

Create policy 2 with the **same** coordinates, radius, threshold,
and window as policy 1, but payout 3 GEN and a different
beneficiary wallet. It is an independent agreement over the same
place and window; nothing about policy 1 may block it.

- Expected: returns policy id `2`, `status` `ACTIVE`.
- Policy 1's coverage started days ago, so the insurer cannot pull
  it back: `cancel_policy(1)` reverts with
  `[EXPECTED] policy cannot be cancelled once coverage has started`,
  and `get_policy(1)` still shows `ACTIVE` with `pool_balance`
  `5000000000000000000`.
- `request_attestation(999)` reverts with
  `[EXPECTED] policy does not exist`. Note the call takes no source
  argument — there is no way to hand the contract a different feed.

### 4. `request_attestation` — policy 1 pays 5 GEN

Call `request_attestation(1)` from any wallet. This is the
consensus call, so it takes longer than the other writes.

- Expected: returns `status` `PAID`, `outcome` `PAID`, an agreed
  magnitude at or above the threshold (the minimum across the two
  bound catalogues' maxima, each parsed from every feature in the
  complete feed),
  `sources_loaded` `2`, `sources_failed` `0`, `attempts` `1`, and
  an `evidence_digest` of 64 hex characters. Write the digest
  down — step 5 compares against it.
- Verify with `get_policy(1)`: `status` is `PAID`, `pool_balance`
  is `0`, `attested_at` is recent, `evidence_digest` matches the
  returned digest, and `sources` is exactly the two bound URLs —
  primary USGS first, EMSC second, carrying the policy's own
  coordinates, radius, window, and magnitude filter.
- Verify with `stats()`: `paid` is `1`, `total_paid` is
  `5000000000000000000`.
- Verify the **beneficiary wallet balance** increased by 5 GEN.
  (Direct-mode tests cannot check this; Studio is where the
  transfer is real.)
- If the attestation comes back `UNDETERMINED` or keeps failing
  consensus: retry once — consensus rounds occasionally fail on
  the network, and a single retry is the expected path, not a code
  problem. The policy stays ACTIVE between retries, so nothing is
  lost. The same applies if the primary USGS catalogue is
  temporarily unavailable: the round fails closed, the policy
  stays ACTIVE, and a later retry settles it.
- Negative check, a second `request_attestation(1)` reverts with
  `[EXPECTED] policy is not active`.
- Negative check, `cancel_policy(1)` now reverts with
  `[EXPECTED] policy is not active`.
- Negative check, `expire_policy(1)` now reverts with
  `[EXPECTED] policy cannot expire in its current status`.

### 5. Later independent policy settles on the same digest (live)

Call `request_attestation(2)`. Policy 2 is settling later, on the
very same catalogue evidence policy 1 already settled on.

- Expected: returns `status` `PAID`, `outcome` `PAID`, the same
  agreed magnitude as policy 1, and an `evidence_digest`
  **identical** to policy 1's. The first policy's digest did not
  block the second: the digest is recorded on each policy alone,
  never in a global used-digest registry.
- Verify with `get_policy(2)`: `status` is `PAID`, `pool_balance`
  is `0`, `evidence_digest` equals `get_policy(1)`'s.
- Verify the **second beneficiary's balance** increased by 3 GEN.
- Verify with `stats()`: `paid` is `2`, `total_paid` is
  `8000000000000000000`.

### 6. `request_attestation` — no-payout path

Create policy 3 with the same coordinates, radius, and window, but
threshold 20 tenths above policy 1's threshold — above the agreed
magnitude; use `95` instead if that would pass the 95 cap — and
3 GEN attached, then call `request_attestation(3)`.
The window ended 8+ days ago, so a below-threshold reading
finalizes.

- Expected: returns `status` `NO_PAYOUT`, `outcome` `NO_PAYOUT`,
  the same agreed magnitude as before, and an `evidence_digest`
  **different** from policy 1's — the threshold is a digest input.
- Verify with `get_policy(3)`: `status` is `NO_PAYOUT`,
  `pool_balance` is still `3000000000000000000` — the funds stay
  locked. Its `sources` carry the higher magnitude filter bound to
  its threshold.
- Verify with `stats()`: `no_payout` is `1`, `paid` is still `2`,
  `total_paid` is still `8000000000000000000`.
- Negative check, a second `request_attestation(3)` reverts with
  `[EXPECTED] policy is not active`.

### 7. Cancellation before coverage starts; insurer only

Create policy 4 with the same coordinates, radius, and threshold,
payout 2 GEN, and a window that has not started yet
(`window_start` 3 days after deploy day, `window_end` 4 days
after, 00:00 UTC).

- Call `request_attestation(4)`: reverts with
  `[EXPECTED] policy window has not ended yet`.
- Call `cancel_policy(4)` from any wallet other than the insurer:
  reverts with `[EXPECTED] only the insurer can cancel a policy`.
- Cancel it from the insurer wallet: coverage has not started, so
  this succeeds. Expect `status` `CANCELLED`, `refunded`
  `2000000000000000000`, and the insurer balance up by 2 GEN.

### 8. Early reading is an observation; expiry and cancel stay shut

Create policy 5 over a quiet location with a window that ended one
day before deploy day: latitude `51507000`, longitude `-128000`
(London), radius `100`, threshold `60`, payout 2 GEN,
`window_start` deploy day minus 2 days at 00:00 UTC, `window_end`
deploy day minus 1 day at 00:00 UTC.

- Call `request_attestation(5)`. Expected: `outcome` `OBSERVED`,
  `status` `ACTIVE`, `attempts` `1`, agreed magnitude below `60`
  (likely `0`), and a non-empty `evidence_digest`. The reading is
  recorded but does not settle: the policy stays ACTIVE and can be
  re-attested if the catalogues revise. Verify with
  `get_policy(5)`: `has_observation` is `true`, `attested_at` is
  `0`, `pool_balance` is `2000000000000000000`. For a quiet window
  like London's, EMSC may answer HTTP 204 with an empty body while
  USGS answers 200 with `features: []`; 204 is the FDSN catalogue's
  legitimate empty answer (no events matched), counts as zero
  quakes from that source, and this step still lands on `OBSERVED`
  as above — only an empty body on a 200 fails closed.
- Call `expire_policy(5)`: reverts with
  `[EXPECTED] policy cannot expire yet` — expiry opens 30 days
  after the window ends.
- Call `cancel_policy(5)` from the insurer wallet: reverts with
  `[EXPECTED] policy cannot be cancelled once coverage has started`.

### 9. Views

- `list_policies()`: five policies, ids `[1, 2, 3, 4, 5]`, in
  creation order, with statuses `PAID`, `PAID`, `NO_PAYOUT`,
  `CANCELLED`, `ACTIVE`. Policies 1 and 2 carry the identical
  `evidence_digest`; policy 3's differs.
- `stats()`: `policies` is `5`, `active` is `1`, `paid` is `2`,
  `no_payout` is `1`, `cancelled` is `1`, `expired` is `0`,
  `total_paid` is `8000000000000000000`.

### 10. Follow-up after settlement closes (30+ days after window end)

Return once more than 30 days have passed since policy 5's window
ended (deploy day + 30 days covers both policies 3 and 5). The
evidence for those windows is stale now:

- Call `request_attestation(5)`: reverts with
  `[EXPECTED] coverage window is stale: settlement closed 30 days after it ended`.
  `get_policy(5)` still shows `ACTIVE` with its observation
  digest unchanged — stale evidence settled nothing.
- Call `expire_policy(3)` from any wallet: `status` `EXPIRED`,
  `refunded` `3000000000000000000`, insurer balance up by 3 GEN.
- Call `expire_policy(5)`: `status` `EXPIRED`, `refunded`
  `2000000000000000000`, insurer balance up by 2 GEN.
- Verify with `stats()`: `expired` is `2`, `active` is `0`,
  `no_payout` is `0`, `paid` is still `2`.
- Negative check, `expire_policy(3)` again reverts with
  `[EXPECTED] policy cannot expire in its current status`.

## Covered by direct tests instead

A live catalogue cannot be staged to order, so these
demonstrations live in `tests/direct/test_earthquake_attestation.py`:

- **Primary source unavailable.** The configured primary USGS
  source cannot be taken down live, so this is not staged in the
  checklist above. In `test_primary_usgs_unavailable_fails_closed`
  the primary USGS catalogue answers 503 while EMSC loads with a
  qualifying quake: the round reverts as transient, the policy
  stays ACTIVE with no digest recorded and the funds locked, and a
  retry once the primary loads again settles PAID.
  `test_one_bound_source_failing_fails_closed` covers the other
  failure shapes (EMSC 404, an empty primary body on a 200) the
  same way. The 204 no-data answer is covered by
  `test_204_no_data_quiet_window_observed_then_no_payout` (EMSC 204
  with USGS `features: []` observes, then finalizes NO_PAYOUT) and
  `test_204_empty_source_pulls_min_to_zero` (a 204 primary pulls
  the agreed minimum to 0 against a qualifying EMSC reading).
- A qualifying M7.4 sitting at entry 41 of a 45-event catalogue is
  found and pays (`test_qualifying_event_beyond_entry_40_is_not_missed`),
  and so is the sharper case: forty M5.1 entries followed by an
  M7.4 against an M6.0 threshold, in both catalogues, pays with an
  agreed magnitude of 74 and a count of 41
  (`test_forty_m5_1_entries_before_m7_4_are_not_missed`). A live
  catalogue cannot be staged with that exact shape, so this stays
  a direct test.
- Malformed catalogue JSON fails closed: a non-JSON body, a
  `features` value that is not a list, a magnitude printed as a
  string, a missing magnitude, and a boolean magnitude each revert
  as `[EXTERNAL]` with the policy still ACTIVE and no attempt
  recorded, and a retry on well-formed feeds then settles
  (`test_malformed_catalogue_json_fails_closed`). A "mag" outside
  `features[].properties` — in metadata or inside a string — never
  counts (`test_magnitude_outside_features_is_ignored`).
- A caller-controlled feed showing a huge quake cannot force a
  settlement (`test_altered_source_cannot_force_settlement`).

The same-digest and stale-window demonstrations **are** staged
live, in steps 5, 2, and 10 above; their direct-test counterparts
are `test_later_independent_policy_settles_on_same_digest`,
`test_create_policy_rejects_stale_window`, and
`test_attestation_after_settlement_validity_is_stale`.

## After deploy

- Record the deployed address and the explorer link for the submission.
- Keep the insurer wallet funded with a little extra GEN for the
  attestation calls (consensus rounds cost more gas than plain
  writes).
- If an attestation comes back `UNDETERMINED` or keeps failing
  consensus on Studio, retry once before concluding anything about
  the contract; the policy stays ACTIVE between attempts.
