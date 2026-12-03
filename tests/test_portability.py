# SPDX-License-Identifier: Apache-2.0
"""Portability receipt tests: replay parity, chain integrity, honest probes.

Covers the full contract: computed verdicts (never asserted), fail-closed
strict loading, run-relative input keying with Windows normalization, the
UNSIGNED_HONEST chain on GENESIS, probe-free verification, and the rule that
no receipt authorizes admission or promotion.
"""
from __future__ import annotations

import json

import pytest

from quant_curve import portability as pt
from quant_curve.gates import _canonical, _evaluate, _hash
from quant_curve.pareto import (DEFAULT_POLICY, FRONTIER_POLICIES, QuantPoint)
from quant_curve.replay import record_replay, replay_from_receipt


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

REV = "r" + "1" * 39
OTHER_REV = "r" + "2" * 39
BASELINE = QuantPoint(level="FP16", model_revision=REV, quality=0.800,
                      quality_metric="mmlu_acc", memory_gb=14.0,
                      throughput_tok_s=120.0)
STRONG = QuantPoint(level="Q8_0", model_revision=REV, quality=0.790,
                    quality_metric="mmlu_acc", memory_gb=8.0,
                    throughput_tok_s=180.0)
WEAK = QuantPoint(level="Q6_K", model_revision=REV, quality=0.700,
                  quality_metric="mmlu_acc", memory_gb=10.0,
                  throughput_tok_s=150.0)


def _point_dict(point):
    return {"level": point.level, "model_revision": point.model_revision,
            "quality": point.quality, "quality_metric": point.quality_metric,
            "memory_gb": point.memory_gb,
            "throughput_tok_s": point.throughput_tok_s,
            "measured": point.measured}


def _record(candidate=STRONG, baseline=BASELINE, points=(BASELINE, STRONG, WEAK),
            relpath="runs/gate-000000.json"):
    inputs = {
        "candidate": _point_dict(candidate),
        "baseline": None if baseline is None else _point_dict(baseline),
        "all_points": [_point_dict(p) for p in points],
        "thresholds": {"min_retention": 0.98, "min_memory_reduction": 0.25},
    }
    decision = _evaluate(candidate, baseline, list(points), 0.98, 0.25,
                         FRONTIER_POLICIES[DEFAULT_POLICY])
    return {"relpath": relpath, "policy": DEFAULT_POLICY, "inputs": inputs,
            "recorded_decision": decision}


# ---------------------------------------------------------------------------
# normalize_relpath: Windows separators never enter canonical bytes
# ---------------------------------------------------------------------------

def test_normalize_converts_backslashes_to_posix_separators():
    assert pt.normalize_relpath("runs\\gate-000000.json") == "runs/gate-000000.json"


def test_normalize_strips_dot_components_and_rejects_absolute_paths():
    assert pt.normalize_relpath("./runs/./x.json") == "runs/x.json"
    with pytest.raises(pt.PortabilityError):
        pt.normalize_relpath("/abs/path.json")


def test_normalize_rejects_drive_prefixes_parent_escape_and_empty_paths():
    with pytest.raises(pt.PortabilityError):
        pt.normalize_relpath("C:\\abs\\path.json")
    with pytest.raises(pt.PortabilityError):
        pt.normalize_relpath("runs/../../etc/passwd")
    with pytest.raises(pt.PortabilityError):
        pt.normalize_relpath("")
    with pytest.raises(pt.PortabilityError):
        pt.normalize_relpath(None)


def test_normalize_accepts_pathlike_inputs():
    from pathlib import PureWindowsPath
    assert pt.normalize_relpath(PureWindowsPath("runs\\gate.json")) == "runs/gate.json"


# ---------------------------------------------------------------------------
# hash_inputs: run-relative keys, byte-exact, sorted
# ---------------------------------------------------------------------------

def test_hash_inputs_keys_by_run_relative_path(tmp_path):
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "a.json").write_bytes(b'{"x":1}')
    (tmp_path / "b.json").write_bytes(b'{"y":2}')
    inputs = pt.hash_inputs(tmp_path)
    assert sorted(inputs) == ["b.json", "runs/a.json"]
    assert inputs["b.json"]["bytes"] == 7
    assert len(inputs["b.json"]["sha256"]) == 64


