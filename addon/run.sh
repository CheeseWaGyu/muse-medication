#!/bin/sh
set -e
# アドオン options (/data/options.json) からヘルパー写し先を読む
if [ -f /data/options.json ]; then
  MED_HELPER_LAST_TAKEN=$(python3 -c "import json;print(json.load(open('/data/options.json')).get('helper_last_taken',''))")
  MED_HELPER_TODAY_COUNT=$(python3 -c "import json;print(json.load(open('/data/options.json')).get('helper_today_count',''))")
  MED_MUSE_TOKEN=$(python3 -c "import json;print(json.load(open('/data/options.json')).get('muse_token',''))")
  MED_MQTT_HOST=$(python3 -c "import json;print(json.load(open('/data/options.json')).get('mqtt_host',''))")
  MED_MQTT_PORT=$(python3 -c "import json;print(json.load(open('/data/options.json')).get('mqtt_port',8883))")
  MED_MQTT_TLS=$(python3 -c "import json;print(str(json.load(open('/data/options.json')).get('mqtt_tls',True)).lower())")
  MED_MQTT_TLS_CA=$(python3 -c "import json;print(json.load(open('/data/options.json')).get('mqtt_tls_ca',''))")
  MED_MQTT_USERNAME=$(python3 -c "import json;print(json.load(open('/data/options.json')).get('mqtt_username',''))")
  MED_MQTT_PASSWORD=$(python3 -c "import json;print(json.load(open('/data/options.json')).get('mqtt_password',''))")
  export MED_HELPER_LAST_TAKEN MED_HELPER_TODAY_COUNT MED_MUSE_TOKEN
  export MED_MQTT_HOST MED_MQTT_PORT MED_MQTT_TLS MED_MQTT_TLS_CA
  export MED_MQTT_USERNAME MED_MQTT_PASSWORD
fi
exec python3 /srv/app/main.py
