#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Exercise every AgroDuet REST endpoint of a running API with curl and log status, time and a body excerpt.
# Usage (from prototype/, API started with: .venv/Scripts/python.exe -m uvicorn agroduet.api.main:app --port 8000):
#   bash validation/integration/api_smoke.sh [http://127.0.0.1:8000] > validation/results/api_smoke.txt
# Since the review fixes of 2026-11-30 the edge endpoints and GET /observations need a token: start the API
# and this script with the same AGRODUET_EDGE_TOKEN (sent as a bearer token), or start the API with
# AGRODUET_EDGE_AUTH=off for a local lab run.
set -u
API="${1:-http://127.0.0.1:8000}"
V1="$API/api/v1"
DEV="smoke-$(date +%s)"
NOW="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
UUID() { python - <<'PY' 2>/dev/null || cat /proc/sys/kernel/random/uuid
import uuid; print(uuid.uuid4())
PY
}
E1=$(UUID); E2=$(UUID); OBS=$(UUID)

call() {  # call METHOD URL [JSON_BODY]
  local method="$1" url="$2" body="${3:-}" out code time
  local auth=()
  if [ -n "${AGRODUET_EDGE_TOKEN:-}" ]; then auth=(-H "Authorization: Bearer $AGRODUET_EDGE_TOKEN"); fi
  if [ -n "$body" ]; then
    out=$(curl -s -X "$method" "${auth[@]}" -H "Content-Type: application/json" --data "$body" -w $'\n%{http_code} %{time_total}' "$url")
  else
    out=$(curl -s -X "$method" "${auth[@]}" -w $'\n%{http_code} %{time_total}' "$url")
  fi
  code=$(printf '%s' "$out" | tail -n 1)
  printf '%s %s -> HTTP %s s\n' "$method" "${url#$API}" "$code"
  printf '%s' "$out" | sed '$d' | head -c 600 | tr '\n' ' '
  printf '\n\n'
}

echo "# AgroDuet API smoke test against $API ($NOW)"
call GET "$V1/health"
call GET "$V1/sites"
call GET "$V1/fields"
call GET "$V1/fields/dlg-ww-01/riskcard?date=2018-06-20&lang=en"
call GET "$V1/fields/dlg-ww-01/riskcard?date=2024-05-20&lang=de&price_eur_t=250&treatment_cost_eur_ha=50"
call GET "$V1/fields/dlg-wb-01/riskcard?date=2024-04-25&lang=lt"
call GET "$V1/fields/dlg-ww-02-irr/riskcard?date=2018-06-20&lang=el"
call GET "$V1/fields/ach-wb-01/riskcard?date=2025-02-20&lang=en"
call GET "$V1/fields/dlg-ww-01/riskcard?lang=en"
call GET "$V1/fields/no-such-field/riskcard?date=2024-05-20"
call GET "$V1/fields/dlg-ww-01/riskcard?date=2099-01-01"
call GET "$V1/fields/dlg-ww-01/timeseries?start=2018-04-01&end=2018-07-31"
EV="[{\"event_id\":\"$E1\",\"device_id\":\"$DEV\",\"seq\":1,\"ts\":\"$NOW\",\"variable\":\"air_temperature\",\"value\":12.5,\"unit\":\"degC\"},{\"event_id\":\"$E2\",\"device_id\":\"$DEV\",\"seq\":2,\"ts\":\"$NOW\",\"variable\":\"leaf_wetness\",\"value\":1,\"unit\":\"1\"}]"
call POST "$V1/edge/events" "$EV"
call POST "$V1/edge/events" "$EV"
AL="[{\"alert_id\":\"$DEV-frost-1\",\"device_id\":\"$DEV\",\"ts\":\"$NOW\",\"kind\":\"frost\",\"level\":\"moderate\",\"message_key\":\"alert.frost\"}]"
call POST "$V1/edge/alerts" "$AL"
call GET "$V1/edge/alerts?device_id=$DEV"
OB="{\"client_id\":\"$OBS\",\"field_id\":\"dlg-ww-01\",\"observed_at\":\"$NOW\",\"kind\":\"disease\",\"disease\":\"septoria_tritici\",\"severity\":2,\"zadoks\":11,\"note\":\"api smoke test\"}"
call POST "$V1/observations" "$OB"
call POST "$V1/observations" "$OB"
call GET "$V1/observations?field_id=dlg-ww-01&limit=5"
call GET "$V1/datasources"
call GET "$V1/eo/scenes?field_id=dlg-ww-01&start=2024-05-01&end=2024-05-31"
call GET "$V1/eo/scenes?field_id=dlg-ww-01"
call GET "$V1/i18n/lt"
call GET "$API/openapi.json"
call GET "$API/docs"
call GET "$API/"
call GET "$API/sw.js"
call GET "$API/manifest.webmanifest"
