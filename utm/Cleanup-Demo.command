#!/bin/bash
cd -- "$(dirname -- "$0")" || exit 1
python3 control.py cleanup
status=$?
if [ "$status" -ne 0 ]; then
  read -r -p "Нажмите Enter для закрытия…"
fi
exit "$status"
