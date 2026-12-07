# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }

"""EarthquakeAttestation — parametric earthquake insurance, attested on chain.

An insurer creates a policy for one place (latitude/longitude in integer
microdegrees), a radius in kilometres, a magnitude threshold in tenths
(60 = M6.0), a payout in whole GEN, and a time window. The payout is
locked in the contract at creation. The payout is parametric: it pays
out when, inside the window and the radius, an earthquake at or above
the threshold happened — no claim form, no adjuster, no argument about
whether the ground shook hard enough.

Why consensus: whether a qualifying quake happened is a fact published
on public seismic catalogues, but any single catalogue can revise a
magnitude after the fact, can list a different event under a similar
place name, or can be read wrong by one model call. The insurer wants
the lowest defensible magnitude, the insured the highest, so neither
side's word can settle it. The leader and each validator independently
fetch the same two or three catalogue feeds (USGS FDSN and/or EMSC
FDSN) and extract one maximum magnitude per feed, and the round only
finalizes when both sides agree on the agreed magnitude, the quake
count, and how many sources loaded — exactly.

The agreed magnitude is the MINIMUM across the loaded sources' maxima,
computed by deterministic code, never copied from model output. The
minimum is the conservative reading: a payout requires every loaded
catalogue to agree the threshold was reached, so a single feed
overstating a magnitude cannot trigger a payout on its own. The agreed
quake count is likewise the minimum across the loaded sources' counts.
The model only extracts per-source maxima and counts from bounded
excerpts; the settlement math is deterministic code.

Settlement is deterministic too. An agreed magnitude at or above the
threshold pays the locked payout to the beneficiary (the insured); a
lower agreed magnitude leaves the policy NO_PAYOUT with the funds
still locked. Either way one attestation record is stored in the
policy itself — agreed magnitude, quake count, sources checked, and
verification time — so a reader can audit exactly what the payout was
based on.

Catalogue feeds are heavy JSON documents: a USGS GeoJSON response for
a busy window can run to hundreds of kilobytes, and the magnitudes sit
deep inside the features array, so the judge does not read the page
head — it cuts bounded slices around each "mag" key and the model
reads those slices. A source that answers with any 2xx status counts
as loaded; a feed that returns 202 with a full body is readable
evidence.

A policy that never gets attested is not money lost: the insurer can
cancel it while it is active, or reclaim the locked funds once 7 days
have passed since the window ended. A NO_PAYOUT policy can likewise
be expired after that wait, so funds are never locked forever.
"""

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
# Magnitudes are reported in tenths, 0..100 (M0.0..M10.0).
MAX_MAGNITUDE_TENTHS = 100

MIN_SOURCES = 2
MAX_SOURCES = 3
MAX_URL_CHARS = 500

# Bounded extraction (see _extract_relevant): the judge cuts one
# slice around each "mag" key instead of reading the page head, and
# caps how many slices one source may contribute, so the prompt stays
# bounded no matter how many events the feed lists.
EXTRACT_MAX_MAGS = 40
EXTRACT_SLICE_LEAD_CHARS = 40
EXTRACT_SLICE_TAIL_CHARS = 160
MAX_PAGE_CHARS = 6000

# After the window ends plus this long, an unattested or NO_PAYOUT
# policy is treated as expired and the insurer can reclaim the locked
# payout: 7 days.
EXPIRE_WAIT_SECONDS = u256(604800)

POLICY_ACTIVE = "ACTIVE"
POLICY_PAID = "PAID"
POLICY_NO_PAYOUT = "NO_PAYOUT"
POLICY_CANCELLED = "CANCELLED"
POLICY_EXPIRED = "EXPIRED"

OUTCOME_PAID = "PAID"
OUTCOME_NO_PAYOUT = "NO_PAYOUT"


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
    # Agreed attestation record, 0 / empty until the first attestation.
    agreed_magnitude_tenths: u256
    quake_count: u256
    # Sources actually checked, joined with "\n".
    sources: str
    created_at: u256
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


