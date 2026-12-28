"""Direct-mode tests for EarthquakeAttestation.

Runs the contract in-process with mocked web and LLM responses
(gltest.direct). Two direct-mode limits shape what is asserted here:

- Value movement is NOT simulated: emit_transfer is a no-op in direct
  mode, so payment is asserted through on-chain state (policy PAID,
  pool_balance, stats total_paid) rather than balances. The Studio
  checklist in DEPLOY_NOTES.md covers verifying the real transfer
  after deploy.
- Only the leader of a consensus round runs; the validator is captured,
  not executed. Agreement and disagreement are tested explicitly with
  vm.run_validator() after (re)registering the LLM mock, which is how
  the validator's view of the catalogues is simulated. On StudioNet a
  disagreeing validator means the round does not finalize and the
  policy stays ACTIVE; in direct mode the leader's settlement is
  already recorded, so the disagreement tests assert
  run_validator() is False rather than re-reading state.

The catalogue sources are bound to the policy: the contract builds
the primary USGS and EMSC query URLs itself from the stored
coordinates, radius, threshold, and window, and request_attestation
takes no URL from the caller. The mocks below are therefore
registered against the exact bound URLs, and one test pins those
URLs character for character. Coverage windows are validated
against the warped current time (at most 366 days long, starting at
most 31 days ahead and at most 31 days ago), settlement closes 30
days after a window ends, and each settled policy records an
evidence digest on itself alone — a later independent policy over
the same place and window settles on the same digest.

Every test body runs inside `with vm.activate():`. The context
manager's exit evicts the SDK modules, which resets the runner's
one-contract-per-process registration — without it, the second
deploy_contract in the same pytest process fails with
"only one contract is allowed".
"""

import json
import re
from pathlib import Path

from gltest.direct import VMContext, create_address, deploy_contract

from tests.direct.conftest import to_hex

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "contracts" / "EarthquakeAttestation.py"
EXAMPLES = Path(__file__).resolve().parents[2] / "examples"

ONE_GEN = 10**18

# 2026-12-07T00:00:00Z. Windows are chosen against this warp time.
WARP = "2026-12-07T00:00:00Z"
WINDOW_START = 1796083200  # 2026-12-01T00:00:00Z
WINDOW_END = 1796169600  # 2026-12-02T00:00:00Z, ended 5 days before warp
FUTURE_START = 1796515200  # 2026-12-06T00:00:00Z, already started at warp
FUTURE_END = 1796688000  # 2026-12-08T00:00:00Z
LATER_START = 1796860800  # 2026-12-10T00:00:00Z, after warp
LATER_END = 1796947200  # 2026-12-11T00:00:00Z
OLD_START = 1795132800  # 2026-11-20T00:00:00Z
OLD_END = 1795219200  # 2026-11-21T00:00:00Z, ended 16 days before warp
VERY_OLD_START = 1790812800  # 2026-10-01T00:00:00Z, started 67 days before warp: stale
VERY_OLD_END = 1790899200  # 2026-10-02T00:00:00Z
RECENT_END = 1796428800  # 2026-12-05T00:00:00Z, under 7 days before warp

LAT_TAIWAN = 23819000
LON_TAIWAN = 121562000


def _bound_urls(start_iso, end_iso, minmagnitude="4.0", lat="23.819", lon="121.562",
                radius=100, maxradius="0.900"):
    """The two bound catalogue URLs the contract builds for a policy,
    in fixed order: USGS FDSN first, EMSC FDSN second. Defaults match
    the default test policy (Taiwan, radius 100 km, threshold 60, so
    the bound minimum-magnitude filter is 4.0)."""
    usgs = (
        "https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson"
        "&starttime=" + start_iso + "&endtime=" + end_iso
        + "&minmagnitude=" + minmagnitude
        + "&latitude=" + lat + "&longitude=" + lon
        + "&maxradiuskm=" + str(radius)
    )
    emsc = (
        "https://www.seismicportal.eu/fdsnws/event/1/query?format=json"
        "&starttime=" + start_iso + "&endtime=" + end_iso
        + "&minmagnitude=" + minmagnitude
        + "&latitude=" + lat + "&longitude=" + lon
        + "&maxradius=" + maxradius
    )
    return usgs, emsc


URL_USGS, URL_EMSC = _bound_urls("2026-12-01T00:00:00", "2026-12-02T00:00:00")
OLD_USGS, OLD_EMSC = _bound_urls("2026-11-20T00:00:00", "2026-11-21T00:00:00")


def _fixture(name):
    return (EXAMPLES / name).read_text()


def _feed(*magnitudes):
    """A minimal catalogue body with one "mag" entry per magnitude,
    in the order given."""
    features = ",".join(
        '{"type":"Feature","properties":{"mag":' + str(mag) + ',"place":"Test"}}'
        for mag in magnitudes
    )
    return '{"type":"FeatureCollection","features":[' + features + "]}"


def _answer(*entries):
    """One mocked model answer: (url, max_magnitude_raw token)*."""
    return {
        "sources": [
            {"source": url, "max_magnitude_raw": raw} for url, raw in entries
        ]
    }


def _setup():
    """Fresh VM warped to a fixed time."""
    vm = VMContext()
    vm.warp(WARP)
    return vm


def _deploy(vm):
    """Deploy the contract and mint test addresses.

    Addresses must be created AFTER deploy: create_address imports
    Address from the genlayer SDK, which only becomes importable once
    deploy_contract has put the SDK on sys.path. Created earlier, it
    silently falls back to raw bytes, which the contract's Address
    storage rejects.
    """
    contract = deploy_contract(CONTRACT_PATH, vm)
    insurer = create_address("insurer")
    beneficiary = create_address("beneficiary")
    stranger = create_address("stranger")
    return contract, insurer, beneficiary, stranger


