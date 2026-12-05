#!/bin/bash
cd "$(dirname "$0")" || exit 1
exec python3 run_pair.py --continue-protected
