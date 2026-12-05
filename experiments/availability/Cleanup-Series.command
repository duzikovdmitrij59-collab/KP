#!/bin/bash
set -e
cd -- "$(dirname -- "$0")"
exec python3 run_series.py --cleanup
