# EarthquakeAttestation

Parametric earthquake insurance, attested on chain by validator consensus.

An insurer creates a policy for one place (latitude/longitude in
integer microdegrees), a radius in kilometres, a magnitude threshold
in tenths (60 = M6.0), a payout in whole GEN, and a time window. The
payout is locked in the contract at creation and the beneficiary is
fixed there. After the window ends, anyone can request an
attestation. The catalogue sources are bound to the policy: the
contract itself builds the primary USGS FDSN and EMSC FDSN query
URLs from the stored coordinates, radius, threshold, and window —
the caller supplies no URL — and consensus agrees on the largest
magnitude inside the insured circle during the window. Settlement
is deterministic: at or above the threshold the beneficiary is
paid, below it the policy settles as NO_PAYOUT and the funds stay
locked until they can be expired back to the insurer. Coverage
windows are validated against the current time at creation, and
settlement closes 30 days after a window ends, so neither a stale
window nor stale evidence can settle a policy.

## Why consensus

Whether a qualifying quake happened is a fact published on public
catalogues, but any single catalogue can revise a magnitude after the
fact, can list a different event under a similar place name, or can
be read wrong by one model call. The insurer wants the lowest
defensible magnitude, the insured the highest, so neither side's word
can settle it. The leader and each validator independently fetch the
same two bound catalogue feeds, and the round only finalizes when
both sides agree exactly on the agreed magnitude, the quake count,
and how many sources loaded.

The agreed magnitude is the **minimum across the two catalogues'
maxima**, computed by deterministic code, never copied from model
output. The minimum is the conservative reading: a payout requires
both catalogues to agree the threshold was reached, so a single feed
overstating a magnitude cannot trigger a payout on its own. The
agreed quake count is likewise the minimum across the two counts.

Extraction parses the **complete feed** in deterministic code. Each
catalogue response is parsed as JSON and every feature's magnitude
(`features[].properties.mag`, the same shape in USGS GeoJSON and
EMSC JSON) is read: the per-source maximum and count are computed
over the whole feature list, with no entry cap and no truncation, so
a qualifying event late in a long catalogue is never missed — forty
M5.1 entries followed by an M7.4 still yield a maximum of M7.4 and a
count of 41 (`test_forty_m5_1_entries_before_m7_4_are_not_missed`).
Magnitude tokens are kept exactly as printed during the parse, so no
binary floating point ever touches them; a null magnitude is skipped
and not counted, and a "mag" anywhere else in the document does not
count. A response that is not well-formed catalogue JSON — not JSON
at all, no feature list, a magnitude that is neither a number nor
null — fails the round closed and the policy stays ACTIVE for a
retry. The model only transcribes each source's strongest magnitude
exactly as printed in the excerpt it is shown (the excerpt is built
from the largest parsed entries, wherever they sit in the feed), and
the transcription must match the parsed maximum before anything
settles. The settlement math is deterministic code.

## Settlement safety

- **Bound sources, primary first.** The accepted catalogues and
  their location, time, and magnitude filters are fixed by the
  policy itself. The attestation call takes no source argument, so
  a caller cannot settle against an arbitrary or misleading feed.
  USGS FDSN is the configured primary source and must load before a
  round can settle; the EMSC catalogue must load too. If either
  fails, the round fails closed and the policy stays ACTIVE with
  the funds locked.
- **Current windows only.** A coverage window is validated against
  the current time at creation: at most 366 days long, starting at
  most 31 days ahead, and started at most 31 days ago. A stale
  period whose outcome is already long settled cannot be insured
  after the fact.
- **Stale evidence does not settle.** Settlement is open from the
  window end until 30 days after it. Past that, attestation is
  rejected as stale and the policy can only be expired for a
  refund — the same moment expiry opens.
- **Evidence digest, per policy.** Every finalized attestation
  round stores an `evidence_digest` on the policy: a SHA-256 over
  the insured parameters (place, radius, threshold, window), the
  two bound source URLs, each catalogue's own maximum and count,
  and the agreed magnitude and count. Policy id, insurer,
  beneficiary, and payout are not inputs, so two independent
  policies over the same place and window settling on the same
  evidence record the identical digest. The digest is an audit
  record on that policy alone — there is no global registry of
  used digests, and a later independent policy is never blocked
  because an earlier one already settled on the same evidence.
