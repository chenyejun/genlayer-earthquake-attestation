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

URL_USGS = (
    "https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson"
    "&starttime=2024-04-02T23:00:00&endtime=2024-04-03T03:00:00"
    "&minmagnitude=6.0&latitude=23.819&longitude=121.562&maxradiuskm=100"
)
URL_EMSC = (
    "https://www.seismicportal.eu/fdsnws/event/1/query?format=json"
    "&starttime=2024-04-02T23:00:00&endtime=2024-04-03T03:00:00"
    "&minmagnitude=6.0&latitude=23.819&longitude=121.562&maxradiuskm=100"
)
URL_THIRD = (
    "https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson"
    "&starttime=2024-04-02T23:00:00&endtime=2024-04-03T03:00:00"
    "&minmagnitude=5.0&latitude=23.819&longitude=121.562&maxradiuskm=200"
)
URL_FOURTH = (
    "https://www.seismicportal.eu/fdsnws/event/1/query?format=json"
    "&starttime=2024-04-02T23:00:00&endtime=2024-04-03T03:00:00"
    "&minmagnitude=5.0&latitude=23.819&longitude=121.562&maxradiuskm=200"
)

# 2026-12-07T00:00:00Z. Windows are chosen against this warp time.
WARP = "2026-12-07T00:00:00Z"
WINDOW_START = 1796083200  # 2026-12-01T00:00:00Z
WINDOW_END = 1796169600  # 2026-12-02T00:00:00Z
FUTURE_START = 1796515200  # 2026-12-06T00:00:00Z
FUTURE_END = 1796688000  # 2026-12-08T00:00:00Z
OLD_START = 1795132800  # 2026-11-20T00:00:00Z
OLD_END = 1795219200  # 2026-11-21T00:00:00Z
RECENT_END = 1796428800  # 2026-12-05T00:00:00Z, under 7 days before warp

LAT_TAIWAN = 23819000
LON_TAIWAN = 121562000


def _fixture(name):
    return (EXAMPLES / name).read_text()


def _answer(*entries):
    """One mocked model answer: (url, max_magnitude_tenths, quake_count)*."""
    return {
        "sources": [
            {"source": url, "max_magnitude_tenths": mag, "quake_count": count}
            for url, mag, count in entries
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
    vm.mock_llm("extracting earthquake magnitudes", json.dumps(answer))


def _attest(vm, contract, policy_id, sources):
    # Anyone may call; the caller only sets vm.sender beforehand and is
    # recorded as attested_by. The tests leave the sender as the insurer
    # from _create_policy unless they set it otherwise.
    return contract.request_attestation(policy_id, sources)


def _sources(*urls):
    return ",".join(urls)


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

        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, 64, 2), (URL_EMSC, 64, 2)),
        )
        with vm.expect_revert("[EXPECTED] policy window has not ended yet"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))
        assert contract.get_policy(1)["status"] == "ACTIVE"


def test_request_attestation_rejects_fewer_than_two_sources():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)

        with vm.expect_revert("[EXPECTED] at least 2 source URLs are required"):
            _attest(vm, contract, 1, URL_USGS)
        with vm.expect_revert("[EXPECTED] at least 2 source URLs are required"):
            _attest(vm, contract, 1, "")
        assert contract.get_policy(1)["status"] == "ACTIVE"


def test_request_attestation_rejects_more_than_three_sources():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)

        with vm.expect_revert("[EXPECTED] at most 3 source URLs, got 4"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC, URL_THIRD, URL_FOURTH))
        assert contract.get_policy(1)["status"] == "ACTIVE"


def test_request_attestation_rejects_unknown_policy_and_bad_url():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)

        with vm.expect_revert("[EXPECTED] policy does not exist"):
            _attest(vm, contract, 999, _sources(URL_USGS, URL_EMSC))
        with vm.expect_revert("[EXPECTED] source URL must start with https://"):
            _attest(vm, contract, 1, _sources("http://example.org/feed.json", URL_EMSC))
        with vm.expect_revert("[EXPECTED] source URLs must be distinct"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_USGS))


# -- request_attestation: settlement --------------------------------------


