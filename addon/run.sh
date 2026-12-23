#!/bin/sh
set -e
# アドオン options (/data/options.json) からヘルパー写し先を読む
if [ -f /data/options.json ]; then
  MED_HELPER_LAST_TAKEN=$(python3 -c "import json;print(json.load(open('/data/options.json')).get('helper_last_taken',''))")
  MED_HELPER_TODAY_COUNT=$(python3 -c "import json;print(json.load(open('/data/options.json')).get('helper_today_count',''))")
  MED_MUSE_TOKEN=$(python3 -c "import json;print(json.load(open('/data/options.json')).get('muse_token',''))")
  export MED_HELPER_LAST_TAKEN MED_HELPER_TODAY_COUNT MED_MUSE_TOKEN
fi
exec python3 /srv/app/main.py