def _create_policy(
    contract,
    vm,
    insurer,
    beneficiary,
    lat=LAT_TAIWAN,
    lon=LON_TAIWAN,
    radius=100,
    threshold=60,
    payout_gen=5,
    window_start=WINDOW_START,
    window_end=WINDOW_END,
    value=None,
):
    vm.sender = insurer
    vm.value = payout_gen * ONE_GEN if value is None else value
    policy_id = contract.create_policy(
        lat, lon, radius, threshold, payout_gen, window_start, window_end, beneficiary
    )["policy_id"]
    vm.value = 0
    return policy_id


def _mock_attest(vm, bodies, answer, statuses=None):
    """Register catalogue bodies and one LLM quake answer for a round.

    bodies maps URL -> body string. statuses optionally maps URL ->
    HTTP status (default 200).
    """
    vm.clear_mocks()
    statuses = statuses or {}
    for url, body in bodies.items():
        vm.mock_web(re.escape(url), {"status": statuses.get(url, 200), "body": body})
    vm.mock_llm("transcribing earthquake magnitudes", json.dumps(answer))


def _attest(contract, policy_id):
    # Anyone may call; the caller only sets vm.sender beforehand and is
    # recorded as attested_by. No URL is supplied: the sources are
    # bound to the policy.
    return contract.request_attestation(policy_id)


# -- create_policy -------------------------------------------------------


def test_create_policy_stores_policy():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        policy_id = _create_policy(contract, vm, insurer, beneficiary)

        assert policy_id == 1
        policy = contract.get_policy(1)
        assert policy["insurer"] == to_hex(insurer)
        assert policy["beneficiary"] == to_hex(beneficiary)
        assert policy["lat_micro"] == LAT_TAIWAN
        assert policy["lon_micro"] == LON_TAIWAN
        assert policy["radius_km"] == 100
        assert policy["threshold_tenths"] == 60
        assert policy["payout_amount"] == 5 * ONE_GEN
        assert policy["pool_balance"] == 5 * ONE_GEN
        assert policy["window_start"] == WINDOW_START
        assert policy["window_end"] == WINDOW_END
        assert policy["status"] == "ACTIVE"
        assert policy["agreed_magnitude_tenths"] == 0
        assert policy["quake_count"] == 0
        assert policy["sources"] == []
        assert policy["evidence_digest"] == ""
        assert policy["has_observation"] is False
        assert policy["attempts"] == 0
        assert policy["created_at"] > 0
        assert policy["attested_at"] == 0


def test_create_policy_accepts_negative_coordinates():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        # Southern hemisphere: Santiago, Chile, -33.68, -70.66.
        policy_id = _create_policy(contract, vm, insurer, beneficiary, lat=-33680000, lon=-70660000)

        assert policy_id == 1
        policy = contract.get_policy(1)
        assert policy["lat_micro"] == -33680000
        assert policy["lon_micro"] == -70660000


def test_create_policy_rejects_value_mismatch():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        vm.sender = insurer
        vm.value = 4 * ONE_GEN
        with vm.expect_revert("[EXPECTED] locked value must equal the payout amount"):
            contract.create_policy(
                LAT_TAIWAN, LON_TAIWAN, 100, 60, 5, WINDOW_START, WINDOW_END, beneficiary
            )
        vm.value = 0
        assert contract.stats()["policies"] == 0


def test_create_policy_rejects_zero_payout():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        vm.sender = insurer
        vm.value = 0
        with vm.expect_revert("[EXPECTED] payout must be greater than zero"):
            contract.create_policy(
                LAT_TAIWAN, LON_TAIWAN, 100, 60, 0, WINDOW_START, WINDOW_END, beneficiary
            )
        vm.value = 0


def test_create_policy_rejects_threshold_out_of_range():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        for bad_threshold in (29, 96):
            vm.sender = insurer
            vm.value = 5 * ONE_GEN
            with vm.expect_revert("[EXPECTED] magnitude threshold must be between 30 and 95 tenths"):
                contract.create_policy(
                    LAT_TAIWAN, LON_TAIWAN, 100, bad_threshold, 5, WINDOW_START, WINDOW_END, beneficiary
                )
            vm.value = 0
        assert contract.stats()["policies"] == 0


def test_create_policy_rejects_window_order():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        vm.sender = insurer
        vm.value = 5 * ONE_GEN
        with vm.expect_revert("[EXPECTED] window end must be after window start"):
            contract.create_policy(
                LAT_TAIWAN, LON_TAIWAN, 100, 60, 5, WINDOW_END, WINDOW_START, beneficiary
            )
        with vm.expect_revert("[EXPECTED] window end must be after window start"):
            contract.create_policy(
                LAT_TAIWAN, LON_TAIWAN, 100, 60, 5, WINDOW_START, WINDOW_START, beneficiary
            )
        vm.value = 0


def test_create_policy_rejects_bad_location_and_radius():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        vm.sender = insurer
        vm.value = 5 * ONE_GEN
        with vm.expect_revert("[EXPECTED] latitude must be between -90000000 and 90000000 microdegrees"):
            contract.create_policy(
                90000001, LON_TAIWAN, 100, 60, 5, WINDOW_START, WINDOW_END, beneficiary
            )
        with vm.expect_revert("[EXPECTED] longitude must be between -180000000 and 180000000 microdegrees"):
            contract.create_policy(
                LAT_TAIWAN, -180000001, 100, 60, 5, WINDOW_START, WINDOW_END, beneficiary
            )
        with vm.expect_revert("[EXPECTED] radius must be between 1 and 1000 km"):
            contract.create_policy(
                LAT_TAIWAN, LON_TAIWAN, 0, 60, 5, WINDOW_START, WINDOW_END, beneficiary
            )
        with vm.expect_revert("[EXPECTED] radius must be between 1 and 1000 km"):
            contract.create_policy(
                LAT_TAIWAN, LON_TAIWAN, 1001, 60, 5, WINDOW_START, WINDOW_END, beneficiary
            )
        vm.value = 0


def test_create_policy_rejects_zero_beneficiary():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        vm.sender = insurer
        vm.value = 5 * ONE_GEN
        with vm.expect_revert("[EXPECTED] beneficiary must not be the zero address"):
            contract.create_policy(
                LAT_TAIWAN, LON_TAIWAN, 100, 60, 5, WINDOW_START, WINDOW_END, 0
            )
        vm.value = 0


