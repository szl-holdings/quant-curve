# SPDX-License-Identifier: Apache-2.0
"""Portable, fail-closed receipts for recorded gate decisions.

A portability receipt proves one thing honestly: the deterministic part of a
recorded promotion-gate decision (the five-state decision computed by
``gates._evaluate`` from a pinned candidate/baseline/points/thresholds bundle)
replays to exactly the same canonical bytes on any machine. It does NOT prove
that any benchmark ran, that any measurement is honest, or that any
quantization level should be promoted. Wall-clock fields are reported, never
gated; the engine's own PROMOTED status is a typed decision, never an
authorization to ship.

Design rules inherited from the estate portability pattern (FA4/TK):

- fail closed: every malformed input raises ``PortabilityError``; nothing is
  synthesized from a failure;
- parity is COMPUTED by re-running the gate decision in-package through the
  repo's own ``replay._decision`` machinery; the signer takes no verdict
  parameter and cannot assert a verdict;
- a parity-PASS receipt may honestly carry a BLOCKED or INVALID recorded
  decision: the engine's refusals are typed states with full decision dicts,
  and reproducing the same refusal is parity, not failure;
- input digests are keyed by run-RELATIVE POSIX paths with backslash and
  drive-prefix refusal, so Windows rundirs never leak platform separators
  into canonical bytes;
- canonical bytes are DELEGATED to ``gates._canonical``/``gates._hash`` (the
  repo's own idiom, default separators, allow_nan=False), never re-implemented;
- ``verify`` is probe-free: it re-renders the bundle and re-runs the decision
  from the receipt's embedded record alone, touching no files;
- probes MEASURE the engine's own deterministic controls and are reported,
  never gated;
- ``production_admission`` stays ``NOT_EVALUATED`` and no API in this module
  can change it.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from .gates import _canonical, _evaluate, _hash
from .pareto import (DEFAULT_POLICY, FRONTIER_POLICIES, QuantPoint,
                     _dominates, pareto_frontier)
from .replay import _decision as _gate_decision
from .replay import record_replay, replay_from_receipt

__all__ = [
    "GENESIS",
    "SCHEMA",
    "SIGNATURE",
    "PortabilityError",
    "build_synth_rundir",
    "hash_inputs",
    "normalize_relpath",
    "probe_engines",
    "probe_machine",
    "replay_gate_record",
    "render_spec",
    "strict_load",
]

GENESIS = "0" * 64
SCHEMA = "quant-curve/portability-receipt/v1"
SIGNATURE = "UNSIGNED_HONEST"  # proves order, not identity
PRODUCTION_ADMISSION = "NOT_EVALUATED"
LABELS_HONESTY = {
    "parity": "DERIVED",
    "recorded_status": "REPORTED",
    "replay_status": "DERIVED",
    "bundle_sha256": "DERIVED",
    "record_sha256": "DERIVED",
    "wall_ms": "REPORTED",
    "controls": "MEASURED",
    "production_admission": "REPORTED",
}


class PortabilityError(ValueError):
    """A portability input is malformed, ambiguous, or unverifiable."""


# ---------------------------------------------------------------------------
# Run-relative input paths
# ---------------------------------------------------------------------------

def normalize_relpath(path):
    """Return the run-relative POSIX key for ``path``.

    Backslashes are normalized to forward slashes so a Windows rundir and a
    POSIX rundir of the same files produce identical canonical bytes.
    Absolute paths, drive prefixes, and ``..`` escapes are refused: input
    keys must be relative to the rundir root.
    """
    if not isinstance(path, (str, os.PathLike)):
        raise PortabilityError("input path must be a string or path-like")
    text = str(path).replace("\\", "/")
    if not text:
        raise PortabilityError("input path is empty")
    posix = PurePosixPath(text)
    if posix.is_absolute() or text.startswith("/"):
        raise PortabilityError("input path must be run-relative, not absolute")
    parts = []
    for part in posix.parts:
        if part in (".", "/"):
            continue
        if part == "..":
            raise PortabilityError("input path must not escape the rundir")
        parts.append(part)
    if not parts:
        raise PortabilityError("input path normalizes to nothing")
    key = "/".join(parts)
    if "\\" in key:
        raise PortabilityError("input path still contains a backslash")
    if ":" in key:
        raise PortabilityError("input path must be run-relative, not a drive or URL")
    return key


def hash_inputs(rundir):
    """Hash every file under ``rundir`` keyed by run-relative POSIX path.

    Returns ``{relpath: {"sha256": hex, "bytes": n}}`` with sorted keys so the
    mapping renders to deterministic canonical bytes. An empty rundir or an
    unreadable file raises ``PortabilityError``: never hash a partial bundle.
    """
    root = Path(rundir)
    if not root.is_dir():
        raise PortabilityError("rundir must be an existing directory")
    entries = {}
    for path in sorted(root.rglob("*")):
        if path.is_dir():
            continue
        relpath = normalize_relpath(path.relative_to(root))
        if relpath in entries:
            raise PortabilityError(f"duplicate input key: {relpath}")
        try:
            payload = path.read_bytes()
        except OSError as exc:
            raise PortabilityError(f"input is unreadable: {relpath}") from exc
        entries[relpath] = {
            "sha256": hashlib.sha256(payload).hexdigest(),
            "bytes": len(payload),
        }
    if not entries:
        raise PortabilityError("rundir contains no input files")
    return dict(sorted(entries.items()))


# ---------------------------------------------------------------------------
# Bool-flag spec rendering (canonical bytes delegated to the engine)
# ---------------------------------------------------------------------------

def render_spec(spec):
    """Render a bool-flag spec to deterministic canonical JSON text.

    Every value must be a Python ``bool``: a spec is a set of flags, not a
    config dump. Values are sorted by key and rendered through the engine's
    canonical JSON idiom so the same flags produce the same bytes everywhere.
    """
    if not isinstance(spec, Mapping) or not spec:
        raise PortabilityError("spec must be a non-empty mapping of flags")
    rendered = {}
    for key, value in spec.items():
        if not isinstance(key, str) or not key:
            raise PortabilityError("spec keys must be non-empty strings")
        if type(value) is not bool:
            raise PortabilityError(f"spec flag {key!r} must be a bool")
        rendered[key] = value
    return _canonical(dict(sorted(rendered.items()))).decode("utf-8")


def _point_dict(point):
    return {"level": point.level, "model_revision": point.model_revision,
            "quality": point.quality, "quality_metric": point.quality_metric,
            "memory_gb": point.memory_gb,
            "throughput_tok_s": point.throughput_tok_s,
            "measured": point.measured}


def build_synth_rundir(flags):
    """Build an in-memory synthetic rundir of gate records from bool flags.

    Flags (all bool, any subset; unknown flags are refused):

    - ``promoted_clear``: the candidate clears every promotion threshold and
      sits on the frontier (engine status PROMOTED);
    - ``no_baseline``: no measured baseline is available (engine BLOCKED);
    - ``revision_mismatch``: candidate and baseline revisions differ
      (engine INVALID);
    - ``unmeasured_candidate``: the candidate is an unmeasured placeholder
      (engine BLOCKED);
    - ``multi_run``: emit three records instead of one.

    Returns ``(spec_text, {relpath: payload bytes})``. Every recorded decision
    is COMPUTED by the engine itself; nothing is synthesized here.
    """
    if not isinstance(flags, Mapping) or not flags:
        raise PortabilityError("flags must be a non-empty mapping of bools")
    known = {"promoted_clear", "no_baseline", "revision_mismatch",
             "unmeasured_candidate", "multi_run"}
    for key, value in flags.items():
        if key not in known:
            raise PortabilityError(f"unknown synth flag: {key!r}")
        if type(value) is not bool:
            raise PortabilityError(f"synth flag {key!r} must be a bool")
    spec_text = render_spec(flags)
    revision = "r" + "1" * 39
    baseline = QuantPoint(level="FP16", model_revision=revision,
                          quality=0.800, quality_metric="mmlu_acc",
                          memory_gb=14.0, throughput_tok_s=120.0)
    if flags.get("promoted_clear"):
        candidate = QuantPoint(level="Q8_0", model_revision=revision,
                                quality=0.790, quality_metric="mmlu_acc",
                                memory_gb=8.0, throughput_tok_s=180.0)
    else:
        candidate = QuantPoint(level="Q8_0", model_revision=revision,
                                quality=0.740, quality_metric="mmlu_acc",
                                memory_gb=8.0, throughput_tok_s=180.0)
    if flags.get("no_baseline"):
        baseline = None
    if flags.get("revision_mismatch"):
        baseline = QuantPoint(level="FP16", model_revision="r" + "2" * 39,
                              quality=0.800, quality_metric="mmlu_acc",
                              memory_gb=14.0)
    if flags.get("unmeasured_candidate"):
        candidate = QuantPoint(level="Q4_K_M", model_revision=revision,
                               quality=0.0, quality_metric="mmlu_acc",
                               memory_gb=4.0, measured=False)
    points = [p for p in (baseline, candidate) if p is not None]
    thresholds = {"min_retention": 0.98, "min_memory_reduction": 0.25}
    records = [{"relpath": "runs/gate-000000.json"}]
    if flags.get("multi_run"):
        records.append({"relpath": "runs/gate-000001.json"})
        records.append({"relpath": "runs/gate-000002.json"})
    files = {}
    for record in records:
        inputs = {"candidate": _point_dict(candidate),
                  "baseline": None if baseline is None else _point_dict(baseline),
                  "all_points": [_point_dict(p) for p in points],
                  "thresholds": dict(thresholds)}
        decision = _gate_decision(inputs, DEFAULT_POLICY)
        body = {"relpath": record["relpath"], "policy": DEFAULT_POLICY,
                "inputs": inputs, "recorded_decision": decision}
        payload = _canonical(body)
        files[record["relpath"].split("/", 1)[1]] = payload
    return spec_text, files


# ---------------------------------------------------------------------------
# Strict JSON loading (duplicate keys / NaN / Infinity are refused)
# ---------------------------------------------------------------------------

def _strict_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PortabilityError(f"duplicate JSON object field: {key}")
        result[key] = value
    return result


def _strict_constant(name):
    raise PortabilityError(f"non-finite JSON constant refused: {name}")


def strict_load(text):
    """Parse JSON text refusing duplicate keys, NaN, and Infinity."""
    if isinstance(text, (bytes, bytearray)):
        try:
            text = bytes(text).decode("utf-8")
        except UnicodeError as exc:
            raise PortabilityError("receipt text is not valid UTF-8") from exc
    if not isinstance(text, str):
        raise PortabilityError("receipt text must be a string or bytes")
    try:
        return json.loads(
            text,
            object_pairs_hook=_strict_pairs,
            parse_constant=_strict_constant,
        )
    except PortabilityError:
        raise
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise PortabilityError("receipt text is not valid JSON") from exc


# ---------------------------------------------------------------------------
# Reference replay: the deterministic core re-run in-package
# ---------------------------------------------------------------------------

def _validate_record(record):
    if not isinstance(record, Mapping):
        raise PortabilityError("record must be a mapping")
    for field in ("relpath", "policy", "inputs", "recorded_decision"):
        if field not in record:
            raise PortabilityError(f"record is missing field: {field}")
    if record["relpath"] != normalize_relpath(record["relpath"]):
        raise PortabilityError("record relpath is not in normalized form")
    if (not isinstance(record["policy"], str)
            or record["policy"] not in FRONTIER_POLICIES):
        raise PortabilityError("record carries an unregistered frontier policy")
    decision = record["recorded_decision"]
    if not isinstance(decision, Mapping) or "status" not in decision:
        raise PortabilityError("recorded decision must be a decision mapping")


def replay_gate_record(record):
    """Re-run the gate decision over a recorded input bundle.

    Returns a typed split (never a bare exception): ``replay_status`` is the
    engine's five-state status and ``replay_decision`` the recomputed decision
    dict. Malformed records raise ``PortabilityError``: a malformed record is
    not evidence and gets no receipt.
    """
    _validate_record(record)
    try:
        decision = _gate_decision(record["inputs"], record["policy"])
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise PortabilityError(
            f"record inputs fail the gate contract: {exc}") from exc
    return {"replay_status": decision["status"], "replay_decision": decision}


def _compute_verdict(record, replay):
    """Compute the parity verdict from a record and its reference replay.

    The engine's refusals (BLOCKED, INVALID) are typed states with full
    decision dicts: reproducing the same refusal is parity, not failure.
    Python equality collapses False/0 and 1/1.0, so parity compares canonical
    JSON bytes of the complete decision, never selected fields.
    """
    reasons = []
    recorded = record["recorded_decision"]
    if _canonical(replay["replay_decision"]) != _canonical(recorded):
        reasons.append("replayed decision differs from recorded decision")
    parity = "PASS" if not reasons else "FAIL"
    return {
        "parity": parity,
        "recorded_status": recorded["status"],
        "replay_status": replay["replay_status"],
        "fail_reasons": reasons,
        "labels": dict(LABELS_HONESTY),
    }


# ---------------------------------------------------------------------------
# The portability chain
# ---------------------------------------------------------------------------

class PortabilityChain:
    """Hash-chained portability receipts over recorded gate decisions."""

    def __init__(self, spec=None, inputs=None):
        if spec is not None:
            if not isinstance(spec, str) or not spec:
                raise PortabilityError("spec must be rendered spec text")
            self.spec = spec
        else:
            self.spec = render_spec({"unspecified": True})
        if inputs is not None:
            if not isinstance(inputs, Mapping) or not inputs:
                raise PortabilityError("inputs must be a non-empty mapping")
            for key, value in inputs.items():
                if key != normalize_relpath(key):
                    raise PortabilityError(f"input key is not normalized: {key}")
                if (not isinstance(value, Mapping)
                        or set(value) != {"sha256", "bytes"}
                        or not isinstance(value["sha256"], str)
                        or len(value["sha256"]) != 64
                        or type(value["bytes"]) is not int):
                    raise PortabilityError(f"input entry is malformed: {key}")
            self.inputs = dict(sorted(inputs.items()))
        else:
            self.inputs = {}
        self.bundle = {"spec": self.spec, "inputs": self.inputs}
        self.bundle_sha256 = _hash(self.bundle)
        self.chain = []

    def sign(self, record):
        """Sign one recorded gate decision: replay it, compute parity, append.

        The verdict is COMPUTED. There is no verdict parameter and no way to
        assert parity: an honestly failing record produces a parity-FAIL
        receipt, which is valid evidence, never a signing error.
        """
        _validate_record(record)
        started = time.perf_counter()
        replay = replay_gate_record(record)
        verdict = _compute_verdict(record, replay)
        wall_ms = round((time.perf_counter() - started) * 1000.0, 3)
        body = {
            "schema": SCHEMA,
            "signature": SIGNATURE,
            "prev_hash": self.chain[-1]["self_hash"] if self.chain else GENESIS,
            "bundle_sha256": self.bundle_sha256,
            "bundle": self.bundle,
            "record": dict(record),
            "record_sha256": _hash(dict(record)),
            "verdict": verdict,
            "wall_ms": wall_ms,
            "production_admission": PRODUCTION_ADMISSION,
        }
        body["self_hash"] = _hash(body)
        self.chain.append(body)
        return body

    def verify(self):
        """Fail-closed, probe-free verification of the whole chain."""
        return verify_receipts(self.chain)

    def dumps(self):
        """Render the chain as strict canonical JSON text."""
        return _canonical(self.chain).decode("utf-8")


def verify_receipts(chain):
    """Re-render and re-run a chain of receipts; return ``(ok, reasons)``.

    The chain may be a list of receipt mappings or strict JSON text. Nothing
    is read from the filesystem: verification runs purely on embedded data.
    """
    reasons = []
    if isinstance(chain, (str, bytes, bytearray)):
        try:
            chain = strict_load(chain)
        except PortabilityError as exc:
            return False, [f"strict load refused: {exc}"]
    if not isinstance(chain, list) or not chain:
        return False, ["chain must be a non-empty list of receipts"]
    prev = GENESIS
    for index, receipt in enumerate(chain):
        if not isinstance(receipt, Mapping):
            reasons.append(f"receipt {index} is not an object")
            continue
        for field in ("schema", "signature", "prev_hash", "self_hash",
                      "bundle_sha256", "bundle", "record", "record_sha256",
                      "verdict", "wall_ms", "production_admission"):
            if field not in receipt:
                reasons.append(f"receipt {index} is missing field: {field}")
        if reasons:
            continue
        if receipt["schema"] != SCHEMA or receipt["signature"] != SIGNATURE:
            reasons.append(f"receipt {index} has an unsupported schema or signature")
            continue
        if receipt["prev_hash"] != prev:
            reasons.append(f"receipt {index} does not link to its predecessor")
            continue
        claimed = receipt["self_hash"]
        if not isinstance(claimed, str) or len(claimed) != 64:
            reasons.append(f"receipt {index} self_hash is malformed")
            continue
        check = dict(receipt)
        check.pop("self_hash")
        if _hash(check) != claimed:
            reasons.append(f"receipt {index} self_hash does not cover its bytes")
            continue
        if receipt["production_admission"] != PRODUCTION_ADMISSION:
            reasons.append(f"receipt {index} claims an admission decision")
            continue
        bundle = receipt["bundle"]
        if (not isinstance(bundle, Mapping)
                or _hash(bundle) != receipt["bundle_sha256"]):
            reasons.append(f"receipt {index} bundle does not render to its digest")
            continue
        record = receipt["record"]
        if _hash(record) != receipt["record_sha256"]:
            reasons.append(f"receipt {index} record does not render to its digest")
            continue
        try:
            replay = replay_gate_record(record)
            verdict = _compute_verdict(record, replay)
        except PortabilityError as exc:
            reasons.append(f"receipt {index} record fails replay: {exc}")
            continue
        if _hash(verdict) != _hash(receipt["verdict"]):
            reasons.append(f"receipt {index} stored verdict differs from replay")
            continue
        prev = claimed
    if reasons:
        return False, reasons
    return True, []


# ---------------------------------------------------------------------------
# Probes: measured, never gating
# ---------------------------------------------------------------------------

def probe_engines():
    """Measure the engine's own deterministic controls (10 controls, c1-c10).

    Every control runs the real engine code in-package and records PASS or
    FAIL. Controls are MEASURED evidence; they never gate anything: a FAIL
    control is reported honestly, not hidden.
    """
    controls = {}
    revision = "r" + "3" * 39
    baseline = QuantPoint(level="FP16", model_revision=revision,
                          quality=0.800, quality_metric="mmlu_acc",
                          memory_gb=14.0, throughput_tok_s=120.0)
    strong = QuantPoint(level="Q8_0", model_revision=revision,
                        quality=0.790, quality_metric="mmlu_acc",
                        memory_gb=8.0, throughput_tok_s=180.0)
    weak = QuantPoint(level="Q6_K", model_revision=revision,
                      quality=0.700, quality_metric="mmlu_acc",
                      memory_gb=10.0, throughput_tok_s=150.0)
    # c1: canonical bytes are deterministic and refuse NaN.
    sample = {"b": 1, "a": "x"}
    nan_refused = False
    try:
        _canonical({"v": float("nan")})
    except ValueError:
        nan_refused = True
    controls["c1"] = "PASS" if (
        _canonical(sample) == _canonical(json.loads(_canonical(sample).decode("utf-8")))
        and nan_refused
    ) else "FAIL"
    # c2: digests are stable across repeated computation.
    controls["c2"] = "PASS" if (_hash(sample) == _hash(sample)) else "FAIL"
    # c3: the frontier contains the strong point and excludes the dominated one.
    frontier = [p.level for p in pareto_frontier([baseline, strong, weak])]
    controls["c3"] = "PASS" if ("Q8_0" in frontier and "Q6_K" not in frontier
                                and "FP16" in frontier) else "FAIL"
    # c4: dominance is weak on both axes, strict on one.
    controls["c4"] = "PASS" if (
        _dominates(strong, weak) and not _dominates(weak, strong)
        and not _dominates(strong, strong)
    ) else "FAIL"
    # c5: unmeasured candidates are BLOCKED.
    unmeasured = QuantPoint(level="Q4_K_M", model_revision=revision,
                            quality=0.0, quality_metric="mmlu_acc",
                            memory_gb=4.0, measured=False)
    decision = _evaluate(unmeasured, baseline, [baseline, unmeasured], 0.98, 0.25,
                         FRONTIER_POLICIES[DEFAULT_POLICY])
    controls["c5"] = "PASS" if decision["status"] == "BLOCKED" else "FAIL"
    # c6: a missing baseline is BLOCKED, never fabricated.
    decision = _evaluate(strong, None, [strong], 0.98, 0.25,
                         FRONTIER_POLICIES[DEFAULT_POLICY])
    controls["c6"] = "PASS" if decision["status"] == "BLOCKED" else "FAIL"
    # c7: cross-revision comparison is INVALID, not evidence.
    other_rev = QuantPoint(level="FP16", model_revision="r" + "4" * 39,
                           quality=0.800, quality_metric="mmlu_acc",
                           memory_gb=14.0)
    decision = _evaluate(strong, other_rev, [strong, other_rev], 0.98, 0.25,
                         FRONTIER_POLICIES[DEFAULT_POLICY])
    controls["c7"] = "PASS" if decision["status"] == "INVALID" else "FAIL"
    # c8: a threshold-clearing frontier candidate is PROMOTED.
    decision = _evaluate(strong, baseline, [baseline, strong, weak], 0.98, 0.25,
                         FRONTIER_POLICIES[DEFAULT_POLICY])
    controls["c8"] = "PASS" if decision["status"] == "PROMOTED" else "FAIL"
    # c9: a below-threshold candidate is MEASURED, not PROMOTED.
    decision = _evaluate(weak, baseline, [baseline, strong, weak], 0.98, 0.25,
                         FRONTIER_POLICIES[DEFAULT_POLICY])
    controls["c9"] = "PASS" if decision["status"] == "MEASURED" else "FAIL"
    # c10: the repo's own replay envelope round-trips byte-exactly.
    envelope = record_replay(strong, baseline, [baseline, strong, weak])
    replayed = replay_from_receipt(envelope)
    controls["c10"] = "PASS" if (
        _canonical(replayed) == _canonical(envelope["decision"])
    ) else "FAIL"
    return {
        "state": "MEASURED",
        "controls": controls,
        "labels": {"controls": "MEASURED"},
    }


def probe_machine():
    """Report machine facts as numbers or UNAVAILABLE; never gate on them."""
    cpu = os.cpu_count()
    ram_bytes = None
    try:
        ram_bytes = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        ram_bytes = None  # not a POSIX-visible host: report, do not guess
    return {
        "cpu": cpu if isinstance(cpu, int) and cpu > 0 else "UNAVAILABLE",
        "ram_bytes": ram_bytes if isinstance(ram_bytes, int) and ram_bytes > 0
                     else "UNAVAILABLE",
        "labels": {"cpu": "REPORTED", "ram_bytes": "REPORTED"},
    }
