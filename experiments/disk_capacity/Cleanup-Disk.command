#!/bin/bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
python3 run_disk.py --cleanup