# -- request_attestation: preconditions -----------------------------------


def test_request_attestation_before_window_end_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=FUTURE_START, window_end=FUTURE_END
        )

        with vm.expect_revert("[EXPECTED] policy window has not ended yet"):
            _attest(contract, 1)
        assert contract.get_policy(1)["status"] == "ACTIVE"


def test_request_attestation_unknown_policy_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)

        with vm.expect_revert("[EXPECTED] policy does not exist"):
            _attest(contract, 999)
        assert contract.get_policy(1)["status"] == "ACTIVE"


# -- bound sources ---------------------------------------------------------


def test_bound_sources_are_contract_built():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4")),
        )

        result = _attest(contract, 1)

        assert result["status"] == "PAID"
        # The stored sources are exactly the two contract-built bound
        # URLs, USGS first and EMSC second, with the policy's own
        # coordinates, radius, window, and magnitude filter.
        assert contract.get_policy(1)["sources"] == [
            "https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson"
            "&starttime=2026-12-01T00:00:00&endtime=2026-12-02T00:00:00"
            "&minmagnitude=4.0&latitude=23.819&longitude=121.562&maxradiuskm=100",
            "https://www.seismicportal.eu/fdsnws/event/1/query?format=json"
            "&starttime=2026-12-01T00:00:00&endtime=2026-12-02T00:00:00"
            "&minmagnitude=4.0&latitude=23.819&longitude=121.562&maxradius=0.900",
        ]


def test_altered_source_cannot_force_settlement():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        # An old window, so a below-threshold reading finalizes.
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )
        # A caller-controlled feed showing a huge quake exists, but
        # the contract never reads it: settlement comes only from
        # the bound catalogues, which show a quiet window.
        altered = "https://example.org/fake-catalogue.json"
        _mock_attest(
            vm,
            {
                OLD_USGS: _fixture("usgs-quiet.json"),
                OLD_EMSC: _fixture("usgs-quiet.json"),
                altered: _feed("9.5"),
            },
            _answer((OLD_USGS, "null"), (OLD_EMSC, "null")),
        )

        result = _attest(contract, 1)

        assert result["status"] == "NO_PAYOUT"
        assert result["agreed_magnitude_tenths"] == 0
        policy = contract.get_policy(1)
        assert policy["sources"] == [OLD_USGS, OLD_EMSC]
        assert policy["pool_balance"] == 5 * ONE_GEN


def test_one_bound_source_failing_fails_closed():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)

        # USGS temporarily unavailable: no settlement, even though
        # EMSC loads and shows a qualifying quake.
        _mock_attest(
            vm,
            {URL_USGS: "", URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_EMSC, "6.4")),
            statuses={URL_USGS: 503},
        )
        with vm.expect_revert("[TRANSIENT] primary USGS catalogue is temporarily unavailable"):
            _attest(contract, 1)
        assert contract.get_policy(1)["status"] == "ACTIVE"
        assert contract.get_policy(1)["attempts"] == 0

        # EMSC answering 404: also no settlement.
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: ""},
            _answer((URL_USGS, "6.4")),
            statuses={URL_EMSC: 404},
        )
        with vm.expect_revert("[EXTERNAL] EMSC catalogue request failed with status 404"):
            _attest(contract, 1)
        assert contract.get_policy(1)["status"] == "ACTIVE"

        # An empty body on a 200 (the mock default) from a bound
        # source fails closed too: that status promises a document,
        # so a missing one is malformed, not a quiet window. The
        # 204 no-data answer is the legitimate empty reply and is
        # covered by the 204 tests below.
        _mock_attest(
            vm,
            {URL_USGS: "", URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_EMSC, "6.4")),
        )
        with vm.expect_revert("[EXTERNAL] primary USGS catalogue returned an empty response"):
            _attest(contract, 1)
        assert contract.get_policy(1)["status"] == "ACTIVE"
        assert contract.get_policy(1)["pool_balance"] == 5 * ONE_GEN


# -- complete-evidence extraction: deterministic JSON parsing --------------


def test_qualifying_event_beyond_entry_40_is_not_missed():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        # 45 events per catalogue; the first 40 are all M4.5 and the
        # qualifying M7.4 sits at entry 41. A truncated excerpt would
        # miss it; the complete parse cannot.
        magnitudes = ["4.5"] * 40 + ["7.4"] + ["4.5"] * 4
        body = _feed(*magnitudes)
        _mock_attest(
            vm,
            {URL_USGS: body, URL_EMSC: body},
            _answer((URL_USGS, "7.4"), (URL_EMSC, "7.4")),
        )

        result = _attest(contract, 1)

        assert result["status"] == "PAID"
        assert result["agreed_magnitude_tenths"] == 74
        assert result["quake_count"] == 45
        assert contract.get_policy(1)["pool_balance"] == 0


def test_forty_m5_1_entries_before_m7_4_are_not_missed():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        # Threshold M6.0 (the default policy). Each catalogue lists
        # forty M5.1 events and only then the qualifying M7.4, as
        # entry 41. Reading just the head of the feed would settle
        # this as no payout; the complete deterministic parse of
        # every feature cannot miss it.
        _create_policy(contract, vm, insurer, beneficiary, threshold=60)
        body = _feed(*(["5.1"] * 40 + ["7.4"]))
        _mock_attest(
            vm,
            {URL_USGS: body, URL_EMSC: body},
            _answer((URL_USGS, "7.4"), (URL_EMSC, "7.4")),
        )

        result = _attest(contract, 1)

        assert result["status"] == "PAID"
        assert result["outcome"] == "PAID"
        assert result["agreed_magnitude_tenths"] == 74
        assert result["quake_count"] == 41
        assert contract.get_policy(1)["pool_balance"] == 0


