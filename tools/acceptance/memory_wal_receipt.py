"""Read all three original Safekeepers for an already confirmed SQL commit."""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile

from memory_cycle import PHASES
from memory_wal import WalProofError, verify_wal


def kubernetes_json(*parts, timeout):
    seconds = max(1, math.ceil(timeout))
    return json.loads(subprocess.check_output(
        ["kubectl", f"--request-timeout={seconds}s", *parts],
        timeout=timeout, stderr=subprocess.PIPE))


def kube(*parts, timeout):
    return kubernetes_json(*parts, "-o", "json", timeout=timeout)


def raw(path, *, timeout):
    return kubernetes_json("get", "--raw", path, timeout=timeout)


def write_receipt(path, data):
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         delete=False) as stream:
            temp = Path(stream.name)
            json.dump(data, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def verify_committed_receipt(directory):
    if not os.environ.get("KUBECONFIG"):
        raise WalProofError("explicit_kubeconfig_required")
    destination = directory / "wal-proof.json"
    if destination.exists():
        raise WalProofError("original_wal_proof_already_exists")
    management = json.loads((directory / "receipt.json").read_bytes())
    bind_bytes = (directory / "wal-binding.private.json").read_bytes()
    proof_bytes = (directory / "application-probe/receipt.json").read_bytes()
    binding, app = json.loads(bind_bytes), json.loads(proof_bytes)
    binding_hash = hashlib.sha256(bind_bytes).hexdigest()
    app_hash = hashlib.sha256(proof_bytes).hexdigest()
    if (management["status"] != "completed" or set(management["phases"]) != set(PHASES) or
            management["walBindingSHA256"] != binding_hash or
            management["applicationProbe"]["receiptSHA256"] != app_hash or
            management["applicationProbe"]["runID"] != app["runID"] or
            management["vmUID"] != binding["writer"]["vmUID"] or
            management["pgInstance"]["compute_instance_id"] != binding["writer"]["computeInstanceID"] or
            app["status"] != "completed" or app["verification"]["status"] != "PASS"):
        raise WalProofError("original_management_wal_and_sql_receipts_do_not_match")
    marker = app["lastCommit"]
    if (marker["sequence"] != app["committedSequence"] or
            marker["runID"] != app["runID"] or marker["synchronousCommit"] != "on" or
            marker["transactionSync"] != "on" or
            marker["sequence"] <= management["phases"]["automatic-return"]["sqlProbe"]["committedSequence"]):
        raise WalProofError("original_final_synchronous_commit_missing")
    evidence = verify_wal(kube, raw, binding, marker["insertLSN"], marker["flushLSN"])
    evidence.update(
        applicationReceiptSHA256=app_hash, walBindingSHA256=binding_hash, runID=app["runID"],
        commitSequence=marker["sequence"], commitXID=marker["transactionXID"],
    )
    write_receipt(destination, evidence)
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    result = verify_committed_receipt(args.directory)
    print(json.dumps({"status": result["status"], "commitSequence": result["commitSequence"],
                      "keepers": len(result["observations"])}))


if __name__ == "__main__":
    main()