def _clean_url(url: str) -> str:
    """Validate one catalogue source URL. HTTPS only, no credentials,
    no explicit port, no whitespace, and a dotted DNS hostname (never
    an IP literal). URL syntax alone never makes a source trustworthy
    — that is the requester's choice, and the attestation records
    exactly which sources the magnitude came from."""
    text = str(url).strip()
    if len(text) == 0:
        _fail(ERR_EXPECTED, "source URL must not be empty")
    if len(text) > MAX_URL_CHARS:
        _fail(ERR_EXPECTED, "source URL must be " + str(MAX_URL_CHARS) + " characters or fewer")
    if not text.startswith("https://"):
        _fail(ERR_EXPECTED, "source URL must start with https://")
    if text != "".join(text.split()):
        _fail(ERR_EXPECTED, "source URL must not contain whitespace")
    rest = text[len("https://"):]
    authority_end = len(rest)
    for separator in ("/", "?", "#"):
        found = rest.find(separator)
        if found >= 0 and found < authority_end:
            authority_end = found
    authority = rest[:authority_end]
    if len(authority) == 0:
        _fail(ERR_EXPECTED, "source URL has no host")
    if "@" in authority:
        _fail(ERR_EXPECTED, "source URL must not contain credentials")
    if ":" in authority:
        _fail(ERR_EXPECTED, "source URL must not contain a port")
    host = authority.lower()
    if "." not in host:
        _fail(ERR_EXPECTED, "source URL host must be a dotted domain")
    return text


def _parse_sources(sources: str) -> list:
    """Split the comma-separated sources argument. The CLI passes
    strings, numbers and booleans only — a list has to go through a
    deploy script — so the public shape is one string and the splitting
    happens here. Fewer than 2 or more than 3 sources revert: an
    attestation on a single feed is not an attestation."""
    parsed = [part.strip() for part in str(sources).split(",")]
    parsed = [part for part in parsed if part != ""]
    if len(parsed) < MIN_SOURCES:
        _fail(ERR_EXPECTED, "at least " + str(MIN_SOURCES) + " source URLs are required")
    if len(parsed) > MAX_SOURCES:
        _fail(ERR_EXPECTED, "at most " + str(MAX_SOURCES) + " source URLs, got " + str(len(parsed)))
    cleaned = [_clean_url(url) for url in parsed]
    if len(set(cleaned)) != len(cleaned):
        _fail(ERR_EXPECTED, "source URLs must be distinct")
    return cleaned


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


def _extract_relevant(text: str) -> str:
    """Cut bounded slices out of a catalogue feed, around each magnitude.

    USGS GeoJSON and EMSC JSON both carry magnitudes under a "mag" key
    (USGS features carry properties.mag, EMSC the same shape), and a
    busy window can list dozens of events spread over hundreds of
    kilobytes — the first MAX_PAGE_CHARS are mostly metadata, query
    echo, and the first feature or two, so a judge that only reads the
    page head can miss the largest event entirely. The extraction is a
    pure function of the page text, so leader and validator cut the
    identical excerpt.

    One slice per "mag" (or "magnitude") occurrence, capped at
    EXTRACT_MAX_MAGS slices: each slice holds the magnitude value and
    the place and time next to it. The header states how many magnitude
    entries the feed holds in total, so a truncated excerpt still lets
    the model report the true count. When the feed holds no magnitude
    at all — an empty feature list — the page head is returned instead,
    so the model can see the empty list and report zero.
    """
    anchors = ('"mag":', '"magnitude":')
    positions = []
    for anchor in anchors:
        start = 0
        while True:
            pos = text.find(anchor, start)
            if pos == -1:
                break
            positions.append(pos)
            start = pos + len(anchor)
    positions = sorted(positions)
    if len(positions) == 0:
        return text[:MAX_PAGE_CHARS]
    shown = positions[:EXTRACT_MAX_MAGS]
    slices = []
    for pos in shown:
        begin = pos - EXTRACT_SLICE_LEAD_CHARS
        if begin < 0:
            begin = 0
        end = pos + EXTRACT_SLICE_TAIL_CHARS
        slices.append(text[begin:end])
    header = (
        "magnitude entries in this source: " + str(len(positions))
        + " (showing " + str(len(shown)) + ")\n"
    )
    return header + "\n---\n".join(slices)