def test_malformed_catalogue_json_fails_closed():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        answer = _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4"))
        good_usgs = _fixture("usgs-m6.4.json")
        good_emsc = _fixture("emsc-m6.4.json")

        # A body that is not JSON at all.
        _mock_attest(vm, {URL_USGS: "this is not json", URL_EMSC: good_emsc}, answer)
        with vm.expect_revert(
            "[EXTERNAL] primary USGS catalogue response is malformed (not valid JSON)"
        ):
            _attest(contract, 1)

        # "features" that is not a list.
        _mock_attest(vm, {URL_USGS: good_usgs, URL_EMSC: '{"features":{}}'}, answer)
        with vm.expect_revert(
            '[EXTERNAL] EMSC catalogue response is malformed ("features" is not a list)'
        ):
            _attest(contract, 1)

        # A magnitude printed as a string is not a numeric magnitude,
        # however numeric it looks.
        _mock_attest(vm, {URL_USGS: _feed('"7.4"'), URL_EMSC: good_emsc}, answer)
        with vm.expect_revert(
            "[EXTERNAL] primary USGS catalogue response is malformed "
            "(feature 1 magnitude is not a number)"
        ):
            _attest(contract, 1)

        # A feature with no magnitude at all, and one whose magnitude
        # is a boolean: neither is a number or null.
        _mock_attest(
            vm,
            {URL_USGS: good_usgs, URL_EMSC: '{"features":[{"properties":{}}]}'},
            answer,
        )
        with vm.expect_revert(
            "[EXTERNAL] EMSC catalogue response is malformed "
            "(feature 1 has no magnitude)"
        ):
            _attest(contract, 1)
        _mock_attest(
            vm,
            {URL_USGS: '{"features":[{"properties":{"mag":true}}]}', URL_EMSC: good_emsc},
            answer,
        )
        with vm.expect_revert(
            "[EXTERNAL] primary USGS catalogue response is malformed "
            "(feature 1 magnitude is not a number)"
        ):
            _attest(contract, 1)

        # Nothing settled on any of those feeds, and no attempt was
        # recorded: the policy is still ACTIVE with the funds locked.
        policy = contract.get_policy(1)
        assert policy["status"] == "ACTIVE"
        assert policy["attempts"] == 0
        assert policy["pool_balance"] == 5 * ONE_GEN

        # Once both catalogues answer with well-formed JSON again,
        # the retry settles normally.
        _mock_attest(vm, {URL_USGS: good_usgs, URL_EMSC: good_emsc}, answer)
        result = _attest(contract, 1)
        assert result["status"] == "PAID"
        assert result["agreed_magnitude_tenths"] == 64


def test_magnitude_outside_features_is_ignored():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )
        # A "mag" in the metadata and another inside a place-name
        # string are not event magnitudes: only
        # features[].properties.mag counts, so this feed's maximum
        # is M5.1 with one event, not M9.9.
        body = (
            '{"metadata":{"mag":9.9},"features":['
            '{"properties":{"mag":5.1,"place":"\\"mag\\": 9.9"}}]}'
        )
        _mock_attest(
            vm,
            {OLD_USGS: body, OLD_EMSC: body},
            _answer((OLD_USGS, "5.1"), (OLD_EMSC, "5.1")),
        )

        result = _attest(contract, 1)

        assert result["status"] == "NO_PAYOUT"
        assert result["agreed_magnitude_tenths"] == 51
        assert result["quake_count"] == 1


def test_parse_counts_only_numeric_magnitudes():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )
        # Null magnitudes are not events with a magnitude.
        body = (
            '{"features":['
            '{"properties":{"mag":null}},'
            '{"properties":{"mag":5.1}},'
            '{"properties":{"mag":null}}]}'
        )
        _mock_attest(
            vm,
            {OLD_USGS: body, OLD_EMSC: body},
            _answer((OLD_USGS, "5.1"), (OLD_EMSC, "5.1")),
        )

        result = _attest(contract, 1)

        assert result["status"] == "NO_PAYOUT"
        assert result["agreed_magnitude_tenths"] == 51
        assert result["quake_count"] == 1


# -- request_attestation: settlement --------------------------------------


def test_attestation_paid_path():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4")),
        )

        result = _attest(contract, 1)

        assert result["policy_id"] == 1
        assert result["status"] == "PAID"
        assert result["outcome"] == "PAID"
        assert result["agreed_magnitude_tenths"] == 64
        assert result["quake_count"] == 2
        assert result["sources_loaded"] == 2
        assert result["sources_failed"] == 0
        assert result["attempts"] == 1
        assert len(result["evidence_digest"]) == 64

        policy = contract.get_policy(1)
        assert policy["status"] == "PAID"
        assert policy["agreed_magnitude_tenths"] == 64
        assert policy["quake_count"] == 2
        assert policy["sources"] == [URL_USGS, URL_EMSC]
        assert policy["evidence_digest"] == result["evidence_digest"]
        assert policy["has_observation"] is True
        assert policy["attested_at"] > 0
        assert policy["attested_by"] == to_hex(insurer)
        # The pool is zeroed: the payout moved to the beneficiary.
        assert policy["pool_balance"] == 0
        stats = contract.stats()
        assert stats["paid"] == 1
        assert stats["total_paid"] == 5 * ONE_GEN


def test_attestation_threshold_boundary_pays():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=60)
        body = _feed("6.0", "5.1")
        _mock_attest(
            vm,
            {URL_USGS: body, URL_EMSC: body},
            _answer((URL_USGS, "6.0"), (URL_EMSC, "6.0")),
        )

        result = _attest(contract, 1)

        # Exactly at the threshold pays.
        assert result["status"] == "PAID"
        assert result["agreed_magnitude_tenths"] == 60
        assert contract.get_policy(1)["pool_balance"] == 0