- **Complete evidence.** The maximum and count come from a
  deterministic parse of every feature in the feed; there is no
  entry cap and no excerpt boundary for a qualifying event to hide
  behind, and malformed catalogue JSON fails closed instead of
  settling.
- **No unilateral cancellation.** Once coverage starts, the insurer
  cannot cancel, so a covered loss cannot be dodged before
  attestation. Cancellation is only possible before the window
  begins.
- **Early readings stay retryable.** A below-threshold reading taken
  soon after the window ends is only an observation: the policy
  stays ACTIVE and can be re-attested, so a catalogue revision that
  lifts the strongest quake over the threshold still pays. Seven
  days after the window ends, a below-threshold reading finalizes
  as NO_PAYOUT.

## State machine

Per policy:

```
ACTIVE -> PAID (agreed magnitude at or above threshold)
ACTIVE -> NO_PAYOUT (below threshold, 7+ days after window end)
ACTIVE -> CANCELLED (insurer only, before coverage starts)
ACTIVE / NO_PAYOUT -> EXPIRED (anyone, 30+ days after window end)
```

A below-threshold attestation inside the first 7 days after the
window ends leaves the policy ACTIVE and records an observation
(outcome `OBSERVED`). More than 30 days after the window ends,
attestation is rejected as stale — settlement has closed — and
expiry is the only way out. The attestation record is stored in the
policy itself — agreed magnitude, quake count, the bound sources
read, the evidence digest, attempt count, verification time — so a
reader can audit exactly what the payout was based on.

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
  30..95 tenths (M3.0..M9.5), payout in whole GEN. The window is
  validated against the current time: end after start, at most 366
  days long, starting at most 31 days ahead and at most 31 days
  ago. The attached value must equal the payout exactly.
- `request_attestation(policy_id)` — run consensus over the bound
  catalogues and settle or record an observation. Only after the
  window has ended and within 30 days of its end, only while
  ACTIVE. Returns the round's `evidence_digest` alongside the
  outcome; `get_policy` and `list_policies` expose it on the
  policy.
- `cancel_policy(policy_id)` — insurer only, while ACTIVE and before
  coverage starts. Refunds the locked payout to the insurer.
- `expire_policy(policy_id)` — anyone, 30+ days after window end,
  while ACTIVE or NO_PAYOUT. Refunds the locked payout to the
  insurer.

Views (3):

- `get_policy(policy_id)` — one policy with its attestation record.
- `list_policies()` — all policies, in creation order.
- `stats()` — `policies`, `active`, `paid`, `no_payout`,
  `cancelled`, `expired`, `total_paid` (atto GEN).

## Sources

The two bound sources, in fixed order — USGS FDSN is the
configured primary source, EMSC FDSN the second — are built by the
contract from the policy fields:

```
https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson&starttime=<window start>&endtime=<window end>&minmagnitude=<threshold - 2.0>&latitude=<lat>&longitude=<lon>&maxradiuskm=<radius_km>
https://www.seismicportal.eu/fdsnws/event/1/query?format=json&starttime=<window start>&endtime=<window end>&minmagnitude=<threshold - 2.0>&latitude=<lat>&longitude=<lon>&maxradius=<radius in degrees>
```

The magnitude filter is bound to the threshold, two whole magnitudes
below it, so near-threshold readings are still recorded while the
response stays bounded; it can never hide a qualifying event. The
EMSC radius is in degrees (about 111 km per degree, rounded up so
the EMSC circle covers at least the policy radius); USGS takes
kilometres.

The primary USGS source must load before a round can settle, and
both bound catalogues must load. A fetch failure, HTTP 429, or a
5xx status fails the round as transient; any other non-2xx status,
an empty body on a 200, or a body that is not well-formed catalogue
JSON (not JSON, no `features` list, a magnitude that is neither a
number nor null) fails it as an external error. Either way nothing
settles and the policy stays ACTIVE for a later retry. HTTP 204 is
the exception that is evidence rather than failure: in FDSN
semantics it is the catalogue's legitimate empty answer — the query
matched no events — so that source counts as zero quakes with no
maximum and takes part in the agreed minimum, while an empty body
on a 200 stays a malformed response that fails closed. The worked
example, including the exact bound URLs the contract builds for it,
is in `DEPLOY_NOTES.md`.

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
sources — on StudioNet the contract reads the real USGS and EMSC
catalogues through the bound URLs.