def test_hash_inputs_is_deterministic_across_write_order(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    for root in (first, second):
        (root / "runs").mkdir(parents=True)
    first.joinpath("runs", "a.json").write_bytes(b"payload")
    second.joinpath("runs", "a.json").write_bytes(b"payload")
    first.joinpath("z.json").write_bytes(b"z")
    second.joinpath("z.json").write_bytes(b"z")
    assert pt.hash_inputs(first) == pt.hash_inputs(second)


def test_hash_inputs_rejects_empty_and_missing_rundirs(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(pt.PortabilityError):
        pt.hash_inputs(empty)
    with pytest.raises(pt.PortabilityError):
        pt.hash_inputs(tmp_path / "does-not-exist")


# ---------------------------------------------------------------------------
# render_spec: bool flags only, deterministic render
# ---------------------------------------------------------------------------

def test_render_spec_accepts_bool_flags_and_sorts_keys():
    text = pt.render_spec({"promoted_clear": True, "no_baseline": False})
    assert json.loads(text) == {"no_baseline": False, "promoted_clear": True}
    assert text == pt.render_spec({"no_baseline": False, "promoted_clear": True})


def test_render_spec_rejects_non_bool_values_and_bad_keys():
    with pytest.raises(pt.PortabilityError):
        pt.render_spec({"promoted_clear": 1})
    with pytest.raises(pt.PortabilityError):
        pt.render_spec({"": True})
    with pytest.raises(pt.PortabilityError):
        pt.render_spec({})
    with pytest.raises(pt.PortabilityError):
        pt.render_spec("not-a-mapping")


def test_render_spec_delegates_to_engine_canonical_bytes():
    text = pt.render_spec({"flag": True})
    assert text == _canonical({"flag": True}).decode("utf-8")


# ---------------------------------------------------------------------------
# build_synth_rundir
# ---------------------------------------------------------------------------

def test_build_synth_rundir_is_deterministic_for_same_flags():
    spec_a, files_a = pt.build_synth_rundir({"promoted_clear": True})
    spec_b, files_b = pt.build_synth_rundir({"promoted_clear": True})
    assert spec_a == spec_b
    assert files_a == files_b


def test_build_synth_rundir_multi_run_adds_three_records():
    _, single = pt.build_synth_rundir({"promoted_clear": True})
    _, multi = pt.build_synth_rundir({"promoted_clear": True, "multi_run": True})
    assert len(multi) == 3 and len(single) == 1


@pytest.mark.parametrize("flags,status", [
    ({"promoted_clear": True}, "PROMOTED"),
    ({"no_baseline": True}, "BLOCKED"),
    ({"revision_mismatch": True}, "INVALID"),
    ({"unmeasured_candidate": True}, "BLOCKED"),
])
def test_build_synth_rundir_records_engine_computed_statuses(flags, status):
    _, files = pt.build_synth_rundir(flags)
    record = json.loads(next(iter(files.values())))
    assert record["recorded_decision"]["status"] == status


def test_build_synth_rundir_rejects_unknown_and_non_bool_flags():
    with pytest.raises(pt.PortabilityError):
        pt.build_synth_rundir({"nope": True})
    with pytest.raises(pt.PortabilityError):
        pt.build_synth_rundir({"promoted_clear": "yes"})
    with pytest.raises(pt.PortabilityError):
        pt.build_synth_rundir({})


def test_build_synth_rundir_records_replay_to_parity_pass():
    _, files = pt.build_synth_rundir({"promoted_clear": True, "multi_run": True})
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    for name in sorted(files):
        chain.sign(json.loads(files[name]))
    ok, reasons = chain.verify()
    assert ok, reasons


# ---------------------------------------------------------------------------
# strict_load: duplicate keys / NaN / Infinity refused
# ---------------------------------------------------------------------------

def test_strict_load_accepts_valid_text_and_roundtrips():
    value = pt.strict_load('{"a": 1, "b": [true, null]}')
    assert value == {"a": 1, "b": [True, None]}
    assert pt.strict_load(b'{"a": 1}') == {"a": 1}


def test_strict_load_refuses_duplicate_object_keys():
    with pytest.raises(pt.PortabilityError):
        pt.strict_load('{"a": 1, "a": 2}')


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_strict_load_refuses_non_finite_constants(constant):
    with pytest.raises(pt.PortabilityError):
        pt.strict_load('{"a": ' + constant + '}')


def test_strict_load_refuses_invalid_json_bytes_and_wrong_types():
    with pytest.raises(pt.PortabilityError):
        pt.strict_load(b"\xff\xfe not utf-8")
    with pytest.raises(pt.PortabilityError):
        pt.strict_load("{not json")
    with pytest.raises(pt.PortabilityError):
        pt.strict_load(42)


# ---------------------------------------------------------------------------
# replay_gate_record: the deterministic core re-run in-package
# ---------------------------------------------------------------------------

def test_replay_reproduces_recorded_promoted_decision():
    record = _record()
    replay = pt.replay_gate_record(record)
    assert replay["replay_status"] == "PROMOTED"
    assert _canonical(replay["replay_decision"]) == _canonical(
        record["recorded_decision"])


def test_replay_is_deterministic_for_identical_inputs():
    record = _record()
    first = pt.replay_gate_record(record)
    second = pt.replay_gate_record(json.loads(_canonical(record).decode("utf-8")))
    assert _canonical(first) == _canonical(second)


def test_replay_reproduces_engine_refusals_as_typed_states():
    blocked = pt.replay_gate_record(_record(baseline=None, points=(STRONG,)))
    invalid = pt.replay_gate_record(
        _record(baseline=QuantPoint(level="FP16", model_revision=OTHER_REV,
                                    quality=0.800, quality_metric="mmlu_acc",
                                    memory_gb=14.0)))
    assert blocked["replay_status"] == "BLOCKED"
    assert invalid["replay_status"] == "INVALID"


def test_replay_rejects_malformed_records():
    good = _record()
    with pytest.raises(pt.PortabilityError):
        pt.replay_gate_record({"relpath": good["relpath"]})
    with pytest.raises(pt.PortabilityError):
        pt.replay_gate_record("not-a-mapping")
    with pytest.raises(pt.PortabilityError):
        pt.replay_gate_record({**good, "relpath": "/abs/path.json"})
    with pytest.raises(pt.PortabilityError):
        pt.replay_gate_record({**good, "relpath": "runs\\bad.json"})
    with pytest.raises(pt.PortabilityError):
        pt.replay_gate_record({**good, "policy": "unregistered/policy"})
    with pytest.raises(pt.PortabilityError):
        pt.replay_gate_record({**good, "inputs": {"wrong": "shape"}})
    with pytest.raises(pt.PortabilityError):
        pt.replay_gate_record({**good, "recorded_decision": {"no": "status"}})


# ---------------------------------------------------------------------------
# sign: parity is computed, never asserted
# ---------------------------------------------------------------------------

def test_sign_computes_parity_pass_for_honest_promoted_record():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    receipt = chain.sign(_record())
    assert receipt["verdict"]["parity"] == "PASS"
    assert receipt["verdict"]["recorded_status"] == "PROMOTED"
    assert receipt["verdict"]["replay_status"] == "PROMOTED"
    assert receipt["verdict"]["fail_reasons"] == []


def test_sign_computes_parity_fail_for_tampered_decision():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    record = _record()
    record["recorded_decision"]["retention"] = 0.9999
    receipt = chain.sign(record)
    assert receipt["verdict"]["parity"] == "FAIL"
    assert receipt["verdict"]["fail_reasons"]


def test_sign_parity_pass_for_honest_blocked_and_invalid_records():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    blocked = chain.sign(_record(baseline=None, points=(STRONG,)))
    invalid = chain.sign(_record(baseline=QuantPoint(
        level="FP16", model_revision=OTHER_REV, quality=0.800,
        quality_metric="mmlu_acc", memory_gb=14.0)))
    assert blocked["verdict"]["parity"] == "PASS"
    assert blocked["verdict"]["recorded_status"] == "BLOCKED"
    assert invalid["verdict"]["parity"] == "PASS"
    assert invalid["verdict"]["recorded_status"] == "INVALID"


def test_sign_parity_fail_when_status_is_forged():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    record = _record(baseline=None, points=(STRONG,))
    record["recorded_decision"]["status"] = "PROMOTED"  # forged on a BLOCKED split
    receipt = chain.sign(record)
    assert receipt["verdict"]["parity"] == "FAIL"


def test_sign_reports_wall_ms_but_never_gates_on_it():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    receipt = chain.sign(_record())
    assert isinstance(receipt["wall_ms"], (int, float))
    assert receipt["verdict"]["parity"] == "PASS"  # timing never influenced parity


def test_sign_rejects_malformed_records_and_bad_constructor_inputs():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    with pytest.raises(pt.PortabilityError):
        chain.sign("not-a-record")
    with pytest.raises(pt.PortabilityError):
        pt.PortabilityChain(spec="")
    with pytest.raises(pt.PortabilityError):
        pt.PortabilityChain(inputs={})
    with pytest.raises(pt.PortabilityError):
        pt.PortabilityChain(inputs={"runs\\a.json": {"sha256": "0" * 64, "bytes": 1}})
    with pytest.raises(pt.PortabilityError):
        pt.PortabilityChain(inputs={"a.json": {"sha256": "short", "bytes": 1}})
    with pytest.raises(pt.PortabilityError):
        pt.PortabilityChain(inputs={"a.json": {"sha256": "0" * 64, "bytes": True}})


# ---------------------------------------------------------------------------
# the chain: GENESIS, links, self_hash coverage
# ---------------------------------------------------------------------------

def test_chain_first_receipt_links_to_genesis_of_64_zeros():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    receipt = chain.sign(_record())
    assert receipt["prev_hash"] == pt.GENESIS == "0" * 64
    assert receipt["schema"] == pt.SCHEMA
    assert receipt["signature"] == "UNSIGNED_HONEST"


def test_chain_links_each_receipt_to_its_predecessor():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    first = chain.sign(_record())
    second = chain.sign(_record(baseline=None, points=(STRONG,)))
    assert second["prev_hash"] == first["self_hash"]
    assert len(chain.chain) == 2


def test_self_hash_covers_receipt_bytes_excluding_itself():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    receipt = chain.sign(_record())
    body = dict(receipt)
    claimed = body.pop("self_hash")
    assert _hash(body) == claimed


def test_verify_passes_for_honest_chain_of_mixed_records():
    chain = pt.PortabilityChain(
        spec=pt.render_spec({"promoted_clear": True}),
        inputs={"runs/gate-000000.json": {"sha256": "ab" * 32, "bytes": 10}},
    )
    chain.sign(_record())
    chain.sign(_record(baseline=None, points=(STRONG,)))
    chain.sign(_record(baseline=QuantPoint(level="FP16",
                                            model_revision=OTHER_REV, quality=0.800,
                                            quality_metric="mmlu_acc",
                                            memory_gb=14.0)))
    ok, reasons = chain.verify()
    assert ok, reasons


def test_verify_catches_tampered_record_decision():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    chain.sign(_record())
    chain.chain[-1]["record"]["recorded_decision"]["retention"] = 0.5
    ok, reasons = chain.verify()
    assert not ok and any("self_hash" in reason for reason in reasons)


def test_verify_catches_broken_links_and_reordering():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    chain.sign(_record())
    chain.sign(_record(baseline=None, points=(STRONG,)))
    chain.chain[1]["prev_hash"] = "f" * 64
    ok, reasons = chain.verify()
    assert not ok and any("predecessor" in reason for reason in reasons)


# ---------------------------------------------------------------------------
# properly re-signed forgeries must still fail closed
# ---------------------------------------------------------------------------

def _resign(receipt):
    body = dict(receipt)
    body.pop("self_hash")
    receipt["self_hash"] = _hash(body)
    return receipt


def test_verify_catches_a_forged_verdict():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    record = _record()
    record["recorded_decision"]["retention"] = 0.5  # honest parity FAIL
    receipt = chain.sign(record)
    receipt["verdict"]["parity"] = "PASS"  # forged afterwards
    _resign(receipt)
    ok, reasons = chain.verify()
    assert not ok and any("verdict" in reason for reason in reasons)


def test_verify_catches_tampered_bundle():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    chain.sign(_record())
    receipt = chain.chain[-1]
    receipt["bundle"] = dict(receipt["bundle"], spec=pt.render_spec({"other": True}))
    _resign(receipt)
    ok, reasons = chain.verify()
    assert not ok and any("bundle" in reason for reason in reasons)


def test_verify_refuses_receipt_claiming_admission():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    chain.sign(_record())
    receipt = chain.chain[-1]
    receipt["production_admission"] = "APPROVED"
    _resign(receipt)
    ok, reasons = chain.verify()
    assert not ok and any("admission" in reason for reason in reasons)


def test_verify_catches_a_forged_record_digest():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    chain.sign(_record())
    receipt = chain.chain[-1]
    receipt["record_sha256"] = "0" * 64  # forged digest
    _resign(receipt)
    ok, reasons = chain.verify()
    assert not ok and any("record" in reason for reason in reasons)


def test_verify_is_probe_free_after_source_files_disappear(tmp_path):
    rundir = tmp_path / "rundir"
    (rundir / "runs").mkdir(parents=True)
    (rundir / "runs" / "gate.json").write_bytes(b"inputs")
    inputs = pt.hash_inputs(rundir)
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}),
                                inputs=inputs)
    chain.sign(_record())
    ok_before, _ = chain.verify()
    (rundir / "runs" / "gate.json").unlink()
    ok_after, reasons = chain.verify()
    assert ok_before and ok_after, reasons


