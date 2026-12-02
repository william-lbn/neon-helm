#!/usr/bin/env python3
"""Project the release's four pinned Guests onto the original site's Catalog."""
import argparse
import json
from pathlib import Path
from standard_guest_successor import project


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--package",type=Path,required=True)
    p.add_argument("--original",type=Path,required=True)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--carriers-only",action="store_true",help="Change only disk and kernel runtime carriers")
    args=p.parse_args()
    lock=json.loads((args.package/"standard-source-lock.json").read_bytes())
    projected=project(json.loads(args.original.read_bytes()),lock["guestRelease"],carriers_only=args.carriers_only)
    with args.out.open("xb") as target:
        target.write((json.dumps(projected,sort_keys=True,separators=(",",":"),allow_nan=False)+"\n").encode())


if __name__=="__main__":
    main()
