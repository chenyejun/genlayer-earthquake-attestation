# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }

"""EarthquakeAttestation — parametric earthquake insurance, attested on chain.

An insurer creates a policy for one place (latitude/longitude in integer
microdegrees), a radius in kilometres, a magnitude threshold in tenths
(60 = M6.0), a payout in whole GEN, and a time window. The payout is
locked in the contract at creation. The payout is parametric: it pays
out when, inside the window and the radius, an earthquake at or above
the threshold happened — no claim form, no adjuster, no argument about
whether the ground shook hard enough.

The evidence sources are bound to the policy. The contract itself
builds the two catalogue query URLs — the configured primary source,
USGS FDSN, first, and EMSC FDSN second — from the policy's stored
coordinates, radius, threshold, and window, and request_attestation
takes no URL from the caller. Nobody can settle a policy with an
arbitrary or misleading feed: not a query for another place, not a
wider radius, not a different window, not a feed the caller controls.
The primary USGS source must load before a round can settle, and the
EMSC catalogue must load too; if either cannot be fetched, the round
fails closed, the policy stays ACTIVE, and no money moves. An HTTP
204 answer is a loaded catalogue, not a failure: in FDSN semantics
204 means the query matched no events, so that source counts as zero
quakes with no maximum and still takes part in the agreed minimum.
An empty body on a 200 is different — a malformed response — and
still fails closed.

Coverage windows are validated against the current time at creation:
a window runs at most 366 days, starts at most 31 days ahead, and
started at most 31 days ago, so a stale period whose outcome is
already long settled cannot be insured after the fact. Settlement
itself is only open for 30 days after the window ends; after that
the evidence is stale, attestation is rejected, and the policy can
only be expired for a refund.

Why consensus: whether a qualifying quake happened is a fact published
on public seismic catalogues, but any single catalogue can revise a
magnitude after the fact, can list a different event under a similar
place name, or can be read wrong by one model call. The insurer wants
the lowest defensible magnitude, the insured the highest, so neither
side's word can settle it. The leader and each validator independently
fetch the same two bound catalogue feeds, and the round only finalizes
when both sides agree on the agreed magnitude, the quake count, and
how many sources loaded — exactly.

Extraction processes the complete evidence. Catalogue feeds are heavy
JSON documents and a busy window can list dozens of events, so the
contract parses each feed as JSON itself, in deterministic code, and
reads every feature's magnitude: the per-source maximum and count are
computed over the whole feature list, never over a truncated excerpt
and with no cap on the number of entries, so a qualifying event
beyond the fortieth entry cannot be missed. A response that is not
well-formed catalogue JSON — not JSON at all, no feature list, a
magnitude that is neither a number nor null — fails closed and the
policy stays ACTIVE for a retry. The model's job is narrower — it
transcribes the largest magnitude token from an excerpt built from
the largest parsed entries — and the round fails closed unless the
transcription matches the contract's own parsed maximum. The agreed
magnitude is the MINIMUM across the two catalogues' maxima,
computed by deterministic code, never copied from model
output: a payout requires every bound catalogue to agree the
threshold was reached, so a single feed overstating a magnitude
cannot trigger a payout on its own. The agreed quake count is
likewise the minimum across the two catalogues' counts.

Settlement is deterministic. An agreed magnitude at or above the
threshold pays the locked payout to the beneficiary (the insured) at
once. A below-threshold reading only records an observation and
leaves the policy ACTIVE while catalogue data settles (before window
end + 7 days), so it can be retried after a revision or a late
report; from window end + 7 days it settles the policy as NO_PAYOUT
with the funds still locked. Either way the attestation record is
stored in the policy itself — agreed magnitude, quake count, the
bound sources checked, an evidence digest, and verification time —
so a reader can audit exactly what the payout was based on. The
digest is a SHA-256 over the policy's insured parameters (place,
radius, threshold, window) and the two catalogues' agreed readings,
recorded on that policy alone. There is no global registry of used
digests: a later, independent policy over the same place and window
settles on the same evidence and records the same digest, and is
never blocked because an earlier policy already did.

Cancellation is only possible before coverage starts. Once the
window has begun the insurer cannot pull the cover back — that is
exactly when a covered loss may already have happened. A policy that
is never attested is not money lost forever: from window end + 30
days anyone can expire an ACTIVE or NO_PAYOUT policy and the locked
funds return to the insurer.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone

from genlayer import *


# Error prefixes. Failures are raised as gl.vm.UserError with one of
# these so the leader and the validators can tell deterministic failures
# apart from transient ones: [EXPECTED] and [EXTERNAL] must match
# exactly, [TRANSIENT] only has to be transient on both sides, and
# [LLM_ERROR] never agrees, so a bad model answer rotates the leader
# instead of locking bad state in.
ERR_EXPECTED = "[EXPECTED]"
ERR_EXTERNAL = "[EXTERNAL]"
ERR_TRANSIENT = "[TRANSIENT]"
ERR_LLM = "[LLM_ERROR]"

ONE_GEN = u256(10**18)

# Largest whole-GEN payout that still fits in u256 atto GEN.
MAX_PAYOUT_GEN = (2**256 - 1) // 10**18

SECONDS_PER_DAY = u256(86400)

# Bounds on a policy. Latitude/longitude are integer microdegrees:
# latitude -90_000_000..90_000_000, longitude -180_000_000..180_000_000.
MIN_LAT_MICRO = -90000000
MAX_LAT_MICRO = 90000000
MIN_LON_MICRO = -180000000
MAX_LON_MICRO = 180000000
MIN_RADIUS_KM = u256(1)
MAX_RADIUS_KM = u256(1000)
# Magnitude threshold in tenths: M3.0..M9.5. Below M3.0 is noise no
# one insures; above M9.5 is a once-a-century event no pool prices.
MIN_THRESHOLD_TENTHS = u256(30)
MAX_THRESHOLD_TENTHS = u256(95)
# A parsed magnitude outside this band is not a catalogue magnitude
# at all, so the response is treated as malformed and the round
# fails closed rather than settling on it.
MIN_MAGNITUDE_TENTHS = -100
MAX_MAGNITUDE_TENTHS = 120
# A magnitude token longer than this is not a printed catalogue
# magnitude either; rejecting it also bounds the excerpt the model
# is shown.
MAX_MAGNITUDE_TOKEN_CHARS = 32

# The two bound catalogues, always in this order: the configured
# primary source, USGS FDSN, first, and EMSC FDSN second. The
# primary must load before a round can settle, and both must load;
# there is no one-feed payout.
SOURCES_REQUIRED = 2
PRIMARY_SOURCE_NAME = "primary USGS"
# The bound query filters magnitudes two whole magnitudes below the
# policy threshold, so near-threshold readings are still recorded
# while the response size stays bounded. The filter is derived from
# the policy, never supplied by the caller.
MIN_MAGNITUDE_MARGIN_TENTHS = 20

# Bounded excerpt for the model (see _extract_excerpt): the contract
# parses the complete feed itself, and the excerpt only has to show
# the largest entries so the model can transcribe the maximum token
# in context. The cap bounds the prompt, never the evidence.
EXTRACT_MAX_ENTRIES = 10

# Coverage-window validity, always judged against the current time:
# a window runs at most 366 days (annual cover), starts at most 31
# days ahead, and started at most 31 days ago. Anything older is a
# stale period whose outcome is already knowable, and insuring it
# after the fact is exactly what this rejects.
MAX_COVERAGE_SECONDS = u256(366 * 86400)
MAX_COVERAGE_LEAD_SECONDS = u256(31 * 86400)
MAX_COVERAGE_BACKDATE_SECONDS = u256(31 * 86400)

# A below-threshold attestation finalizes as NO_PAYOUT only from
# window end + 7 days; before that it records an observation and the
# policy stays ACTIVE for a retry once catalogue data settles.
FINALIZE_WAIT_SECONDS = u256(7 * 86400)
# Settlement closes 30 days after the window ends: past that the
# catalogue evidence for the window is stale and attestation is
# rejected rather than settled on. The finalize window (7 to 30
# days after the end) sits inside the settlement window, so a
# below-threshold reading can always finalize before it closes.
SETTLEMENT_VALIDITY_SECONDS = u256(30 * 86400)
# From window end + 30 days — the moment settlement closes — an
# ACTIVE or NO_PAYOUT policy can be expired and the locked payout
# refunded, so funds are never locked forever.
EXPIRE_WAIT_SECONDS = u256(30 * 86400)

POLICY_ACTIVE = "ACTIVE"
POLICY_PAID = "PAID"
POLICY_NO_PAYOUT = "NO_PAYOUT"
POLICY_CANCELLED = "CANCELLED"
POLICY_EXPIRED = "EXPIRED"

OUTCOME_PAID = "PAID"
OUTCOME_NO_PAYOUT = "NO_PAYOUT"
OUTCOME_OBSERVED = "OBSERVED"


@allow_storage
@dataclass
class Policy:
    """One insured place and window: who pays, who is paid, what is locked."""

    policy_id: u256
    insurer: Address
    beneficiary: Address
    # Integer microdegrees, signed: 23819000 = 23.819 deg.
    lat_micro: i256
    lon_micro: i256
    radius_km: u256
    # Magnitude threshold in tenths: 60 = M6.0.
    threshold_tenths: u256
    payout_amount: u256
    # GEN still locked in this policy: the payout while ACTIVE or
    # NO_PAYOUT, 0 once it has been paid out, refunded, or expired.
    pool_balance: u256
    # Unix seconds.
    window_start: u256
    window_end: u256
    status: str
    # Latest attestation record (observation or settlement), 0 / empty
    # until the first attestation round finalizes.
    agreed_magnitude_tenths: u256
    quake_count: u256
    # The bound sources the latest round checked, joined with "\n":
    # always the contract-built USGS and EMSC query URLs.
    sources: str
    # SHA-256 over the insured parameters and the agreed readings of
    # the latest attestation round, hex encoded; empty until the
    # first round finalizes. Recorded on this policy alone — never
    # entered into any global used-digest registry — so a later
    # independent policy can settle on the same evidence.
    evidence_digest: str
    has_observation: u256
    attempts: u256
    last_attempt_at: u256
    created_at: u256
    # Settlement time (PAID or final NO_PAYOUT); 0 while the policy
    # has only observations.
    attested_at: u256
    attested_by: Address


def _fail(prefix: str, detail: str) -> None:
    raise gl.vm.UserError(prefix + " " + detail)


def _now_seconds() -> u256:
    """Current transaction time as unix seconds.

    The GenVM wires the standard library clock to the transaction datetime,
    so every validator observes the same value.
    """
    return u256(int(datetime.now(timezone.utc).timestamp()))


def _as_u256(value, label: str) -> u256:
    """Coerce one numeric argument to u256.

    Studio's write form serializes numbers as JSON strings, and the
    pinned py-genlayer's u256() is a pass-through (typing.NewType), so
    it does not convert them: u256("2000000000000000000") is still the
    string, and the first arithmetic on it crashes with
    TypeError: unsupported operand type(s) for +: 'int' and 'str'. int()
    normalizes both forms (a no-op on values that are already ints). A
    string that is not a whole number raises a clean [EXPECTED] revert
    here instead of letting a bare ValueError escape the contract.
    """
    try:
        return u256(int(value))
    except (TypeError, ValueError):
        raise gl.vm.UserError("[EXPECTED] " + label + " must be a whole number")


def _as_i256(value, label: str) -> i256:
    """Coerce one signed numeric argument to i256.

    Same class of problem as _as_u256, for latitude and longitude,
    which are signed integer microdegrees. bool is rejected
    explicitly: it is an int subclass, and True/False must never
    silently become coordinates 1 and 0.
    """
    if isinstance(value, bool):
        raise gl.vm.UserError("[EXPECTED] " + label + " must be a whole number")
    try:
        return i256(int(value))
    except (TypeError, ValueError):
        raise gl.vm.UserError("[EXPECTED] " + label + " must be a whole number")


def _as_address(value, label: str) -> Address:
    """Coerce one address argument to a real Address object.

    Same class of problem as _as_u256: Studio's write form does not
    send an Address-typed argument through the native calldata address
    encoding, so the hex string typed into the form arrives in the
    method as a plain int, not an Address. The zero-address check does
    not catch that (an int never equals an Address), and the first
    storage write of the value then crashes in AddrDesc.set with
    AttributeError: 'int' object has no attribute 'as_bytes'.

    An int is read as the standard big-endian hex-to-int value (the
    same number Python's int("0x...", 16) and JS BigInt produce), so
    int.to_bytes(20, "big") restores the address bytes. Note the SDK's
    Address.as_int is little-endian and is NOT used here: it is an
    internal quirk, while every wire convention (hex strings, the ABI
    codec, EVM uint160) is big-endian.

    A value that is not an address at all (wrong length, negative int,
    int past 2**160, garbage string) fails here as a clean [EXPECTED]
    revert instead of a bare exception escaping the contract. bool is
    rejected explicitly: it is an int subclass, and True/False must
    never silently become addresses 1 and 0.
    """
    if isinstance(value, Address):
        return value
    if isinstance(value, bool):
        raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")
    if isinstance(value, int):
        if value < 0 or value >= (1 << (Address.SIZE * 8)):
            raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")
        return Address(value.to_bytes(Address.SIZE, "big"))
    try:
        return Address(value)
    except Exception:
        raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")


def _min_int(values: list) -> int:
    """Minimum of a non-empty list of ints, in deterministic code."""
    best = values[0]
    for value in values:
        if value < best:
            best = value
    return best


def _error_text(exc) -> str:
    """Read the message out of a UserError / Result, across the runner
    versions that name the payload `.data` or `.message`."""
    for attr in ("data", "message"):
        value = getattr(exc, attr, None)
        if value is not None:
            return str(value)
    return str(exc)


def _leader_error_is_agreeable(leaders_res, judge) -> bool:
    """Decide whether to agree with a leader that failed. Deterministic
    failures (a bad argument, a 4xx) must match exactly. A transient
    failure only has to be transient on both sides. An LLM failure
    always disagrees, so consensus rotates rather than locking bad
    state."""
    leader_msg = _error_text(leaders_res)
    try:
        judge()
    except gl.vm.UserError as exc:
        validator_msg = _error_text(exc)
        if validator_msg.startswith(ERR_EXPECTED) or validator_msg.startswith(ERR_EXTERNAL):
            return validator_msg == leader_msg
        if validator_msg.startswith(ERR_TRANSIENT) and leader_msg.startswith(ERR_TRANSIENT):
            return True
        return False
    except Exception:
        return False
    # The leader failed where this validator succeeded: disagree.
    return False


def _validate_coverage_window(window_start: u256, window_end: u256, now: u256) -> None:
    """Validate a coverage window against the current time.

    The window must be a real, bounded, current period: it ends
    after it starts, runs at most 366 days, starts no more than 31
    days ahead, and started no more than 31 days ago. Anything older
    is a stale period whose outcome is already knowable, and
    insuring it after the fact is exactly what this rejects.
    """
    if window_end <= window_start:
        _fail(ERR_EXPECTED, "window end must be after window start")
    if window_end - window_start > MAX_COVERAGE_SECONDS:
        _fail(ERR_EXPECTED, "coverage window must be 366 days or shorter")
    if window_start + MAX_COVERAGE_BACKDATE_SECONDS < now:
        _fail(
            ERR_EXPECTED,
            "coverage window is stale: it started more than 31 days ago",
        )
    if window_start > now + MAX_COVERAGE_LEAD_SECONDS:
        _fail(
            ERR_EXPECTED,
            "coverage window starts more than 31 days ahead",
        )


def _evidence_digest(parts) -> str:
    """SHA-256 over the evidence one policy settled on, hex encoded.

    The parts bind the digest to this policy's insured parameters
    and to the two catalogues' agreed readings, so the same evidence
    over the same parameters always produces the same digest. The
    digest is recorded on the policy that settled on it — an audit
    record for that policy, never a global uniqueness key — so a
    later independent policy over the same place and window is not
    blocked by an earlier policy's digest.
    """
    digest = hashlib.sha256()
    for part in parts:
        digest.update(str(part).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


# --------------------------------------------------------------------------
# Bound source construction. The two catalogue query URLs are built
# here from the policy's stored fields — coordinates, radius,
# threshold, window — and nowhere else. request_attestation takes no
# URL from the caller, so an attestation round can only ever read
# these two queries for this policy.
# --------------------------------------------------------------------------
def _format_micro(micro) -> str:
    """Integer microdegrees as a decimal degree string: 23819000 ->
    "23.819", -33680000 -> "-33.68", 0 -> "0"."""
    value = int(micro)
    sign = ""
    if value < 0:
        sign = "-"
        value = -value
    whole = value // 1000000
    frac = value % 1000000
    if frac == 0:
        return sign + str(whole)
    frac_text = str(frac)
    while len(frac_text) < 6:
        frac_text = "0" + frac_text
    while frac_text.endswith("0"):
        frac_text = frac_text[: len(frac_text) - 1]
    return sign + str(whole) + "." + frac_text


def _civil_from_days(days: int) -> tuple:
    """(year, month, day) for a count of days since 1970-01-01, in
    deterministic integer arithmetic (the civil-from-days algorithm),
    so every validator formats the same date."""
    z = days + 719468
    era = (z if z >= 0 else z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    year = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    day = doy - (153 * mp + 2) // 5 + 1
    month = mp + 3 if mp < 10 else mp - 9
    if month <= 2:
        year = year + 1
    return (year, month, day)


def _pad2(value: int) -> str:
    text = str(value)
    if len(text) < 2:
        text = "0" + text
    return text


def _iso_utc(unix_seconds) -> str:
    """Unix seconds as an FDSN timestamp: "2024-04-02T23:00:00"."""
    total = int(unix_seconds)
    days = total // 86400
    rem = total - days * 86400
    year, month, day = _civil_from_days(days)
    year_text = str(year)
    while len(year_text) < 4:
        year_text = "0" + year_text
    hour = rem // 3600
    minute = (rem - hour * 3600) // 60
    second = rem - hour * 3600 - minute * 60
    return (
        year_text + "-" + _pad2(month) + "-" + _pad2(day)
        + "T" + _pad2(hour) + ":" + _pad2(minute) + ":" + _pad2(second)
    )


def _format_tenths(tenths: int) -> str:
    """Tenths as a one-decimal string: 50 -> "5.0", 5 -> "0.5"."""
    return str(tenths // 10) + "." + str(tenths % 10)


def _radius_degrees(radius_km) -> str:
    """Policy radius in degrees for the EMSC maxradius parameter,
    which is measured in degrees, not kilometres (maxradiuskm is not
    an EMSC parameter and returns HTTP 400). Converted at 111 km per
    degree and rounded up to milli-degrees, so the EMSC circle always
    covers at least the policy radius: 100 km -> "0.900"."""
    milli = int(radius_km) * 9
    frac_text = str(milli % 1000)
    while len(frac_text) < 3:
        frac_text = "0" + frac_text
    return str(milli // 1000) + "." + frac_text


def _source_urls(lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end) -> list:
    """The two bound catalogue query URLs for one policy, in fixed
    order: the primary USGS FDSN first, EMSC FDSN second.

    Location, radius, time window, and the minimum-magnitude filter
    all come from the policy. The filter sits two whole magnitudes
    below the threshold so near-threshold readings are recorded
    while the response stays bounded; it can never hide a qualifying
    event, because every event at or above the threshold is also at
    or above the filter.
    """
    lat = _format_micro(lat_micro)
    lon = _format_micro(lon_micro)
    start = _iso_utc(window_start)
    end = _iso_utc(window_end)
    min_tenths = int(threshold_tenths) - MIN_MAGNITUDE_MARGIN_TENTHS
    if min_tenths < 0:
        min_tenths = 0
    min_magnitude = _format_tenths(min_tenths)
    usgs = (
        "https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson"
        + "&starttime=" + start
        + "&endtime=" + end
        + "&minmagnitude=" + min_magnitude
        + "&latitude=" + lat
        + "&longitude=" + lon
        + "&maxradiuskm=" + str(int(radius_km))
    )
    emsc = (
        "https://www.seismicportal.eu/fdsnws/event/1/query?format=json"
        + "&starttime=" + start
        + "&endtime=" + end
        + "&minmagnitude=" + min_magnitude
        + "&latitude=" + lat
        + "&longitude=" + lon
        + "&maxradius=" + _radius_degrees(radius_km)
    )
    return [usgs, emsc]


# --------------------------------------------------------------------------
# Complete-evidence extraction. The contract parses every magnitude
# entry in a feed itself; the excerpt shown to the model is built
# from the largest parsed entries and only bounds the prompt.
# --------------------------------------------------------------------------
def _token_tenths(token: str):
    """Parse one magnitude token into tenths, or None.

    The token is copied exactly as printed ("7.4", "-0.5", "10", and
    the exponent form JSON allows, "6.4e0"); rounding is to the
    nearest tenth, halves away from zero, in deterministic integer
    code. A token that is not a plain signed decimal returns None.
    """
    if not isinstance(token, str):
        return None
    text = token.strip()
    if len(text) == 0 or len(text) > 64:
        return None
    sign = 1
    if text[0] == "-":
        sign = -1
        text = text[1:]
    elif text[0] == "+":
        text = text[1:]
    if len(text) == 0:
        return None
    exponent = 0
    for marker in ("e", "E"):
        split = text.find(marker)
        if split != -1:
            exponent_text = text[split + 1:]
            text = text[:split]
            if len(exponent_text) == 0:
                return None
            exponent_sign = 1
            if exponent_text[0] == "-":
                exponent_sign = -1
                exponent_text = exponent_text[1:]
            elif exponent_text[0] == "+":
                exponent_text = exponent_text[1:]
            if len(exponent_text) == 0:
                return None
            for ch in exponent_text:
                if ch < "0" or ch > "9":
                    return None
            exponent = exponent_sign * int(exponent_text)
            # A catalogue magnitude never carries an exponent anywhere
            # near this size; bounding it keeps the arithmetic small.
            if exponent > 30 or exponent < -30:
                return None
            break
    dot = text.find(".")
    if dot == -1:
        whole_text = text
        frac_text = ""
    else:
        whole_text = text[:dot]
        frac_text = text[dot + 1:]
        if len(frac_text) == 0:
            return None
    if len(whole_text) == 0:
        return None
    for ch in whole_text:
        if ch < "0" or ch > "9":
            return None
    for ch in frac_text:
        if ch < "0" or ch > "9":
            return None
    # The value is digits * 10**(exponent - len(frac_text)), so the
    # value in tenths is digits scaled by one more power of ten.
    digits = int(whole_text + frac_text)
    shift = exponent - len(frac_text) + 1
    if shift >= 0:
        magnitude = digits * (10**shift)
    else:
        divisor = 10 ** (-shift)
        magnitude = digits // divisor
        if 2 * (digits % divisor) >= divisor:
            magnitude = magnitude + 1
    return sign * magnitude


def _is_missing_token(raw) -> bool:
    """True when a transcribed token says the source shows no numeric
    magnitude: JSON null, or no event at all."""
    if not isinstance(raw, str):
        return False
    return raw.strip().lower() in ("null", "none", "missing", "")


def _json_number(token: str) -> tuple:
    """Tag one JSON number token while parsing a catalogue.

    json.loads is given this as both parse_float and parse_int, so
    every JSON number arrives as a ("json-number", token) pair with
    the token exactly as printed, and no binary floating point ever
    touches a magnitude. The tag is what tells a numeric magnitude
    apart from a string that merely looks like one ("7.4" the string
    stays a plain str and is malformed, 7.4 the number is tagged).
    JSON itself never produces a tuple, so the tag cannot be forged
    by anything inside the document.
    """
    return ("json-number", token)


def _parse_catalogue_magnitudes(text: str, name: str) -> list:
    """Every numeric magnitude in one feed, as (feature index, token,
    tenths) triples in feed order, parsed deterministically.

    USGS GeoJSON and EMSC JSON have the same shape: a top-level
    object whose "features" list holds one object per event, each
    with the magnitude at properties.mag. Only that field is read —
    a "mag" anywhere else in the document, or inside a string value,
    is not an event magnitude and never counts. The whole feature
    list is processed, with no entry cap and no truncation, so the
    maximum and count derived from it cannot miss an event however
    far down the feed it sits: forty M5.1 entries followed by an
    M7.4 still yield a maximum of 74 and a count of 41.

    A null magnitude is an event the catalogue has not sized yet; it
    is skipped and not counted. Anything structurally off — the body
    is not JSON, the top level is not an object, "features" is not a
    list, a feature has no properties object or no magnitude, or a
    magnitude is neither a number nor null (a string, a boolean, an
    object) — is malformed evidence: the round fails closed as
    [EXTERNAL], the policy stays ACTIVE, and nothing settles on a
    feed the contract could not fully read. The parse is a pure
    function of the response text, so leader and validator derive
    the identical list from the identical feed.
    """

    def malformed(detail: str) -> None:
        _fail(
            ERR_EXTERNAL,
            name + " catalogue response is malformed (" + detail + "); not settling",
        )

    def reject_constant(value: str) -> None:
        # NaN / Infinity are not JSON numbers, however lenient the
        # parser is about them by default.
        malformed("not valid JSON")

    try:
        document = json.loads(
            text,
            parse_float=_json_number,
            parse_int=_json_number,
            parse_constant=reject_constant,
        )
    except gl.vm.UserError:
        raise
    except Exception:
        malformed("not valid JSON")
    if not isinstance(document, dict):
        malformed("top level is not a JSON object")
    features = document.get("features")
    if not isinstance(features, list):
        malformed('"features" is not a list')
    entries = []
    for index in range(len(features)):
        feature = features[index]
        where = "feature " + str(index + 1)
        if not isinstance(feature, dict):
            malformed(where + " is not a JSON object")
        properties = feature.get("properties")
        if not isinstance(properties, dict):
            malformed(where + " has no properties object")
        if "mag" not in properties:
            malformed(where + " has no magnitude")
        magnitude = properties["mag"]
        if magnitude is None:
            continue
        if (
            not isinstance(magnitude, tuple)
            or len(magnitude) != 2
            or magnitude[0] != "json-number"
            or not isinstance(magnitude[1], str)
        ):
            malformed(where + " magnitude is not a number")
        token = magnitude[1]
        if len(token) > MAX_MAGNITUDE_TOKEN_CHARS:
            malformed(where + " magnitude token is too long")
        tenths = _token_tenths(token)
        if tenths is None:
            malformed(where + " magnitude is not a plain decimal")
        if tenths < MIN_MAGNITUDE_TENTHS or tenths > MAX_MAGNITUDE_TENTHS:
            malformed(where + " magnitude is outside the plausible range")
        entries.append((index, token, tenths))
    return entries


def _extract_excerpt(entries: list, no_data: bool = False) -> str:
    """Bounded excerpt listing the largest parsed magnitude entries.

    The header states how many numeric magnitude entries the feed
    holds in total. The largest entries (the maximum is always among
    them, wherever it sits in the feed) are listed in feed order with
    their magnitude token exactly as printed, so the model can
    transcribe the maximum token. When the feed holds no numeric
    magnitude, the excerpt says so, and the model reports no
    magnitude. A catalogue that answered 204 (no data) is stated as
    such — this source has no events for the query — so the model
    transcribes "null" for it exactly as for an empty feature list.
    The excerpt bounds the prompt only; the maximum and count
    themselves come from the complete parse, never from what fits
    in the excerpt.
    """
    if len(entries) == 0:
        if no_data:
            return (
                "magnitude entries in this source: 0\n"
                "(this catalogue answered no data: it has no events "
                "for this query)"
            )
        return "magnitude entries in this source: 0\n(no numeric magnitude entries)"
    ranked = sorted(entries, key=lambda entry: (-entry[2], entry[0]))
    shown = sorted(ranked[:EXTRACT_MAX_ENTRIES], key=lambda entry: entry[0])
    lines = []
    for index, token, _tenths in shown:
        lines.append('entry ' + str(index + 1) + ': "mag": ' + token)
    header = (
        "magnitude entries in this source: " + str(len(entries))
        + " (showing the " + str(len(shown)) + " largest)\n"
    )
    return header + "\n".join(lines)


def _validate_quake_answer(answer, bound_sources: list, parsed: list) -> list:
    """Check the model's per-source maximum transcriptions against the
    contract's own complete parse; return per-source entries in bound
    source order.

    The answer must be a JSON object with a "sources" list holding
    exactly one entry per bound source, the URL copied exactly, and
    max_magnitude_raw the largest magnitude token in that source's
    excerpt copied character for character ("null" when the source
    shows no numeric magnitude). The transcription must parse to
    exactly the maximum the complete parse found — a model that
    copies a smaller entry, invents a larger one, or reports a
    magnitude where the parse found none is an [LLM_ERROR], and the
    round fails closed instead of settling on it. The per-source
    tenths and counts stored in the result come from the parse, in
    deterministic code, never from model output.
    """
    if not isinstance(answer, dict):
        _fail(ERR_LLM, "model answer was not a JSON object")
    raw = answer.get("sources")
    if not isinstance(raw, list):
        _fail(ERR_LLM, "model answer has no sources list")
    by_source = {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        source = entry.get("source")
        if not isinstance(source, str):
            continue
        if source not in bound_sources:
            continue
        by_source[source] = entry.get("max_magnitude_raw")
    entries = []
    for index in range(len(bound_sources)):
        url = bound_sources[index]
        if url not in by_source:
            _fail(ERR_LLM, "model answer has no magnitude for a bound source")
        raw_token = by_source[url]
        source_parsed = parsed[index]
        parsed_max = source_parsed["max_tenths"]
        if source_parsed["count"] == 0:
            if not _is_missing_token(raw_token):
                _fail(ERR_LLM, "model reported a magnitude where the source shows none")
            raw_text = "null"
        else:
            if not isinstance(raw_token, str):
                _fail(ERR_LLM, "model maximum magnitude is not a string token")
            raw_text = raw_token.strip()
            if _token_tenths(raw_text) != parsed_max:
                _fail(ERR_LLM, "model maximum magnitude does not match the parsed catalogue maximum")
        entries.append(
            {
                "source": url,
                "max_magnitude_raw": raw_text,
                "max_magnitude_tenths": parsed_max if parsed_max > 0 else 0,
                "quake_count": source_parsed["count"],
            }
        )
    return entries


def _verify_quake_result(result: dict, bound_sources: list) -> bool:
    """Verify a complete quake result before anyone trusts it.

    The result a consensus round stores must stand on its own: the
    sources are exactly the two contract-built bound URLs, both
    loaded and none failed, each transcribed raw token parses to
    exactly the per-source tenths claimed for it (or is the missing
    token exactly when that source's count is zero), and the agreed
    magnitude and count are exactly the minima of the per-source
    values. A leader whose numbers its own per-source list does not
    support is not agreed with — the numbers in the stored record
    must check out, not rest on the leader's word.
    """
    if not isinstance(result, dict):
        return False
    if result.get("sources") != bound_sources:
        return False
    loaded = result.get("sources_loaded")
    failed = result.get("sources_failed")
    if loaded != SOURCES_REQUIRED or failed != 0:
        return False
    entries = result.get("per_source")
    if not isinstance(entries, list) or len(entries) != SOURCES_REQUIRED:
        return False
    maxima = []
    counts = []
    for index in range(len(entries)):
        entry = entries[index]
        if not isinstance(entry, dict):
            return False
        if entry.get("source") != bound_sources[index]:
            return False
        max_mag = entry.get("max_magnitude_tenths")
        count = entry.get("quake_count")
        raw_token = entry.get("max_magnitude_raw")
        if (
            not isinstance(max_mag, int)
            or isinstance(max_mag, bool)
            or max_mag < 0
            or max_mag > MAX_MAGNITUDE_TENTHS
        ):
            return False
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            return False
        if count == 0:
            if max_mag != 0 or not _is_missing_token(raw_token):
                return False
        else:
            if not isinstance(raw_token, str):
                return False
            parsed = _token_tenths(raw_token.strip())
            if parsed is None:
                return False
            if (parsed if parsed > 0 else 0) != max_mag:
                return False
        maxima.append(max_mag)
        counts.append(count)
    agreed_mag = result.get("max_magnitude_tenths")
    agreed_count = result.get("quake_count")
    if (
        not isinstance(agreed_mag, int)
        or isinstance(agreed_mag, bool)
        or not isinstance(agreed_count, int)
        or isinstance(agreed_count, bool)
    ):
        return False
    if agreed_mag != _min_int(maxima):
        return False
    if agreed_count != _min_int(counts):
        return False
    return True


def _build_quake_prompt(lat_micro, lon_micro, radius_km, window_start, window_end, excerpts: list) -> str:
    """Build the exact prompt both consensus sides run.

    The prompt is a pure function of the policy's own fields and the
    fetched excerpts, so leader and validator judge the same question.
    It identifies the two bound sources by name and order — USGS FDSN
    first, EMSC FDSN second — and asks for transcription only: the
    largest magnitude token in each excerpt, copied character for
    character. It never mentions the threshold and never asks for
    tenths, a count, or a payout decision, because the contract
    derives all of those itself from the complete feed.
    """
    prompt = (
        "You are transcribing earthquake magnitudes from two seismic "
        "catalogue excerpts for a parametric insurance policy. "
        "Answer with JSON only, using exactly one key:\n"
        '- "sources": a list of objects with keys "source" and '
        '"max_magnitude_raw"\n\n'
        "The first excerpt is the primary USGS FDSN catalogue answer "
        "for the "
        "insured place, radius, and window; the second excerpt is the "
        "EMSC FDSN catalogue answer for the same query. Each excerpt "
        "lists the largest magnitude entries in that catalogue, "
        "and its header states how many magnitude entries "
        "the catalogue holds in total.\n\n"
        "Rules:\n"
        '- "source" must be one of the URLs listed below, copied exactly, '
        "in the order listed.\n"
        '- "max_magnitude_raw" is the largest magnitude value shown in '
        "that source's excerpt, copied exactly as printed, as a JSON "
        'string: a printed value of 7.4 is reported as "7.4". Ignore '
        "entries where the magnitude is null or missing.\n"
        '- When a source shows no earthquake with a numeric magnitude, '
        'report "null" for that source.\n'
        "- Give exactly one entry for every source excerpt listed below.\n"
        "- Copy the number token only. Do not convert units, do not "
        "round, do not calculate, and do not judge whether it was "
        "strong enough for anything.\n"
        "- Read the magnitudes from the excerpts themselves. Do not "
        "use outside knowledge, do not guess, and do not report an "
        "earthquake from another place or time."
    )
    prompt += "\n\nInsured location: latitude " + _format_micro(lat_micro)
    prompt += ", longitude " + _format_micro(lon_micro)
    prompt += "\nRadius (km): " + str(int(radius_km))
    prompt += "\nWindow (UTC): " + _iso_utc(window_start) + " to " + _iso_utc(window_end)
    prompt += "\n\nSources:\n" + json.dumps(excerpts)
    return prompt


# --------------------------------------------------------------------------
# Consensus worker (module level: it takes plain values, touches no
# storage, and is shared by leader and validators, so both sides run
# the same code).
# --------------------------------------------------------------------------
def _fetch_bound_source(url: str, name: str):
    """Fetch one bound catalogue, failing closed on any problem.

    The primary USGS catalogue must load before a round can settle,
    and both bound catalogues must load — there is no one-feed
    payout. A network error, 429 or 5xx is [TRANSIENT]
    (worth retrying); any other non-2xx, or an empty body on a
    response that should carry one, is [EXTERNAL]. Either way the
    policy stays ACTIVE and nothing settles. Any 2xx counts as
    loaded: a feed that returns 202 with a full body is readable
    evidence.

    HTTP 204 is the one empty answer that is evidence, not a
    failure. In FDSN semantics 204 No Content means the query
    matched no events — a quiet window — so it returns None here
    and the caller records that source as zero quakes with no
    maximum, taking part in the agreed minimum like any other
    loaded catalogue. Both bound catalogues get the same reading.
    An empty body on a 200 stays [EXTERNAL]: that status promises
    a document, and a missing one is a malformed response, not a
    quiet window. A 204 that somehow carries a body is likewise
    malformed — the status and the body contradict each other —
    and fails closed rather than guessing which half to believe.
    """
    try:
        resp = gl.nondet.web.get(url)
    except Exception:
        _fail(ERR_TRANSIENT, name + " catalogue could not be loaded; not settling")
    status = resp.status
    if status == 429 or status >= 500:
        _fail(ERR_TRANSIENT, name + " catalogue is temporarily unavailable; not settling")
    if status < 200 or status >= 300:
        _fail(ERR_EXTERNAL, name + " catalogue request failed with status " + str(status))
    raw = resp.body
    if raw is None:
        text = ""
    elif isinstance(raw, bytes):
        text = raw.decode("utf-8", "ignore")
    else:
        text = str(raw)
    if status == 204:
        if len(text.strip()) != 0:
            _fail(
                ERR_EXTERNAL,
                name + " catalogue answered 204 with a body; not settling",
            )
        return None
    if len(text) == 0:
        _fail(ERR_EXTERNAL, name + " catalogue returned an empty response")
    return text


def _judge(lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end) -> dict:
    """Fetch the two bound catalogues, parse each complete feed, have
    the model transcribe each maximum token, and return the
    judgement: the agreed magnitude (the minimum across the two
    catalogues' maxima), the agreed quake count (the minimum across
    their counts), and how many sources loaded. Raises a prefixed
    gl.vm.UserError on failure, and never returns a one-source
    reading."""
    urls = _source_urls(lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end)
    names = [PRIMARY_SOURCE_NAME, "EMSC"]
    parsed = []
    excerpts = []
    for index in range(len(urls)):
        text = _fetch_bound_source(urls[index], names[index])
        # None is the 204 no-data answer: a loaded catalogue with no
        # events for this query, counted as zero with no maximum.
        no_data = text is None
        entries = [] if no_data else _parse_catalogue_magnitudes(text, names[index])
        if len(entries) == 0:
            parsed.append({"max_tenths": 0, "count": 0})
        else:
            parsed.append(
                {
                    "max_tenths": max(tenths for _index, _token, tenths in entries),
                    "count": len(entries),
                }
            )
        excerpts.append(
            {"source": urls[index], "text": _extract_excerpt(entries, no_data)}
        )
    prompt = _build_quake_prompt(lat_micro, lon_micro, radius_km, window_start, window_end, excerpts)
    try:
        answer = gl.nondet.exec_prompt(prompt, response_format="json")
    except Exception:
        raise gl.vm.UserError("[LLM_ERROR] quake model call failed")
    per_source = _validate_quake_answer(answer, urls, parsed)
    maxima = [entry["max_magnitude_tenths"] for entry in per_source]
    counts = [entry["quake_count"] for entry in per_source]
    return {
        "sources": urls,
        "sources_loaded": SOURCES_REQUIRED,
        "sources_failed": 0,
        "max_magnitude_tenths": _min_int(maxima),
        "quake_count": _min_int(counts),
        "per_source": per_source,
    }


def _policy_to_dict(policy: Policy) -> dict:
    return {
        "policy_id": policy.policy_id,
        "insurer": policy.insurer.as_hex,
        "beneficiary": policy.beneficiary.as_hex,
        "lat_micro": policy.lat_micro,
        "lon_micro": policy.lon_micro,
        "radius_km": policy.radius_km,
        "threshold_tenths": policy.threshold_tenths,
        "payout_amount": policy.payout_amount,
        "pool_balance": policy.pool_balance,
        "window_start": policy.window_start,
        "window_end": policy.window_end,
        "status": policy.status,
        "agreed_magnitude_tenths": policy.agreed_magnitude_tenths,
        "quake_count": policy.quake_count,
        "sources": policy.sources.split("\n") if policy.sources != "" else [],
        "evidence_digest": policy.evidence_digest,
        "has_observation": policy.has_observation == u256(1),
        "attempts": policy.attempts,
        "last_attempt_at": policy.last_attempt_at,
        "created_at": policy.created_at,
        "attested_at": policy.attested_at,
        "attested_by": policy.attested_by.as_hex,
        "found": True,
    }


class EarthquakeAttestation(gl.Contract):
    """Registry of parametric earthquake policies and their consensus
    attestations.

    A policy pays at most once. While catalogue data is still
    settling, a below-threshold attestation only records an
    observation and the policy stays ACTIVE for a retry; from window
    end + 7 days a below-threshold reading settles it as NO_PAYOUT,
    and settlement closes 30 days after the window ends. The
    attestation record — including the evidence digest, recorded on
    this policy alone — is stored in the policy itself and stays
    readable as history.
    """

    policy_counter: u256
    policy_ids: DynArray[u256]
    policies: TreeMap[u256, Policy]

    def __init__(self):
        self.policy_counter = u256(0)

    def _require_policy(self, policy_id: u256) -> Policy:
        if policy_id not in self.policies:
            raise gl.vm.UserError("[EXPECTED] policy does not exist")
        return self.policies[policy_id]

    # -- consensus ------------------------------------------------------
    # One round with gl.vm.run_nondet_unsafe. The leader and each
    # validator re-run _judge against the same two contract-built
    # bound URLs and must agree exactly on the agreed magnitude, the
    # quake count, and how many sources loaded. The agreed magnitude
    # is the minimum across the two catalogues' parsed maxima,
    # computed by deterministic code on both sides, never copied from
    # model output, and no byte-equality check is used on any LLM
    # output anywhere in this contract. The validator also verifies
    # the leader's complete result before agreeing: the bound
    # sources, both loaded, raw tokens that parse to exactly the
    # claimed per-source tenths, and agreed numbers that are exactly
    # the minima of the per-source values. The same check runs once
    # more in request_attestation before the result is stored, so
    # the stored record is verified as a whole.
    def _attest_with_consensus(
        self, lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end
    ) -> dict:
        def leader_fn() -> dict:
            return _judge(lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end)

        def validator_fn(leaders_res) -> bool:
            if not isinstance(leaders_res, gl.vm.Return):
                return _leader_error_is_agreeable(
                    leaders_res,
                    lambda: _judge(
                        lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end
                    ),
                )
            try:
                mine = _judge(lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end)
            except Exception:
                return False
            leader = leaders_res.calldata
            if not isinstance(leader, dict):
                return False
            # The stored result must stand on its own: the bound
            # sources, both loaded, raw tokens that parse to exactly
            # the claimed per-source tenths, and agreed numbers that
            # are exactly the minima of the per-source values.
            bound = _source_urls(
                lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end
            )
            if not _verify_quake_result(leader, bound):
                return False
            # Agreement is exact on the three fields that decide the
            # outcome: the agreed magnitude, the quake count, and how
            # many sources loaded. The raw tokens themselves may
            # differ in formatting ("7.40" vs "7.4") as long as they
            # parse to the same tenths.
            if mine["max_magnitude_tenths"] != leader.get("max_magnitude_tenths"):
                return False
            if mine["quake_count"] != leader.get("quake_count"):
                return False
            if mine["sources_loaded"] != leader.get("sources_loaded"):
                return False
            return True

        return gl.vm.run_nondet_unsafe(leader_fn, validator_fn)

    # -- public writes --------------------------------------------------
    @gl.public.write.payable
    def create_policy(
        self,
        lat_micro: i256,
        lon_micro: i256,
        radius_km: u256,
        threshold_tenths: u256,
        payout_gen: u256,
        window_start: u256,
        window_end: u256,
        beneficiary: Address,
    ) -> dict:
        """Create a policy for one place and window and lock its payout
        in the contract.

        The caller is the insurer. Latitude and longitude are signed
        integer microdegrees (23819000 = 23.819 deg, -33680000 =
        -33.68 deg). The payout is in whole GEN and the attached value
        must equal it exactly, so the contract never holds unaccounted
        dust. The coverage window is validated against the current
        time: at most 366 days long, starting at most 31 days ahead
        and at most 31 days ago, so a stale period cannot be insured
        after the fact. The evidence sources are bound here by
        construction: attestation reads the primary USGS and EMSC
        catalogue queries the contract builds from these stored
        fields, and no caller can substitute another feed later.
        Returns the new policy id."""
        # Coerce numeric arguments up front, before any arithmetic,
        # comparison, or storage (see _as_u256 / _as_i256): Studio's
        # write form can deliver them as strings.
        lat_micro = _as_i256(lat_micro, "latitude")
        lon_micro = _as_i256(lon_micro, "longitude")
        radius_km = _as_u256(radius_km, "radius")
        threshold_tenths = _as_u256(threshold_tenths, "magnitude threshold")
        payout_gen = _as_u256(payout_gen, "payout")
        window_start = _as_u256(window_start, "window start")
        window_end = _as_u256(window_end, "window end")
        # The beneficiary arrives from Studio's form as a plain int,
        # not an Address (see _as_address); normalize before the zero
        # check, or the check silently passes and the Policy record
        # write crashes.
        beneficiary = _as_address(beneficiary, "beneficiary")
        if beneficiary == Address(bytes(20)):
            raise gl.vm.UserError("[EXPECTED] beneficiary must not be the zero address")
        if lat_micro < MIN_LAT_MICRO or lat_micro > MAX_LAT_MICRO:
            raise gl.vm.UserError("[EXPECTED] latitude must be between -90000000 and 90000000 microdegrees")
        if lon_micro < MIN_LON_MICRO or lon_micro > MAX_LON_MICRO:
            raise gl.vm.UserError("[EXPECTED] longitude must be between -180000000 and 180000000 microdegrees")
        if radius_km < MIN_RADIUS_KM or radius_km > MAX_RADIUS_KM:
            raise gl.vm.UserError("[EXPECTED] radius must be between 1 and 1000 km")
        if threshold_tenths < MIN_THRESHOLD_TENTHS or threshold_tenths > MAX_THRESHOLD_TENTHS:
            raise gl.vm.UserError("[EXPECTED] magnitude threshold must be between 30 and 95 tenths")
        if payout_gen == u256(0):
            raise gl.vm.UserError("[EXPECTED] payout must be greater than zero")
        if payout_gen > MAX_PAYOUT_GEN:
            raise gl.vm.UserError("[EXPECTED] payout is too large")
        now = _now_seconds()
        _validate_coverage_window(window_start, window_end, now)
        payout_amount = payout_gen * ONE_GEN
        if payout_amount != gl.message.value:
            raise gl.vm.UserError("[EXPECTED] locked value must equal the payout amount")
        self.policy_counter = self.policy_counter + u256(1)
        policy_id = self.policy_counter
        self.policies[policy_id] = Policy(
            policy_id=policy_id,
            insurer=gl.message.sender_address,
            beneficiary=beneficiary,
            lat_micro=lat_micro,
            lon_micro=lon_micro,
            radius_km=radius_km,
            threshold_tenths=threshold_tenths,
            payout_amount=payout_amount,
            pool_balance=payout_amount,
            window_start=window_start,
            window_end=window_end,
            status=POLICY_ACTIVE,
            agreed_magnitude_tenths=u256(0),
            quake_count=u256(0),
            sources="",
            evidence_digest="",
            has_observation=u256(0),
            attempts=u256(0),
            last_attempt_at=u256(0),
            created_at=now,
            attested_at=u256(0),
            attested_by=Address(bytes(20)),
        )
        self.policy_ids.append(policy_id)
        return {"policy_id": policy_id, "status": POLICY_ACTIVE, "payout_amount": payout_amount, "found": True}

    @gl.public.write
    def request_attestation(self, policy_id: u256) -> dict:
        """Run validator consensus on one policy and settle or record it.

        Anyone may call this: the caller decides nothing, consensus
        does, and the caller supplies no URL — both catalogue query
        URLs are built by the contract from the policy's stored
        coordinates, radius, threshold, and window (the primary USGS
        FDSN first, EMSC FDSN second). The policy must be ACTIVE, its
        window must have ended, and settlement must still be open:
        more than 30 days after the window ends the evidence is
        stale and attestation is rejected, leaving expiry as the
        only way out. The leader and each validator fetch both
        bound catalogues, parse every magnitude entry in each complete
        feed, and transcribe the maximum token; the round only
        finalizes when both sides agree exactly on the agreed
        magnitude (the minimum across the two catalogues' maxima),
        the quake count, and how many sources loaded. If the primary
        USGS catalogue — or the EMSC catalogue — cannot be loaded,
        or either response is not well-formed catalogue JSON, the
        round fails closed and the policy stays ACTIVE, so the
        attestation can be retried.

        Settlement is deterministic: an agreed magnitude at or above
        the threshold pays the locked payout to the beneficiary at
        once. A below-threshold reading records an observation and
        leaves the policy ACTIVE while catalogue data settles (before
        window end + 7 days), so it can be retried after a revision;
        from window end + 7 days it settles the policy as NO_PAYOUT
        with the funds still locked. Every finalized round stores an
        evidence digest on this policy, binding its insured
        parameters to the agreed readings; the digest is never
        entered into a global registry, so a later independent
        policy settles on the same evidence with the same digest.
        """
        policy_id = _as_u256(policy_id, "policy id")
        policy = self._require_policy(policy_id)
        if policy.status != POLICY_ACTIVE:
            raise gl.vm.UserError("[EXPECTED] policy is not active")
        now = _now_seconds()
        if now < policy.window_end:
            raise gl.vm.UserError("[EXPECTED] policy window has not ended yet")
        if now > policy.window_end + SETTLEMENT_VALIDITY_SECONDS:
            raise gl.vm.UserError(
                "[EXPECTED] coverage window is stale: settlement closed "
                "30 days after it ended"
            )
        # Storage cannot be read inside a nondet block: copy first,
        # then hand the consensus round plain in-memory values.
        policy_mem = gl.storage.copy_to_memory(policy)
        lat_micro = policy_mem.lat_micro
        lon_micro = policy_mem.lon_micro
        radius_km = policy_mem.radius_km
        threshold_tenths = policy_mem.threshold_tenths
        window_start = policy_mem.window_start
        window_end = policy_mem.window_end
        result = self._attest_with_consensus(
            lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end
        )
        # The record that gets stored must verify as a whole, even
        # though consensus already checked it: the bound sources,
        # both loaded, raw tokens that parse to exactly the claimed
        # per-source tenths, and agreed numbers that are exactly the
        # minima of the per-source values.
        bound = _source_urls(
            lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end
        )
        if not _verify_quake_result(result, bound):
            _fail(ERR_EXPECTED, "consensus result failed attestation verification")
        agreed_mag = u256(int(result["max_magnitude_tenths"]))
        agreed_count = u256(int(result["quake_count"]))
        # Bind this round's evidence to this policy: the insured
        # parameters, the two bound source URLs, each catalogue's
        # own maximum and count, and the agreed readings. Policy id,
        # insurer, beneficiary, and payout are deliberately not
        # inputs, so a later independent policy over the same place
        # and window, settling on the same evidence, records the
        # identical digest — and nothing here checks the digest
        # against any other policy's, so it can never block one.
        digest_parts = [
            "earthquake-attestation-evidence-v1",
            int(lat_micro),
            int(lon_micro),
            int(radius_km),
            int(threshold_tenths),
            int(window_start),
            int(window_end),
        ]
        for entry in result["per_source"]:
            digest_parts.append(entry["source"])
            digest_parts.append(int(entry["max_magnitude_tenths"]))
            digest_parts.append(int(entry["quake_count"]))
        digest_parts.append(int(agreed_mag))
        digest_parts.append(int(agreed_count))
        evidence_digest = _evidence_digest(digest_parts)
        policy.agreed_magnitude_tenths = agreed_mag
        policy.quake_count = agreed_count
        policy.sources = "\n".join(bound)
        policy.evidence_digest = evidence_digest
        policy.has_observation = u256(1)
        policy.attempts = policy.attempts + u256(1)
        policy.last_attempt_at = now
        policy.attested_by = gl.message.sender_address
        if agreed_mag >= threshold_tenths:
            outcome = OUTCOME_PAID
            policy.status = POLICY_PAID
            policy.pool_balance = u256(0)
            policy.attested_at = now
        elif now >= window_end + FINALIZE_WAIT_SECONDS:
            outcome = OUTCOME_NO_PAYOUT
            policy.status = POLICY_NO_PAYOUT
            policy.attested_at = now
        else:
            # Catalogue data is still settling: record the
            # observation and stay ACTIVE for a later retry.
            outcome = OUTCOME_OBSERVED
        self.policies[policy_id] = policy
        if outcome == OUTCOME_PAID:
            gl.get_contract_at(policy_mem.beneficiary).emit_transfer(value=policy_mem.payout_amount)
        return {
            "policy_id": policy_id,
            "status": policy.status,
            "outcome": outcome,
            "agreed_magnitude_tenths": agreed_mag,
            "quake_count": agreed_count,
            "sources_loaded": u256(int(result["sources_loaded"])),
            "sources_failed": u256(int(result["sources_failed"])),
            "evidence_digest": evidence_digest,
            "attempts": policy.attempts,
        }

    @gl.public.write
    def cancel_policy(self, policy_id: u256) -> dict:
        """Cancel an active policy before coverage starts and refund
        the locked payout.

        Only the insurer may call this, only while the policy is
        ACTIVE, and only before the window starts. Once coverage is
        under way the insurer cannot pull the cover back — a covered
        loss may already have happened, and cancelling before
        attestation would strand it. The locked payout goes back to
        the insurer in one transfer.
        """
        policy_id = _as_u256(policy_id, "policy id")
        policy = self._require_policy(policy_id)
        if gl.message.sender_address != policy.insurer:
            raise gl.vm.UserError("[EXPECTED] only the insurer can cancel a policy")
        if policy.status != POLICY_ACTIVE:
            raise gl.vm.UserError("[EXPECTED] policy is not active")
        if _now_seconds() >= policy.window_start:
            raise gl.vm.UserError(
                "[EXPECTED] policy cannot be cancelled once coverage has started"
            )
        refund = policy.pool_balance
        policy.pool_balance = u256(0)
        policy.status = POLICY_CANCELLED
        self.policies[policy_id] = policy
        if refund > u256(0):
            gl.get_contract_at(policy.insurer).emit_transfer(value=refund)
        return {"policy_id": policy_id, "status": POLICY_CANCELLED, "refunded": refund}

    @gl.public.write
    def expire_policy(self, policy_id: u256) -> dict:
        """Expire an unattested or NO_PAYOUT policy and refund the
        locked payout.

        Anyone may call this, once more than 30 days have passed since
        the window ended — the point where settlement closes and the
        evidence goes stale — while the policy is ACTIVE or NO_PAYOUT.
        The locked payout goes back to the insurer in one transfer.
        A PAID policy cannot expire: its payout is already gone.
        """
        policy_id = _as_u256(policy_id, "policy id")
        policy = self._require_policy(policy_id)
        if policy.status != POLICY_ACTIVE and policy.status != POLICY_NO_PAYOUT:
            raise gl.vm.UserError("[EXPECTED] policy cannot expire in its current status")
        if _now_seconds() <= policy.window_end + EXPIRE_WAIT_SECONDS:
            raise gl.vm.UserError("[EXPECTED] policy cannot expire yet")
        refund = policy.pool_balance
        policy.pool_balance = u256(0)
        policy.status = POLICY_EXPIRED
        self.policies[policy_id] = policy
        if refund > u256(0):
            gl.get_contract_at(policy.insurer).emit_transfer(value=refund)
        return {"policy_id": policy_id, "status": POLICY_EXPIRED, "refunded": refund}

    # -- public views ---------------------------------------------------
    @gl.public.view
    def get_policy(self, policy_id: u256) -> dict:
        policy_id = _as_u256(policy_id, "policy id")
        return _policy_to_dict(self._require_policy(policy_id))

    @gl.public.view
    def list_policies(self) -> dict:
        return {"policies": [_policy_to_dict(self.policies[pid]) for pid in self.policy_ids]}

    @gl.public.view
    def stats(self) -> dict:
        active = u256(0)
        paid = u256(0)
        no_payout = u256(0)
        cancelled = u256(0)
        expired = u256(0)
        total_paid = u256(0)
        for pid in self.policy_ids:
            policy = self.policies[pid]
            if policy.status == POLICY_ACTIVE:
                active = active + u256(1)
            if policy.status == POLICY_PAID:
                paid = paid + u256(1)
                total_paid = total_paid + policy.payout_amount
            if policy.status == POLICY_NO_PAYOUT:
                no_payout = no_payout + u256(1)
            if policy.status == POLICY_CANCELLED:
                cancelled = cancelled + u256(1)
            if policy.status == POLICY_EXPIRED:
                expired = expired + u256(1)
        return {
            "policies": u256(len(self.policy_ids)),
            "active": active,
            "paid": paid,
            "no_payout": no_payout,
            "cancelled": cancelled,
            "expired": expired,
            "total_paid": total_paid,
        }