def test_verify_accepts_strict_serialized_chain_text():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    chain.sign(_record())
    chain.sign(_record(baseline=None, points=(STRONG,)))
    ok, reasons = pt.verify_receipts(chain.dumps())
    assert ok, reasons


def test_verify_refuses_malformed_chain_inputs():
    ok, reasons = pt.verify_receipts([])
    assert not ok
    ok, reasons = pt.verify_receipts("{}")
    assert not ok
    ok, reasons = pt.verify_receipts('{"a": 1, "a": 2}')
    assert not ok and any("strict load" in reason for reason in reasons)
    ok, reasons = pt.verify_receipts([{"not": "a receipt"}])
    assert not ok


# ---------------------------------------------------------------------------
# receipts stay honest
# ---------------------------------------------------------------------------

def test_receipt_carries_labels_honesty_map_and_no_admission():
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    receipt = chain.sign(_record())
    assert receipt["verdict"]["labels"]["parity"] == "DERIVED"
    assert receipt["verdict"]["labels"]["recorded_status"] == "REPORTED"
    assert receipt["verdict"]["labels"]["replay_status"] == "DERIVED"
    assert receipt["production_admission"] == "NOT_EVALUATED"
    assert "authorize" not in dir(chain)
    assert "promote" not in dir(chain)


