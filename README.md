# EarthquakeAttestation

Parametric earthquake insurance, attested on chain by validator consensus.

An insurer creates a policy for one place (latitude/longitude in
integer microdegrees), a radius in kilometres, a magnitude threshold
in tenths (60 = M6.0), a payout in whole GEN, and a time window. The
payout is locked in the contract at creation. After the window ends,
anyone can request an attestation: the contract fetches two or three
public seismic catalogue feeds (USGS FDSN and/or EMSC FDSN), consensus
agrees on the largest magnitude that happened inside the window, and
the contract settles deterministically — at or above the threshold the
beneficiary (the insured) is paid, below it the policy is NO_PAYOUT
and the funds stay locked until they can be expired.

## Why consensus

Whether a qualifying quake happened is a fact published on public
catalogues, but any single catalogue can revise a magnitude after the
fact, can list a different event under a similar place name, or can be
read wrong by one model call. The insurer wants the lowest defensible
magnitude, the insured the highest, so neither side's word can settle
it. The leader and each validator independently fetch the same two or
three catalogue feeds and extract one maximum magnitude per feed, and
the round only finalizes when both sides agree exactly on the agreed
magnitude, the quake count, and how many sources loaded.

The agreed magnitude is the **minimum across the loaded sources'
maxima**, computed by deterministic code, never copied from model
output. The minimum is the conservative reading: a payout requires
every loaded catalogue to agree the threshold was reached, so a single
feed overstating a magnitude cannot trigger a payout on its own. The
agreed quake count is likewise the minimum across the loaded sources'
counts. The model only extracts per-source maxima and counts from
bounded excerpts; the settlement math is deterministic code.

## State machine

Per policy:

```
ACTIVE -> PAID / NO_PAYOUT
ACTIVE -> CANCELLED (insurer only, before any attestation)
ACTIVE / NO_PAYOUT -> EXPIRED (anyone, after window end + 7 days)
```

A policy settles at most once: after `request_attestation` it is PAID
or NO_PAYOUT, and a fresh attestation needs a new policy. The
attestation record is stored in the policy itself — agreed magnitude,
quake count, sources checked, verification time — so a reader can
audit exactly what the payout was based on.

## Money rules

Amounts are atto GEN (1 GEN = 10^18). `create_policy` is payable and
the attached value must equal the payout exactly, so the contract
never holds unaccounted dust. The payout is given in whole GEN
(`payout_gen`) and converted to atto GEN inside the contract.

- PAID: the locked payout goes to the beneficiary in one transfer,
  and the policy pool is zeroed.
- NO_PAYOUT: the locked payout stays in the policy.
- `cancel_policy`: the locked payout goes back to the insurer.
- `expire_policy`: the locked payout goes back to the insurer.
- A PAID policy cannot expire: its payout is already gone.

## Methods

Writes (4):

- `create_policy(lat_micro, lon_micro, radius_km, threshold_tenths,
  payout_gen, window_start, window_end, beneficiary)` — payable.
  Latitude/longitude are signed integer microdegrees (23819000 =
  23.819 deg, -33680000 = -33.68 deg). Radius 1..1000 km, threshold
  30..95 tenths (M3.0..M9.5), payout in whole GEN, window end after
  window start. The attached value must equal the payout exactly.
- `request_attestation(policy_id, sources)` — run consensus and
  settle. Sources is a comma-separated string of 2–3 public catalogue
  URLs. Only after the window has ended, only while ACTIVE.
- `cancel_policy(policy_id)` — insurer only, while ACTIVE. Refunds
  the locked payout to the insurer.
- `expire_policy(policy_id)` — anyone, after window end + 7 days,
  while ACTIVE or NO_PAYOUT. Refunds the locked payout to the insurer.

Views (3):

- `get_policy(policy_id)` — one policy with its attestation record.
- `list_policies()` — all policies, in creation order.
- `stats()` — `policies`, `active`, `paid`, `no_payout`,
  `cancelled`, `expired`, `total_paid` (atto GEN).

## Sources

Sources are USGS FDSN and/or EMSC FDSN query URLs. The URL itself
encodes the location, radius, and time filter, so the feed only
returns events in the insured window:

```
https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson&starttime=...&endtime=...&minmagnitude=...&latitude=..&longitude=..&maxradiuskm=..
https://www.seismicportal.eu/fdsnws/event/1/query?format=json&starttime=...&endtime=...&minmagnitude=...&latitude=..&longitude=..&maxradiuskm=..
```

Any 2xx status counts as loaded; 429/5xx is transient; any other
non-2xx status or an empty body counts as failed. At least two sources
must load or the round fails instead of settling a payout on a
one-feed number.

Catalogue feeds are heavy JSON documents, so the judge does not read
the page head — it cuts bounded slices around each `"mag"` key
(USGS GeoJSON features carry `properties.mag` and
`geometry.coordinates`; EMSC JSON carries `mag` the same way) and the
model reads those slices. The worked example, including the exact
USGS and EMSC URLs, is in `DEPLOY_NOTES.md`.

## Tests

Direct-mode tests live in `tests/direct/`. They run the contract
in-process with mocked catalogue feeds and mocked model answers:

```
<venv>/bin/python -m pytest tests/direct/test_earthquake_attestation.py -q
```

Lint:

```
<venv>/bin/genvm-lint check contracts/EarthquakeAttestation.py
```

The `examples/` directory holds small realistic catalogue fixtures
used by the direct tests (a M6.4 feed, a M5.1 feed, and an empty
feed, in USGS and EMSC shapes). They are test fixtures, not live
sources — on StudioNet the real USGS and EMSC query URLs are used.