def test_attestation_no_payout_path():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        # An old window: past the finalize wait, so a below-threshold
        # reading settles as NO_PAYOUT.
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )
        _mock_attest(
            vm,
            {OLD_USGS: _fixture("usgs-m5.1.json"), OLD_EMSC: _fixture("emsc-m5.1.json")},
            _answer((OLD_USGS, "5.1"), (OLD_EMSC, "5.1")),
        )

        result = _attest(contract, 1)

        assert result["status"] == "NO_PAYOUT"
        assert result["outcome"] == "NO_PAYOUT"
        assert result["agreed_magnitude_tenths"] == 51
        assert result["quake_count"] == 2

        policy = contract.get_policy(1)
        assert policy["status"] == "NO_PAYOUT"
        assert policy["agreed_magnitude_tenths"] == 51
        assert policy["attested_at"] > 0
        # The funds stay locked in the policy.
        assert policy["pool_balance"] == 5 * ONE_GEN
        stats = contract.stats()
        assert stats["no_payout"] == 1
        assert stats["paid"] == 0
        assert stats["total_paid"] == 0


def test_attestation_quiet_window_is_no_payout():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )
        _mock_attest(
            vm,
            {OLD_USGS: _fixture("usgs-quiet.json"), OLD_EMSC: _fixture("usgs-quiet.json")},
            _answer((OLD_USGS, "null"), (OLD_EMSC, "null")),
        )

        result = _attest(contract, 1)

        assert result["status"] == "NO_PAYOUT"
        assert result["agreed_magnitude_tenths"] == 0
        assert result["quake_count"] == 0
        assert contract.get_policy(1)["pool_balance"] == 5 * ONE_GEN


def test_204_no_data_quiet_window_observed_then_no_payout():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        # Window ended 5 days before warp: inside the finalize wait.
        _create_policy(contract, vm, insurer, beneficiary)
        # A quiet window as the live catalogues answer it: USGS
        # returns 200 with an empty feature list, EMSC returns
        # 204 No Content with an empty body — in FDSN semantics
        # that is the catalogue's legitimate "no events" answer,
        # not a fetch failure.
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-quiet.json"), URL_EMSC: ""},
            _answer((URL_USGS, "null"), (URL_EMSC, "null")),
            statuses={URL_EMSC: 204},
        )

        result = _attest(contract, 1)

        # Recorded as an observation, exactly like a 200 empty
        # feature list from both sources.
        assert result["outcome"] == "OBSERVED"
        assert result["status"] == "ACTIVE"
        assert result["agreed_magnitude_tenths"] == 0
        assert result["quake_count"] == 0
        policy = contract.get_policy(1)
        assert policy["status"] == "ACTIVE"
        assert policy["has_observation"] is True
        assert policy["pool_balance"] == 5 * ONE_GEN

        # Past window end + 7 days, the same pair of answers
        # finalizes as NO_PAYOUT: a quiet window can reach a
        # terminal state instead of failing closed forever.
        vm.warp("2026-12-10T00:00:00Z")
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-quiet.json"), URL_EMSC: ""},
            _answer((URL_USGS, "null"), (URL_EMSC, "null")),
            statuses={URL_EMSC: 204},
        )
        result = _attest(contract, 1)

        assert result["outcome"] == "NO_PAYOUT"
        assert result["status"] == "NO_PAYOUT"
        assert result["agreed_magnitude_tenths"] == 0
        assert result["quake_count"] == 0
        assert contract.get_policy(1)["pool_balance"] == 5 * ONE_GEN


def test_204_empty_source_pulls_min_to_zero():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )
        # The primary USGS catalogue answers 204 (no events) while
        # EMSC lists a qualifying M6.4. The empty source is a real
        # reading of zero, so the agreed minimum is 0 and one
        # catalogue alone cannot trigger a payout.
        _mock_attest(
            vm,
            {OLD_USGS: "", OLD_EMSC: _fixture("emsc-m6.4.json")},
            _answer((OLD_USGS, "null"), (OLD_EMSC, "6.4")),
            statuses={OLD_USGS: 204},
        )

        result = _attest(contract, 1)

        assert result["status"] == "NO_PAYOUT"
        assert result["agreed_magnitude_tenths"] == 0
        assert result["quake_count"] == 0
        policy = contract.get_policy(1)
        assert policy["status"] == "NO_PAYOUT"
        assert policy["pool_balance"] == 5 * ONE_GEN
        assert contract.stats()["paid"] == 0
        assert contract.stats()["total_paid"] == 0


def test_attestation_min_across_sources_rules():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )
        _mock_attest(
            vm,
            {OLD_USGS: _fixture("usgs-m6.4.json"), OLD_EMSC: _fixture("emsc-m5.1.json")},
            # USGS reads 6.4, EMSC reads 5.1: the minimum, 5.1, decides.
            _answer((OLD_USGS, "6.4"), (OLD_EMSC, "5.1")),
        )

        result = _attest(contract, 1)

        assert result["status"] == "NO_PAYOUT"
        assert result["agreed_magnitude_tenths"] == 51
        assert contract.get_policy(1)["pool_balance"] == 5 * ONE_GEN


def test_below_threshold_observation_then_finalize():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        # Window ended 5 days before warp: inside the finalize wait.
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m5.1.json"), URL_EMSC: _fixture("emsc-m5.1.json")},
            _answer((URL_USGS, "5.1"), (URL_EMSC, "5.1")),
        )

        result = _attest(contract, 1)

        # Only an observation: still ACTIVE, funds still locked.
        assert result["outcome"] == "OBSERVED"
        assert result["status"] == "ACTIVE"
        assert result["attempts"] == 1
        policy = contract.get_policy(1)
        assert policy["status"] == "ACTIVE"
        assert policy["agreed_magnitude_tenths"] == 51
        assert policy["has_observation"] is True
        assert policy["attested_at"] == 0
        assert policy["pool_balance"] == 5 * ONE_GEN

        # Past window end + 7 days, the same reading finalizes.
        vm.warp("2026-12-10T00:00:00Z")
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m5.1.json"), URL_EMSC: _fixture("emsc-m5.1.json")},
            _answer((URL_USGS, "5.1"), (URL_EMSC, "5.1")),
        )
        result = _attest(contract, 1)

        assert result["outcome"] == "NO_PAYOUT"
        assert result["status"] == "NO_PAYOUT"
        assert result["attempts"] == 2
        assert contract.get_policy(1)["attested_at"] > 0
        assert contract.get_policy(1)["pool_balance"] == 5 * ONE_GEN