def test_receipt_embeds_bundle_with_spec_and_inputs():
    inputs = {"runs/a.json": {"sha256": "cd" * 32, "bytes": 3}}
    chain = pt.PortabilityChain(
        spec=pt.render_spec({"promoted_clear": True, "no_baseline": False}),
        inputs=inputs,
    )
    receipt = chain.sign(_record())
    assert receipt["bundle"]["spec"] == pt.render_spec(
        {"promoted_clear": True, "no_baseline": False}
    )
    assert receipt["bundle"]["inputs"] == inputs
    assert receipt["bundle_sha256"] == _hash(receipt["bundle"])


def test_default_spec_is_explicit_not_silent():
    chain = pt.PortabilityChain()
    receipt = chain.sign(_record())
    assert json.loads(chain.spec) == {"unspecified": True}
    assert receipt["verdict"]["parity"] == "PASS"


def test_portability_receipt_interops_with_the_engine_replay_envelope():
    envelope = record_replay(STRONG, BASELINE, [BASELINE, STRONG, WEAK])
    decision = replay_from_receipt(envelope)
    record = _record()
    assert _canonical(record["recorded_decision"]) == _canonical(decision)
    chain = pt.PortabilityChain(spec=pt.render_spec({"promoted_clear": True}))
    receipt = chain.sign(record)
    assert receipt["verdict"]["parity"] == "PASS"
    ok, reasons = chain.verify()
    assert ok, reasons