def test_attestation_paid_path():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, 64, 2), (URL_EMSC, 64, 2)),
        )

        result = _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        assert result["policy_id"] == 1
        assert result["status"] == "PAID"
        assert result["outcome"] == "PAID"
        assert result["agreed_magnitude_tenths"] == 64
        assert result["quake_count"] == 2
        assert result["sources_loaded"] == 2
        assert result["sources_failed"] == 0

        policy = contract.get_policy(1)
        assert policy["status"] == "PAID"
        assert policy["agreed_magnitude_tenths"] == 64
        assert policy["quake_count"] == 2
        assert policy["sources"] == [URL_USGS, URL_EMSC]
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
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, 60, 1), (URL_EMSC, 60, 1)),
        )

        result = _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        # Exactly at the threshold pays.
        assert result["status"] == "PAID"
        assert result["agreed_magnitude_tenths"] == 60
        assert contract.get_policy(1)["pool_balance"] == 0


def test_attestation_no_payout_path():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m5.1.json"), URL_EMSC: _fixture("emsc-m5.1.json")},
            _answer((URL_USGS, 51, 2), (URL_EMSC, 51, 2)),
        )

        result = _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        assert result["status"] == "NO_PAYOUT"
        assert result["outcome"] == "NO_PAYOUT"
        assert result["agreed_magnitude_tenths"] == 51
        assert result["quake_count"] == 2

        policy = contract.get_policy(1)
        assert policy["status"] == "NO_PAYOUT"
        assert policy["agreed_magnitude_tenths"] == 51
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
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-quiet.json"), URL_EMSC: _fixture("usgs-quiet.json")},
            _answer((URL_USGS, 0, 0), (URL_EMSC, 0, 0)),
        )

        result = _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        assert result["status"] == "NO_PAYOUT"
        assert result["agreed_magnitude_tenths"] == 0
        assert result["quake_count"] == 0
        assert contract.get_policy(1)["pool_balance"] == 5 * ONE_GEN


def test_attestation_min_across_sources_rules():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            # USGS reads 6.4, EMSC reads 5.9: the minimum, 5.9, decides.
            _answer((URL_USGS, 64, 2), (URL_EMSC, 59, 2)),
        )

        result = _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        assert result["status"] == "NO_PAYOUT"
        assert result["agreed_magnitude_tenths"] == 59
        assert contract.get_policy(1)["pool_balance"] == 5 * ONE_GEN


def test_attestation_one_source_failing_still_settles():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {
                URL_USGS: _fixture("usgs-m6.4.json"),
                URL_EMSC: _fixture("emsc-m6.4.json"),
                URL_THIRD: "",
            },
            _answer((URL_USGS, 64, 2), (URL_EMSC, 64, 2)),
            statuses={URL_THIRD: 404},
        )

        result = _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC, URL_THIRD))

        assert result["status"] == "PAID"
        assert result["sources_loaded"] == 2
        assert result["sources_failed"] == 1
        assert contract.get_policy(1)["status"] == "PAID"


def test_attestation_two_sources_failing_is_external():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: "", URL_EMSC: "", URL_THIRD: _fixture("usgs-m6.4.json")},
            _answer((URL_THIRD, 64, 2)),
            statuses={URL_USGS: 404, URL_EMSC: 404},
        )

        with vm.expect_revert("[EXTERNAL] fewer than two sources loaded"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC, URL_THIRD))
        assert contract.get_policy(1)["status"] == "ACTIVE"


def test_attestation_transient_failure():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: "", URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_EMSC, 64, 2)),
            statuses={URL_USGS: 503},
        )

        with vm.expect_revert("[TRANSIENT]"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))
        assert contract.get_policy(1)["status"] == "ACTIVE"


def test_attestation_empty_body_counts_as_failed():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: "", URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_EMSC, 64, 2)),
        )

        with vm.expect_revert("[EXTERNAL] fewer than two sources loaded"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))
        assert contract.get_policy(1)["status"] == "ACTIVE"


def test_double_attestation_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, 64, 2), (URL_EMSC, 64, 2)),
        )
        _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        with vm.expect_revert("[EXPECTED] policy is not active"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))


def test_attestation_after_no_payout_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m5.1.json"), URL_EMSC: _fixture("emsc-m5.1.json")},
            _answer((URL_USGS, 51, 2), (URL_EMSC, 51, 2)),
        )
        _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))
        assert contract.get_policy(1)["status"] == "NO_PAYOUT"

        with vm.expect_revert("[EXPECTED] policy is not active"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))


# -- consensus agreement -------------------------------------------------


