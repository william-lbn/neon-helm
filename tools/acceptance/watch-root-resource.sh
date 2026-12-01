set -eu
export NEON_ROOT_READER="${NEON_ROOT_READER:-$(dirname "$0")/read-root-resource.py}"
python3 -B - "$@" <<'PY'
import json
import os
import pathlib
import subprocess
import sys
import time


PHASES = ("grow", "shrink", "regrow", "automatic-return")
OBSERVATION_SECONDS = 1800
READ_SECONDS = 35
POLL_SECONDS = 5


def positive_integer(value):
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal() and int(value) > 0:
        return int(value)
    raise ValueError("Expected a positive integer")


def root_sample(view, index):
    instance = view["instance"]
    if not instance["vm_uid"] or not instance["compute_instance_id"]:
        raise ValueError("Missing original VM or Compute identity")
    positive_integer(instance["pg_boot_id"])
    actual = view["actual"]
    return {
        "at": view["at"],
        "sampleIndex": index,
        "guestMemTotalBytes": positive_integer(actual["guest_mem_total_bytes"]),
        "rootHardLimitBytes": positive_integer(actual["memory_max_bytes"]),
        "ownerEpoch": positive_integer(view["ownerEpoch"]),
    }


def reached(phase, sample, baseline, growth, slot):
    guest = sample["guestMemTotalBytes"]
    hard_limit = sample["rootHardLimitBytes"]
    low_guest = baseline["guestMemTotalBytes"]
    low_hard_limit = baseline["rootHardLimitBytes"]
    tolerance = slot // 8
    if phase in ("shrink", "automatic-return"):
        return abs(guest - low_guest) <= tolerance and hard_limit == low_hard_limit

    # Guest MemTotal can differ slightly from the VM slot. The cgroup hard
    # limit is independently sized and can change by much less than one slot.
    if guest < low_guest + slot - tolerance or hard_limit <= low_hard_limit:
        return False
    if phase == "grow":
        return True
    return (abs(guest - growth["guestMemTotalBytes"]) <= tolerance
            and hard_limit == growth["rootHardLimitBytes"])


def save(out, report):
    pending = out / ".receipt.part"
    with pending.open("w", encoding="utf-8") as file:
        file.write(json.dumps(report, indent=2) + "\n")
        file.flush()
        os.fsync(file.fileno())
    pending.replace(out / "receipt.json")


def conclude(out, report, status, reason=None):
    report["status"] = status
    if reason is not None:
        report["reason"] = reason
    save(out, report)
    print(json.dumps(report))
    return 0 if status == "completed" else 1


def main():
    os.umask(0o077)
    if len(sys.argv) != 5:
        raise SystemExit("Expected SOCKET_PATH VM_UID OUT SLOT_BYTES")
    socket, uid, out_path, slot_value = sys.argv[1:]
    slot = positive_integer(slot_value)
    out = pathlib.Path(out_path)
    try:
        out.mkdir(mode=0o700)
    except FileExistsError:
        raise SystemExit("Original observer exists; inspect it instead of replaying") from None

    deadline = time.monotonic() + OBSERVATION_SECONDS
    report = {"status": "observing", "vmUID": uid, "readOnly": True,
              "slotBytes": slot, "phases": {}}
    save(out, report)
    phases = report["phases"]
    index = 0
    command = ["python3", "-B", os.environ["NEON_ROOT_READER"], socket, uid]
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            result = subprocess.run(command, capture_output=True, text=True,
                                    timeout=min(READ_SECONDS, remaining))
            read_error = result.stderr if result.returncode else None
        except subprocess.TimeoutExpired:
            read_error = "Root resource read timed out\n"
        if read_error is not None:
            with (out / "read-errors.private.log").open("a", encoding="utf-8") as file:
                file.write(read_error or "Root resource read failed\n")
        else:
            try:
                view = json.loads(result.stdout)
                index += 1
                sample = root_sample(view, index)
            except (KeyError, TypeError, ValueError):
                return conclude(out, report, "failed", "Invalid Root resource observation")
            with (out / "root-observations.jsonl").open("a", encoding="utf-8") as file:
                file.write(json.dumps(view) + "\n")

            instance = view["instance"]
            if instance["vm_uid"] != uid or report.get("instance", instance) != instance:
                return conclude(out, report, "failed", "Original VM, Compute or PostgreSQL boot changed")
            current_guest = sample["guestMemTotalBytes"]
            if "baseline" not in report:
                report.update(instance=instance, baseline=sample,
                              baselineGuestMemTotalBytes=current_guest, peakGuestMemTotalBytes=current_guest)
            else:
                phase = PHASES[len(phases)]
                if reached(phase, sample, report["baseline"], phases.get("grow"), slot):
                    phases[phase] = sample
            report.update(currentGuestMemTotalBytes=current_guest,
                          peakGuestMemTotalBytes=max(report["peakGuestMemTotalBytes"], current_guest),
                          guestGrowthObserved="grow" in phases,
                          guestGrowthAndShrinkObserved="shrink" in phases)
            if len(phases) == len(PHASES):
                report["completedAt"] = sample["at"]
                return conclude(out, report, "completed")
            save(out, report)
        time.sleep(min(POLL_SECONDS, max(0, deadline - time.monotonic())))

    missing = PHASES[len(phases)] if "baseline" in report else "baseline"
    return conclude(out, report, "observation-ended", "Root observation deadline reached before " + missing)


if __name__ == "__main__":
    sys.exit(main())
PY
