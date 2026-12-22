#!/usr/bin/env bash
# Daily sync wrapper: appends timestamped output to data/sync.log (mirrors run-sync.ps1).
cd "$(dirname "$0")"
mkdir -p data
stamp=$(date '+%Y-%m-%d %H:%M:%S')
echo "==== $stamp ====" >> data/sync.log
.venv/bin/python eb_sync.py sync >> data/sync.log 2>&1
exit $?