def test_validator_agrees_with_leader():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, 64, 2), (URL_EMSC, 64, 2)),
        )
        _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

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
            _answer((URL_USGS, 64, 2), (URL_EMSC, 64, 2)),
        )
        _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        # The validator reads the EMSC maximum as 6.3 instead of 6.4.
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, 64, 2), (URL_EMSC, 63, 2)),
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
            _answer((URL_USGS, 64, 2), (URL_EMSC, 64, 2)),
        )
        _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        # The validator counts three quakes on both feeds, not two.
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, 64, 3), (URL_EMSC, 64, 3)),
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
            _answer((URL_USGS, 64, 2), (URL_EMSC, 64, 2)),
        )
        _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        # The validator sees the EMSC feed as gone, so it cannot load
        # two sources and its round fails where the leader's succeeded.
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: ""},
            _answer((URL_USGS, 64, 2)),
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
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        # No sources list.
        _mock_attest(vm, bodies, {"max_magnitude_tenths": 64})
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        # A magnitude as a string.
        _mock_attest(vm, bodies, {"sources": [{"source": URL_USGS, "max_magnitude_tenths": "64", "quake_count": 2}, {"source": URL_EMSC, "max_magnitude_tenths": 64, "quake_count": 2}]})
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        # A magnitude outside 0..100 tenths.
        _mock_attest(vm, bodies, _answer((URL_USGS, 101, 2), (URL_EMSC, 64, 2)))
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        # A negative magnitude.
        _mock_attest(vm, bodies, _answer((URL_USGS, -1, 2), (URL_EMSC, 64, 2)))
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        # A magnitude as a boolean.
        _mock_attest(vm, bodies, {"sources": [{"source": URL_USGS, "max_magnitude_tenths": True, "quake_count": 2}, {"source": URL_EMSC, "max_magnitude_tenths": 64, "quake_count": 2}]})
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        # A negative quake count.
        _mock_attest(vm, bodies, _answer((URL_USGS, 64, -1), (URL_EMSC, 64, 2)))
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        # No entry for a loaded source.
        _mock_attest(vm, bodies, _answer((URL_USGS, 64, 2)))
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        # An entry for a source that was never requested is dropped,
        # so the loaded source is still missing its entry.
        _mock_attest(
            vm,
            bodies,
            {"sources": [{"source": URL_USGS, "max_magnitude_tenths": 64, "quake_count": 2}, {"source": URL_THIRD, "max_magnitude_tenths": 64, "quake_count": 2}]},
        )
        with vm.expect_revert("[LLM_ERROR]"):
            _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))

        assert contract.get_policy(1)["status"] == "ACTIVE"


# -- cancel_policy ---------------------------------------------------------


def test_cancel_policy_happy_path():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)

        vm.sender = insurer
        result = contract.cancel_policy(1)

        assert result["status"] == "CANCELLED"
        assert result["refunded"] == 5 * ONE_GEN
        policy = contract.get_policy(1)
        assert policy["status"] == "CANCELLED"
        assert policy["pool_balance"] == 0


def test_cancel_policy_only_by_insurer():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)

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
            _answer((URL_USGS, 64, 2), (URL_EMSC, 64, 2)),
        )
        _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))
        assert contract.get_policy(1)["status"] == "PAID"

        vm.sender = insurer
        with vm.expect_revert("[EXPECTED] policy is not active"):
            contract.cancel_policy(1)


def test_cancel_policy_twice_and_unknown_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)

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
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )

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
            {URL_USGS: _fixture("usgs-m5.1.json"), URL_EMSC: _fixture("emsc-m5.1.json")},
            _answer((URL_USGS, 51, 2), (URL_EMSC, 51, 2)),
        )
        _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))
        assert contract.get_policy(1)["status"] == "NO_PAYOUT"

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

        vm.sender = stranger
        with vm.expect_revert("[EXPECTED] policy cannot expire yet"):
            contract.expire_policy(1)
        assert contract.get_policy(1)["status"] == "ACTIVE"


def test_expire_paid_or_cancelled_policy_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, 64, 2), (URL_EMSC, 64, 2)),
        )
        _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))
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


# -- views -----------------------------------------------------------------


def test_views_and_stats():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        _create_policy(contract, vm, insurer, beneficiary, payout_gen=3)
        _create_policy(
            contract, vm, insurer, beneficiary, window_start=OLD_START, window_end=OLD_END
        )
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m6.4.json"), URL_EMSC: _fixture("emsc-m6.4.json")},
            _answer((URL_USGS, 64, 2), (URL_EMSC, 64, 2)),
        )
        _attest(vm, contract, 1, _sources(URL_USGS, URL_EMSC))
        _mock_attest(
            vm,
            {URL_USGS: _fixture("usgs-m5.1.json"), URL_EMSC: _fixture("emsc-m5.1.json")},
            _answer((URL_USGS, 51, 2), (URL_EMSC, 51, 2)),
        )
        _attest(vm, contract, 2, _sources(URL_USGS, URL_EMSC))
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