def test_observation_then_revised_feed_pays():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m5.1.json"), URL_EMSC: _fixture("emsc-m5.1.json")},
            _answer((URL_USGS, "5.1"), (URL_EMSC, "5.1")),
        )
        assert _attest(contract, 1)["outcome"] == "OBSERVED"
        assert contract.get_policy(1)["status"] == "ACTIVE"

        # The catalogues revise the event upward; the retry pays.
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4")),
        )
        result = _attest(contract, 1)

        assert result["outcome"] == "PAID"
        assert result["status"] == "PAID"
        assert result["attempts"] == 2
        assert contract.get_policy(1)["pool_balance"] == 0
        assert contract.stats()["total_paid"] == 5 * ONE_GEN


def test_double_attestation_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4")),
        )
        _attest(contract, 1)

        with vm.expect_revert("[EXPECTED] policy is not active"):
            _attest(contract, 1)


def test_attestation_after_no_payout_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )
        _mock_attest(
            vm,
            {OLD_USGS: _fixture("usgs-m5.1.json"), OLD_EMSC: _fixture("emsc-m5.1.json")},
            _answer((OLD_USGS, "5.1"), (OLD_EMSC, "5.1")),
        )
        _attest(contract, 1)
        assert contract.get_policy(1)["status"] == "NO_PAYOUT"

        with vm.expect_revert("[EXPECTED] policy is not active"):
            _attest(contract, 1)


# -- consensus agreement -------------------------------------------------


def test_validator_agrees_with_leader():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4")),
        )
        _attest(contract, 1)

        # Replays the captured validator with the same mocks.
        assert vm.run_validator() is True


def test_validator_disagrees_on_magnitude():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4")),
        )
        _attest(contract, 1)

        # The validator's EMSC feed was revised down to 6.3.
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _feed("6.3", "5.1")},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.3")),
        )

        assert vm.run_validator() is False


def test_validator_disagrees_on_quake_count():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4")),
        )
        _attest(contract, 1)

        # The validator counts three quakes on both feeds, not two.
        body = _feed("6.4", "5.1", "4.5")
        _mock_attest(
            vm,
            {URL_USGS: body, URL_EMSC: body},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4")),
        )

        assert vm.run_validator() is False


def test_validator_disagrees_when_a_source_fails_for_it():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4")),
        )
        _attest(contract, 1)

        # The validator sees the EMSC catalogue as gone, so its round
        # fails closed where the leader's succeeded.
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: ""},
            _answer((URL_USGS, "6.4")),
            statuses={URL_EMSC: 404},
        )

        assert vm.run_validator() is False


# -- malformed model answers ---------------------------------------------


def test_bad_model_answers_are_llm_errors():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        bodies = {
            URL_USGS: _fixture("usgs-m6.4.json"),
            URL_EMSC: _fixture("emsc-m6.4.json"),
        }

        # The answer is not a JSON object at all.
        _mock_attest(vm, bodies, "not an object")
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(contract, 1)

        # No sources list.
        _mock_attest(vm, bodies, {"max_magnitude_tenths": 64})
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(contract, 1)

        # A magnitude token that is not a string.
        _mock_attest(vm, bodies, {"sources": [{"source": URL_USGS, "max_magnitude_raw": 6.4}, {"source": URL_EMSC, "max_magnitude_raw": "6.4"}]})
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(contract, 1)

        # A transcribed maximum below the catalogue's true maximum:
        # the complete parse knows better, so the round fails closed.
        _mock_attest(vm, bodies, _answer((URL_USGS, "5.1"), (URL_EMSC, "6.4")))
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(contract, 1)

        # A transcribed maximum above anything in the catalogue.
        _mock_attest(vm, bodies, _answer((URL_USGS, "9.9"), (URL_EMSC, "6.4")))
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(contract, 1)

        # "null" where the catalogue does show magnitudes.
        _mock_attest(vm, bodies, _answer((URL_USGS, "null"), (URL_EMSC, "6.4")))
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(contract, 1)

        # No entry for a bound source.
        _mock_attest(vm, bodies, _answer((URL_USGS, "6.4")))
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(contract, 1)

        # An entry for a source that is not bound is dropped, so the
        # bound source is still missing its entry.
        _mock_attest(
            vm,
            bodies,
            {"sources": [{"source": URL_USGS, "max_magnitude_raw": "6.4"}, {"source": "https://example.org/feed.json", "max_magnitude_raw": "6.4"}]},
        )
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(contract, 1)

        assert contract.get_policy(1)["status"] == "ACTIVE"
        assert contract.get_policy(1)["attempts"] == 0


def test_model_reporting_magnitude_on_quiet_feed_is_llm_error():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )
        _mock_attest(
            vm,
            {OLD_USGS: _fixture("usgs-quiet.json"), OLD_EMSC: _fixture("usgs-quiet.json")},
            _answer((OLD_USGS, "7.4"), (OLD_EMSC, "null")),
        )

        with vm.expect_revert("[LLM_ERROR]"):
            _attest(contract, 1)
        assert contract.get_policy(1)["status"] == "ACTIVE"


# -- cancel_policy ---------------------------------------------------------


def test_cancel_policy_before_coverage_starts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=LATER_START, window_end=LATER_END
        )

        vm.sender = insurer
        result = contract.cancel_policy(1)

        assert result["status"] == "CANCELLED"
        assert result["refunded"] == 5 * ONE_GEN
        policy = contract.get_policy(1)
        assert policy["status"] == "CANCELLED"
        assert policy["pool_balance"] == 0


def test_cancel_policy_after_coverage_starts_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        # Default window started 2026-12-01, before the warp: coverage
        # is already under way, so the insurer cannot pull it back.
        _create_policy(contract, vm, insurer, beneficiary)

        vm.sender = insurer
        with vm.expect_revert("[EXPECTED] policy cannot be cancelled once coverage has started"):
            contract.cancel_policy(1)
        assert contract.get_policy(1)["status"] == "ACTIVE"
        assert contract.get_policy(1)["pool_balance"] == 5 * ONE_GEN


