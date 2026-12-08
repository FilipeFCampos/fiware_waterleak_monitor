#!/usr/bin/env bash
# Run from the host after `docker compose up -d --build`. Orion-LD is reached through Wilma on :1026.
ORION=http://localhost:1026
CTX='<https://smart-data-models.github.io/data-models/context.jsonld>; rel="http://www.w3.org/ns/json-ld#context"; type="application/ld+json"'

# 1) simulate a basin filling up (IoT Agent JSON topic: /<apikey>/<device_id>/attrs)
for v in 55 60 65 70; do
  mosquitto_pub -h localhost -p 1883 -t /water4a/watermeter003/attrs \
    -m "{\"waterConsumption\": $v, \"maxFlow\": 3.2, \"alarmStopsLeaks\": false}"
  sleep 8
done