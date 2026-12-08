### Inspecionar table
sudo docker exec postgres-db psql -P pager=off -U draco_user -d fiware_data \
  -c 'SELECT * FROM openiot."<table>";'

### Send reading
mosquitto_pub -h localhost -p 1883 -t "/water4a/watermeter001/attrs" \
  -m '{"waterConsumption": 15, "alarmStopsLeaks": 1, "maxFlow": 1}'