def test_cancel_policy_only_by_insurer():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=LATER_START, window_end=LATER_END
        )

        vm.sender = stranger
        with vm.expect_revert("[EXPECTED] only the insurer can cancel a policy"):
            contract.cancel_policy(1)
        vm.sender = beneficiary
        with vm.expect_revert("[EXPECTED] only the insurer can cancel a policy"):
            contract.cancel_policy(1)
        assert contract.get_policy(1)["status"] == "ACTIVE"


def test_cancel_policy_after_settlement_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4")),
        )
        _attest(contract, 1)
        assert contract.get_policy(1)["status"] == "PAID"

        vm.sender = insurer
        with vm.expect_revert("[EXPECTED] policy is not active"):
            contract.cancel_policy(1)


def test_cancel_policy_twice_and_unknown_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=LATER_START, window_end=LATER_END
        )

        vm.sender = insurer
        contract.cancel_policy(1)
        with vm.expect_revert("[EXPECTED] policy is not active"):
            contract.cancel_policy(1)
        with vm.expect_revert("[EXPECTED] policy does not exist"):
            contract.cancel_policy(999)


# -- expire_policy ---------------------------------------------------------


def test_expire_policy_happy_path():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        # More than 30 days past the 2026-12-02 window end: settlement
        # has closed and expiry is open.
        vm.warp("2027-01-05T00:00:00Z")

        vm.sender = stranger
        result = contract.expire_policy(1)

        assert result["status"] == "EXPIRED"
        assert result["refunded"] == 5 * ONE_GEN
        policy = contract.get_policy(1)
        assert policy["status"] == "EXPIRED"
        assert policy["pool_balance"] == 0


def test_expire_policy_after_no_payout():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )
        _mock_attest(
            vm,
            {OLD_USGS: _fixture("usgs-m5.1.json"), OLD_EMSC: _fixture("emsc-m5.1.json")},
            _answer((OLD_USGS, "5.1"), (OLD_EMSC, "5.1")),
        )
        _attest(contract, 1)
        assert contract.get_policy(1)["status"] == "NO_PAYOUT"
        # Past window end (2026-11-21) + 30 days.
        vm.warp("2026-12-23T00:00:00Z")

        vm.sender = stranger
        result = contract.expire_policy(1)

        assert result["status"] == "EXPIRED"
        assert result["refunded"] == 5 * ONE_GEN
        assert contract.get_policy(1)["pool_balance"] == 0


def test_expire_policy_too_early_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=WINDOW_START, window_end=RECENT_END
        )
        # Even the old window (ended 16 days before warp) cannot
        # expire yet: expiry opens 30 days after the window ends, so
        # the finalize window is never cut off.
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )

        vm.sender = stranger
        with vm.expect_revert("[EXPECTED] policy cannot expire yet"):
            contract.expire_policy(1)
        with vm.expect_revert("[EXPECTED] policy cannot expire yet"):
            contract.expire_policy(2)
        assert contract.get_policy(1)["status"] == "ACTIVE"
        assert contract.get_policy(2)["status"] == "ACTIVE"


def test_expire_paid_or_cancelled_policy_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=LATER_START, window_end=LATER_END
        )
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4")),
        )
        _attest(contract, 1)
        assert contract.get_policy(1)["status"] == "PAID"

        vm.sender = insurer
        contract.cancel_policy(2)
        assert contract.get_policy(2)["status"] == "CANCELLED"

        vm.sender = stranger
        with vm.expect_revert("[EXPECTED] policy cannot expire in its current status"):
            contract.expire_policy(1)
        with vm.expect_revert("[EXPECTED] policy cannot expire in its current status"):
            contract.expire_policy(2)
        with vm.expect_revert("[EXPECTED] policy does not exist"):
            contract.expire_policy(999)



# -- evidence digest, window validity, primary source --------------------


def test_later_independent_policy_settles_on_same_digest():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        # Two independent policies over the same place, radius,
        # threshold, and window. They differ in beneficiary and
        # payout, which are not digest inputs.
        _create_policy(contract, vm, insurer, beneficiary, payout_gen=5)
        _create_policy(contract, vm, insurer, stranger, payout_gen=3)
        bodies = {
            URL_USGS: _fixture("usgs-m6.4.json"),
            URL_EMSC: _fixture("emsc-m6.4.json"),
        }
        answer = _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4"))

        _mock_attest(vm, bodies, answer)
        first = _attest(contract, 1)
        assert first["status"] == "PAID"
        assert len(first["evidence_digest"]) == 64

        # The later policy settles on the very same evidence: the
        # first policy's digest does not block it, and it records
        # the identical digest on itself.
        _mock_attest(vm, bodies, answer)
        second = _attest(contract, 2)
        assert second["status"] == "PAID"
        assert second["evidence_digest"] == first["evidence_digest"]

        policies = contract.list_policies()["policies"]
        assert policies[0]["evidence_digest"] == policies[1]["evidence_digest"]
        assert policies[0]["pool_balance"] == 0
        assert policies[1]["pool_balance"] == 0
        stats = contract.stats()
        assert stats["paid"] == 2
        assert stats["total_paid"] == 8 * ONE_GEN


def test_evidence_digest_binds_threshold_and_readings():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=60)
        # Same place and window, lower threshold: the bound magnitude
        # filter (and so the bound URLs) and the insured parameters
        # differ, so the digest must differ on the same readings.
        _create_policy(contract, vm, insurer, beneficiary, threshold=50)
        low_usgs, low_emsc = _bound_urls(
            "2026-12-01T00:00:00", "2026-12-02T00:00:00", minmagnitude="3.0"
        )
        body = _feed("6.4", "5.1")

        _mock_attest(
            vm, {URL_USGS: body, URL_EMSC: body},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4")),
        )
        first = _attest(contract, 1)
        _mock_attest(
            vm, {low_usgs: body, low_emsc: body},
            _answer((low_usgs, "6.4"), (low_emsc, "6.4")),
        )
        second = _attest(contract, 2)

        assert first["status"] == "PAID"
        assert second["status"] == "PAID"
        assert second["evidence_digest"] != first["evidence_digest"]


