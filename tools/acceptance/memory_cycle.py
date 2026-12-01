"""Check the current run's settled DSGA actions against live memory facts."""

import base64
from datetime import datetime, timedelta
import hashlib
import json
import zlib


JOURNAL_ANNOTATION = "internal.autoscaling.neon.tech/dsga-journal-v1"
JOURNAL_MAX_BYTES = 2 << 20
PHASES = ("grow", "shrink", "regrow", "automatic-return")
STEPS = {
    "grow": {"reserve_host", "resize_vm", "guest_ready", "resize_pg", "finalize_budget", "resume_admission"},
    "shrink": {"quiesce", "resize_pg", "release_pg", "guest_ready", "resize_vm", "observe_vm",
               "finalize_budget", "resume_admission"},
}


def read_journal(vm):
    wrapped = json.loads(vm["metadata"]["annotations"][JOURNAL_ANNOTATION])
    if wrapped["version"] != 1 or wrapped["encoding"] != "zlib-v1":
        raise ValueError("Unexpected original journal encoding")
    decoder = zlib.decompressobj()
    raw = decoder.decompress(base64.b64decode(wrapped["data"], validate=True), JOURNAL_MAX_BYTES + 1)
    if len(raw) > JOURNAL_MAX_BYTES or not decoder.eof or decoder.unused_data:
        raise ValueError("Original journal is truncated or exceeds its byte limit")
    if hashlib.sha256(raw).hexdigest() != wrapped["sha256"]:
        raise ValueError("Original journal checksum differs")
    model = json.loads(raw)
    if model["vm_uid"] != vm["metadata"]["uid"] or model["incarnation"] != wrapped["incarnation"]:
        raise ValueError("Original journal VM or incarnation changed")
    return model


def check_journal_identity(baseline, current):
    for field in ("vm_uid", "incarnation", "pg_instance"):
        if current[field] != baseline[field]:
            raise ValueError(f"Original journal {field} changed")


def next_settled_resize(model, after_sequence, kind, vm_bytes, buffers, prior_generation):
    # closed_sequence is durable and stays ordered even as old history is evicted.
    records = [record for record in model["history"] if int(record["closed_sequence"]) > after_sequence]
    if not records or model["active"] is not None:
        return None
    if len(records) != 1:
        raise ValueError("More than one new resize settled before the phase could be observed")
    record = records[0]
    req = record["operation"]["request"]
    key = req["key"]
    if (record["outcome"] != "succeeded" or req["kind"] != kind or
            int(req["target_vm_memory_bytes"]) != vm_bytes or int(req["target_buffers"]) != buffers or
            key["instance"] != model["pg_instance"] or
            int(req["expected_capacity_generation"]) != prior_generation):
        raise ValueError("Next original resize did not settle with the expected identity and target")
    steps = {
        step["action"] for step in record["operation"]["steps"]
        if step["phase"] == "settled" and step["observation"]["result"] == "completed"
    }
    if not STEPS[kind] <= steps:
        raise ValueError("Original resize lacks the completed resource and service steps")
    return {
        "closedSequence": int(record["closed_sequence"]),
        "kind": kind,
        "operationKey": key,
        "expectedCapacityGeneration": prior_generation,
        "targetVmBytes": vm_bytes,
        "targetBuffers": buffers,
        "completedSteps": sorted(steps),
    }


def policy_generation(view, pg, low, high):
    generation = int(view["desired_generation"])
    bounds = view["desired"]
    if (int(view["postgres_version"]) != pg or generation <= 0 or
            generation != int(view["applied_generation"]) or
            (int(bounds["min_memory_mib"]) << 20) != low or
            (int(bounds["max_memory_mib"]) << 20) != high):
        raise ValueError("The original public automatic memory policy is not applied at the expected bounds")
    return generation


def wal_position(value):
    high, low = (int(part, 16) for part in value.split("/"))
    if not 0 <= low < 2**32 or not 0 <= high < 2**32:
        raise ValueError("Invalid PostgreSQL WAL LSN")
    return (high << 32) | low


def correlate_root_witness(management, root):
    """Match an independent private observer receipt to the current test instance."""
    if (management["status"] != "completed" or root["status"] != "completed" or
            root["readOnly"] is not True or management["pgInstance"] != root["instance"] or
            management["vmUID"] != root["vmUID"]):
        raise ValueError("Management and Root receipts do not describe the same completed observation")
    if set(management["phases"]) != set(PHASES) or set(root["phases"]) != set(PHASES):
        raise ValueError("Both receipts must contain the four current phases")
    root_base = root["baseline"]
    first_load = datetime.fromisoformat(management["loadWaves"]["1"]["submittedAt"])
    clock_tolerance = timedelta(seconds=5)
    if datetime.fromisoformat(root_base["at"]) > first_load + clock_tolerance:
        raise ValueError("Root baseline was not captured before the original SQL load")
    if root_base["rootHardLimitBytes"] != int(management["baselinePublicActual"]["work_memory_max_bytes"]):
        raise ValueError("Baseline hard limit observed by Root differs from the public readback")

    previous = root_base
    witness = {}
    for index, name in enumerate(PHASES):
        phase, observed = management["phases"][name], root["phases"][name]
        measured = datetime.fromisoformat(observed["at"])
        wave = "1" if index < 2 else "2"
        wave_start = datetime.fromisoformat(management["loadWaves"][wave]["submittedAt"])
        if (measured < wave_start - clock_tolerance or observed["sampleIndex"] <= previous["sampleIndex"] or
                measured <= datetime.fromisoformat(previous["at"])):
            raise ValueError(f"Root witness for {name} is outside the current ordered load phases")
        if (observed["rootHardLimitBytes"] != int(phase["publicActual"]["work_memory_max_bytes"]) or
                int(observed["ownerEpoch"]) != int(phase["native"]["ownerEpoch"])):
            raise ValueError(f"Root witness for {name} differs from current Owner and hard limit")
        if abs(datetime.fromisoformat(phase["native"]["at"]) - measured) > timedelta(seconds=120):
            raise ValueError(f"Root witness for {name} is outside the settled resource observation window")
        witness[name] = {"root": observed, "resize": phase["resize"]}
        previous = observed
    return witness