# ---------------------------------------------------------------------------
# probes: measured, never gating
# ---------------------------------------------------------------------------

def test_probe_engines_measures_ten_controls_and_is_deterministic():
    first = pt.probe_engines()
    second = pt.probe_engines()
    assert first["state"] == "MEASURED"
    assert set(first["controls"]) == {f"c{i}" for i in range(1, 11)}
    assert set(first["controls"].values()) <= {"PASS", "FAIL"}
    assert first == second


def test_probe_engines_controls_pass_on_the_untouched_engine():
    probe = pt.probe_engines()
    failed = {name: result for name, result in probe["controls"].items()
              if result != "PASS"}
    assert failed == {}


def test_probe_engines_reports_failures_instead_of_raising(monkeypatch):
    original = pt._evaluate
    try:
        def sabotage(*args, **kwargs):
            return {"status": "BLOCKED", "detail": "sabotaged"}
        pt._evaluate = sabotage
        probe = pt.probe_engines()
        assert probe["state"] == "MEASURED"  # the probe itself measured honestly
        assert probe["controls"]["c8"] == "FAIL"  # PROMOTED control no longer passes
    finally:
        pt._evaluate = original
    assert pt.probe_engines()["controls"]["c8"] == "PASS"


def test_probe_machine_reports_number_or_unavailable_never_gates():
    machine = pt.probe_machine()
    assert machine["cpu"] == "UNAVAILABLE" or (
        isinstance(machine["cpu"], int) and machine["cpu"] > 0
    )
    assert machine["ram_bytes"] == "UNAVAILABLE" or (
        isinstance(machine["ram_bytes"], int) and machine["ram_bytes"] > 0
    )
    assert machine["labels"] == {"cpu": "REPORTED", "ram_bytes": "REPORTED"}


def test_constants_match_the_estate_contract():
    assert pt.GENESIS == "0" * 64
    assert pt.SIGNATURE == "UNSIGNED_HONEST"
    assert pt.PRODUCTION_ADMISSION == "NOT_EVALUATED"
    assert pt.SCHEMA == "quant-curve/portability-receipt/v1"