def test_create_policy_rejects_stale_window():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        # Started 67 days before the warped current time: a stale
        # period whose outcome is already knowable.
        vm.sender = insurer
        vm.value = 5 * ONE_GEN
        with vm.expect_revert(
            "[EXPECTED] coverage window is stale: it started more than 31 days ago"
        ):
            contract.create_policy(
                LAT_TAIWAN, LON_TAIWAN, 100, 60, 5,
                VERY_OLD_START, VERY_OLD_END, beneficiary,
            )
        vm.value = 0
        assert contract.stats()["policies"] == 0


def test_create_policy_rejects_overlong_and_far_ahead_windows():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        warp_ts = 1796601600  # 2026-12-07T00:00:00Z

        vm.sender = insurer
        vm.value = 5 * ONE_GEN
        # 367 days long.
        with vm.expect_revert("[EXPECTED] coverage window must be 366 days or shorter"):
            contract.create_policy(
                LAT_TAIWAN, LON_TAIWAN, 100, 60, 5,
                warp_ts + 86400, warp_ts + 86400 + 367 * 86400, beneficiary,
            )
        # Starts 32 days ahead.
        with vm.expect_revert("[EXPECTED] coverage window starts more than 31 days ahead"):
            contract.create_policy(
                LAT_TAIWAN, LON_TAIWAN, 100, 60, 5,
                warp_ts + 32 * 86400, warp_ts + 33 * 86400, beneficiary,
            )
        vm.value = 0
        assert contract.stats()["policies"] == 0

        # The boundaries themselves are accepted: 366 days long
        # starting tomorrow, and a window starting 31 days ahead.
        _create_policy(
            contract, vm, insurer, beneficiary,
            window_start=warp_ts + 86400,
            window_end=warp_ts + 86400 + 366 * 86400,
        )
        _create_policy(
            contract, vm, insurer, beneficiary,
            window_start=warp_ts + 31 * 86400,
            window_end=warp_ts + 32 * 86400,
        )
        assert contract.stats()["policies"] == 2


def test_attestation_after_settlement_validity_is_stale():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )
        # Window ended 2026-11-21; settlement closed 30 days later.
        vm.warp("2026-12-23T00:00:00Z")
        _mock_attest(
            vm,
            {OLD_USGS: _fixture("usgs-m6.4.json"), OLD_EMSC: _fixture("emsc-m6.4.json")},
            _answer((OLD_USGS, "6.4"), (OLD_EMSC, "6.4")),
        )

        # Even a qualifying reading is stale evidence now: rejected,
        # nothing settles, no digest is recorded.
        with vm.expect_revert(
            "[EXPECTED] coverage window is stale: settlement closed "
            "30 days after it ended"
        ):
            _attest(contract, 1)
        policy = contract.get_policy(1)
        assert policy["status"] == "ACTIVE"
        assert policy["attempts"] == 0
        assert policy["evidence_digest"] == ""
        assert policy["pool_balance"] == 5 * ONE_GEN

        # Expiry is the terminal path out, refunding the insurer.
        vm.sender = stranger
        result = contract.expire_policy(1)
        assert result["status"] == "EXPIRED"
        assert result["refunded"] == 5 * ONE_GEN


def test_primary_usgs_unavailable_fails_closed():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)

        # The configured primary USGS source is down. EMSC loads and
        # shows a qualifying quake, but the round must not settle
        # without the primary.
        _mock_attest(
            vm,
            {URL_USGS: "", URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_EMSC, "6.4")),
            statuses={URL_USGS: 503},
        )
        with vm.expect_revert(
            "[TRANSIENT] primary USGS catalogue is temporarily unavailable"
        ):
            _attest(contract, 1)
        policy = contract.get_policy(1)
        assert policy["status"] == "ACTIVE"
        assert policy["attempts"] == 0
        assert policy["evidence_digest"] == ""
        assert policy["pool_balance"] == 5 * ONE_GEN

        # Once the primary loads again, the retry settles normally.
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4")),
        )
        result = _attest(contract, 1)
        assert result["status"] == "PAID"
        assert len(result["evidence_digest"]) == 64


# -- views -----------------------------------------------------------------


def test_views_and_stats():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _create_policy(
            contract, vm, insurer, beneficiary, payout_gen=3,
            window_start=OLD_START, window_end=OLD_END,
        )
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=LATER_START, window_end=LATER_END
        )
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, "6.4"), (URL_EMSC, "6.4")),
        )
        _attest(contract, 1)
        _mock_attest(
            vm,
            {OLD_USGS: _fixture("usgs-m5.1.json"), OLD_EMSC: _fixture("emsc-m5.1.json")},
            _answer((OLD_USGS, "5.1"), (OLD_EMSC, "5.1")),
        )
        _attest(contract, 2)
        vm.sender = insurer
        contract.cancel_policy(3)

        policies = contract.list_policies()["policies"]
        assert len(policies) == 3
        assert [p["policy_id"] for p in policies] == [1, 2, 3]
        assert policies[0]["status"] == "PAID"
        assert policies[1]["status"] == "NO_PAYOUT"
        assert policies[2]["status"] == "CANCELLED"
        assert policies[1]["payout_amount"] == 3 * ONE_GEN

        stats = contract.stats()
        assert stats["policies"] == 3
        assert stats["active"] == 0
        assert stats["paid"] == 1
        assert stats["no_payout"] == 1
        assert stats["cancelled"] == 1
        assert stats["expired"] == 0
        assert stats["total_paid"] == 5 * ONE_GEN

        with vm.expect_revert("[EXPECTED] policy does not exist"):
            contract.get_policy(999)


def test_stats_empty_contract():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        stats = contract.stats()
        assert stats == {
            "policies": 0,
            "active": 0,
            "paid": 0,
            "no_payout": 0,
            "cancelled": 0,
            "expired": 0,
            "total_paid": 0,
        }
        assert contract.list_policies() == {"policies": []}
