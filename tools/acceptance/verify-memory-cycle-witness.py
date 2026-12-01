"""Correlate management and independent Root observations without contacting the cluster."""

import argparse
import hashlib
import json
import os
from pathlib import Path

from memory_cycle import correlate_root_witness


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("management", type=Path)
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    management, root = args.management.read_bytes(), args.root.read_bytes()
    report = {
        "status": "WITNESSES_MATCH",
        "scope": "ORIGINAL_PG_VM_RUNNER_AND_ROOT_MEMORY_CYCLE",
        "managementSHA256": hashlib.sha256(management).hexdigest(),
        "rootSHA256": hashlib.sha256(root).hexdigest(),
        "phases": correlate_root_witness(json.loads(management), json.loads(root)),
    }
    with args.out.open("x") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