def _validate_quake_answer(answer, loaded: list) -> list:
    """Check the model's per-source magnitudes; return them in source order.

    The answer must be a JSON object with a "sources" list holding
    exactly one entry per loaded source, with the URL copied exactly,
    the maximum magnitude a non-negative integer in tenths (0..100),
    and the quake count a non-negative integer. Entries for sources
    that did not load are dropped — that is either a hallucination or
    an injected URL, and neither may be stored. Any deviation is an
    [LLM_ERROR]: a model that cannot report magnitudes in the required
    shape is not a model whose numbers can settle a payout.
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
        if source not in loaded:
            continue
        max_mag = entry.get("max_magnitude_tenths")
        if (
            not isinstance(max_mag, int)
            or isinstance(max_mag, bool)
            or max_mag < 0
            or max_mag > MAX_MAGNITUDE_TENTHS
        ):
            _fail(ERR_LLM, "model maximum magnitude is not an integer from 0 to 100 tenths")
        count = entry.get("quake_count")
        if (
            not isinstance(count, int)
            or isinstance(count, bool)
            or count < 0
        ):
            _fail(ERR_LLM, "model quake count is not a non-negative integer")
        by_source[source] = {
            "source": source,
            "max_magnitude_tenths": max_mag,
            "quake_count": count,
        }
    entries = []
    for url in loaded:
        if url not in by_source:
            _fail(ERR_LLM, "model answer has no magnitude for a loaded source")
        entries.append(by_source[url])
    return entries


def _verify_quake_result(result: dict, requested_sources: list) -> bool:
    """Verify a complete quake result before anyone trusts it.

    The result a consensus round stores must stand on its own: the
    per-source list is valid (one non-negative magnitude and count per
    loaded source), the agreed magnitude and count are exactly the
    minima of the per-source values, the reported source is the one
    that set the agreed magnitude (first in source order on a tie),
    and the loaded/failed counts add up to the sources that were
    requested. A leader whose agreed numbers its own per-source list
    does not support is not agreed with — the numbers in the stored
    record must check out, not rest on the leader's word.
    """
    if not isinstance(result, dict):
        return False
    entries = result.get("per_source")
    if not isinstance(entries, list):
        return False
    if len(entries) < MIN_SOURCES:
        return False
    maxima = []
    counts = []
    seen = []
    for entry in entries:
        if not isinstance(entry, dict):
            return False
        source = entry.get("source")
        max_mag = entry.get("max_magnitude_tenths")
        count = entry.get("quake_count")
        if not isinstance(source, str):
            return False
        if source in seen:
            return False
        seen.append(source)
        if (
            not isinstance(max_mag, int)
            or isinstance(max_mag, bool)
            or max_mag < 0
            or max_mag > MAX_MAGNITUDE_TENTHS
        ):
            return False
        if (
            not isinstance(count, int)
            or isinstance(count, bool)
            or count < 0
        ):
            return False
        maxima.append(max_mag)
        counts.append(count)
    loaded = result.get("sources_loaded")
    failed = result.get("sources_failed")
    if (
        not isinstance(loaded, int)
        or isinstance(loaded, bool)
        or not isinstance(failed, int)
        or isinstance(failed, bool)
    ):
        return False
    if len(entries) != loaded:
        return False
    if loaded + failed != len(requested_sources):
        return False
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
    # The source that set the agreed magnitude: the first source, in
    # the order the entries were given, whose maximum equals the
    # agreed minimum.
    expected_source = None
    for entry in entries:
        if entry["max_magnitude_tenths"] == agreed_mag:
            expected_source = entry["source"]
            break
    if result.get("max_magnitude_source") != expected_source:
        return False
    return True


def _build_quake_prompt(
    lat_micro: i256,
    lon_micro: i256,
    radius_km: u256,
    threshold_tenths: u256,
    window_start: u256,
    window_end: u256,
    excerpts: list,
) -> str:
    """Build the exact prompt both consensus sides run.

    The prompt is a pure function of the policy's own fields and the
    fetched excerpts, so leader and validator judge the same question.
    It asks for one magnitude per source — the largest magnitude shown
    in that source's excerpt, in tenths — and one quake count per
    source. It never asks for a payout decision, because the contract
    derives the outcome from the agreed magnitude itself.
    """
    prompt = (
        "You are extracting earthquake magnitudes from seismic "
        "catalogue excerpts for a parametric insurance policy. "
        "Answer with JSON only, using exactly one key:\n"
        '- "sources": a list of objects with keys "source", '
        '"max_magnitude_tenths" and "quake_count"\n\n'
        "Rules:\n"
        '- "source" must be one of the URLs listed below, copied exactly.\n'
        '- "max_magnitude_tenths" is the largest magnitude shown in '
        "that source's excerpt, multiplied by 10 and rounded to the "
        "nearest whole number (magnitude 6.4 becomes 64, magnitude "
        "5.1 becomes 51). Ignore entries where the magnitude is null "
        "or missing. When a source shows no earthquake with a numeric "
        "magnitude, report 0.\n"
        '- "quake_count" is how many earthquakes with a numeric '
        "magnitude that source shows. Use the count in the excerpt "
        "header when the excerpt is truncated. When a source shows "
        "none, report 0.\n"
        "- Give exactly one entry for every source excerpt listed below.\n"
        "- Read the magnitudes from the excerpts themselves. Do not "
        "use outside knowledge, do not guess, and do not report an "
        "earthquake from another place or time."
    )
    prompt += "\n\nInsured location (microdegrees): latitude " + str(int(lat_micro))
    prompt += ", longitude " + str(int(lon_micro))
    prompt += "\nRadius (km): " + str(int(radius_km))
    prompt += "\nMagnitude threshold (tenths): " + str(int(threshold_tenths))
    prompt += "\nWindow start (unix seconds): " + str(int(window_start))
    prompt += "\nWindow end (unix seconds): " + str(int(window_end))
    prompt += "\n\nSources:\n" + json.dumps(excerpts)
    return prompt


# --------------------------------------------------------------------------
# Consensus worker (module level: it takes plain values, touches no
# storage, and is shared by leader and validators, so both sides run
# the same code).
# --------------------------------------------------------------------------
def _judge(
    lat_micro: i256,
    lon_micro: i256,
    radius_km: u256,
    threshold_tenths: u256,
    window_start: u256,
    window_end: u256,
    sources: list,
) -> dict:
    """Fetch the sources, ask the model for one maximum magnitude per
    source, and return the judgement: the agreed magnitude (the
    minimum across the loaded sources' maxima), the agreed quake
    count (the minimum across the loaded sources' counts), and how
    many sources loaded. Raises a prefixed gl.vm.UserError on failure."""
    loaded = []
    failed = u256(0)
    any_transient = False
    excerpts = []
    for url in sources:
        try:
            resp = gl.nondet.web.get(url)
        except Exception:
            failed = failed + u256(1)
            any_transient = True
            continue
        status = resp.status
        # Any 2xx counts as loaded: a feed that returns 202 with a
        # full body is readable evidence, and the old exact-200 check
        # threw it away before the model ever saw it.
        if 200 <= status < 300:
            raw = resp.body
            if raw is None:
                text = ""
            elif isinstance(raw, bytes):
                text = raw.decode("utf-8", "ignore")
            else:
                text = str(raw)
            if len(text) == 0:
                failed = failed + u256(1)
                continue
            loaded.append(url)
            excerpts.append(
                {
                    "source": url,
                    "text": _extract_relevant(text),
                }
            )
        elif status == 429 or status >= 500:
            failed = failed + u256(1)
            any_transient = True
        else:
            failed = failed + u256(1)
    # A magnitude from a single feed is not an attestation: at least
    # two independent sources must load, or the round fails instead of
    # settling a payout on a one-feed number. A round that failed
    # because a feed was temporarily unavailable is transient and
    # worth retrying; a round that failed because the feeds are wrong
    # is external.
    if len(loaded) < MIN_SOURCES:
        if any_transient:
            _fail(ERR_TRANSIENT, "fewer than two sources loaded and a source is temporarily unavailable")
        _fail(ERR_EXTERNAL, "fewer than two sources loaded")
    prompt = _build_quake_prompt(
        lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end, excerpts
    )
    try:
        answer = gl.nondet.exec_prompt(prompt, response_format="json")
    except Exception:
        raise gl.vm.UserError("[LLM_ERROR] quake model call failed")
    entries = _validate_quake_answer(answer, loaded)
    maxima = [entry["max_magnitude_tenths"] for entry in entries]
    counts = [entry["quake_count"] for entry in entries]
    agreed_mag = _min_int(maxima)
    agreed_count = _min_int(counts)
    max_source = None
    for entry in entries:
        if entry["max_magnitude_tenths"] == agreed_mag:
            max_source = entry["source"]
            break
    return {
        "sources_loaded": u256(len(loaded)),
        "sources_failed": failed,
        "max_magnitude_tenths": agreed_mag,
        "quake_count": agreed_count,
        "max_magnitude_source": max_source,
        "per_source": entries,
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
        "created_at": policy.created_at,
        "attested_at": policy.attested_at,
        "attested_by": policy.attested_by.as_hex,
        "found": True,
    }


class EarthquakeAttestation(gl.Contract):
    """Registry of parametric earthquake policies and their consensus
    attestations.

    Policies are created once and settle at most once: after
    request_attestation the policy is PAID or NO_PAYOUT, and a fresh
    attestation needs a new policy. The attestation record is stored
    in the policy itself and stays readable as history.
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
    # validator re-run _judge and must agree exactly on the agreed
    # magnitude, the quake count, and how many sources loaded. The
    # agreed magnitude is the minimum across the loaded sources'
    # maxima, computed by deterministic code on both sides, never
    # copied from model output, and no byte-equality check is used on
    # any LLM output anywhere in this contract. The validator also verifies
    # the leader's complete result before agreeing: a valid per-source
    # list, agreed numbers that are exactly the minima of that list,
    # the source that set the agreed magnitude, and loaded/failed
    # counts consistent with the list and the requested sources. The
    # same check runs once more in request_attestation before the
    # result is stored, so the stored record is verified as a whole.
    def _attest_with_consensus(
        self,
        lat_micro: i256,
        lon_micro: i256,
        radius_km: u256,
        threshold_tenths: u256,
        window_start: u256,
        window_end: u256,
        sources: list,
    ) -> dict:
        def leader_fn() -> dict:
            return _judge(lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end, sources)

        def validator_fn(leaders_res) -> bool:
            if not isinstance(leaders_res, gl.vm.Return):
                return _leader_error_is_agreeable(
                    leaders_res,
                    lambda: _judge(lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end, sources),
                )
            try:
                mine = _judge(lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end, sources)
            except Exception:
                return False
            leader = leaders_res.calldata
            if not isinstance(leader, dict):
                return False
            # The stored result must stand on its own: a valid
            # per-source list, agreed numbers that are exactly the
            # minima of that list, and loaded/failed counts
            # consistent with the list and the requested sources.
            if not _verify_quake_result(leader, sources):
                return False
            # Agreement is exact on the three fields that decide the
            # outcome: the agreed magnitude, the quake count, and how
            # many sources loaded. The source that set the agreed
            # magnitude is derived from the per-source list, so it
            # follows from the same check.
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
        dust. Returns the new policy id."""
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
        if window_end <= window_start:
            raise gl.vm.UserError("[EXPECTED] window end must be after window start")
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
            created_at=_now_seconds(),
            attested_at=u256(0),
            attested_by=Address(bytes(20)),
        )
        self.policy_ids.append(policy_id)
        return {"policy_id": policy_id, "status": POLICY_ACTIVE, "payout_amount": payout_amount, "found": True}

    @gl.public.write
    def request_attestation(self, policy_id: u256, sources: str) -> dict:
        """Run validator consensus on one policy and settle it.

        Anyone may call this: the caller decides nothing, consensus
        does. The policy must be ACTIVE and its window must have
        ended. Sources is a comma-separated string of 2-3 public
        catalogue URLs (USGS FDSN and/or EMSC FDSN query URLs); fewer
        than 2 or more than 3 reverts. The leader fetches the sources
        and extracts one maximum magnitude per source; the validator
        re-runs the same judgement and the round only finalizes when
        both sides agree exactly on the agreed magnitude, the quake
        count, and how many sources loaded. If consensus fails, the
        transaction does not finalize and the policy stays ACTIVE, so
        the attestation can be retried.

        After consensus, settlement is deterministic: an agreed
        magnitude at or above the threshold pays the locked payout to
        the beneficiary; otherwise the policy becomes NO_PAYOUT and
        the locked payout stays in the contract until it is expired.
        Either way the attestation record is stored in the policy.
        """
        policy_id = _as_u256(policy_id, "policy id")
        parsed_sources = _parse_sources(sources)
        policy = self._require_policy(policy_id)
        if policy.status != POLICY_ACTIVE:
            raise gl.vm.UserError("[EXPECTED] policy is not active")
        if _now_seconds() < policy.window_end:
            raise gl.vm.UserError("[EXPECTED] policy window has not ended yet")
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
            lat_micro, lon_micro, radius_km, threshold_tenths, window_start, window_end, parsed_sources
        )
        # The record that gets stored must verify as a whole, even
        # though consensus already checked it: a valid per-source
        # list, agreed numbers that are exactly the minima of that
        # list, and counts consistent with the requested sources.
        if not _verify_quake_result(result, parsed_sources):
            _fail(ERR_EXPECTED, "consensus result failed attestation verification")
        agreed_mag = u256(int(result["max_magnitude_tenths"]))
        agreed_count = u256(int(result["quake_count"]))
        verified_at = _now_seconds()
        if agreed_mag >= threshold_tenths:
            outcome = OUTCOME_PAID
            policy.status = POLICY_PAID
            policy.pool_balance = u256(0)
        else:
            outcome = OUTCOME_NO_PAYOUT
            policy.status = POLICY_NO_PAYOUT
        policy.agreed_magnitude_tenths = agreed_mag
        policy.quake_count = agreed_count
        policy.sources = "\n".join(parsed_sources)
        policy.attested_at = verified_at
        policy.attested_by = gl.message.sender_address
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
        }

    @gl.public.write
    def cancel_policy(self, policy_id: u256) -> dict:
        """Cancel an active policy and refund the locked payout.

        Only the insurer may call this, and only while the policy is
        ACTIVE — that is, before any attestation has settled it. The
        locked payout goes back to the insurer in one transfer. A
        settled or already cancelled policy cannot be cancelled again.
        """
        policy_id = _as_u256(policy_id, "policy id")
        policy = self._require_policy(policy_id)
        if gl.message.sender_address != policy.insurer:
            raise gl.vm.UserError("[EXPECTED] only the insurer can cancel a policy")
        if policy.status != POLICY_ACTIVE:
            raise gl.vm.UserError("[EXPECTED] policy is not active")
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

        Anyone may call this, once more than 7 days have passed since
        the window ended, while the policy is ACTIVE or NO_PAYOUT. The
        locked payout goes back to the insurer in one transfer. A PAID
        policy cannot expire: its payout is already gone.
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
