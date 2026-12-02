#!/usr/bin/env python3
import subprocess
import sys
from standard_neonvm_crd import main

if __name__ == "__main__":
    try:
        main()
    except (KeyError, ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
