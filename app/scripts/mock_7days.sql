-- 7 days of mock readings (every 15 min, 4 basins) for the Draco table that Grafana reads.
-- Run:  sudo docker exec -i postgres-db psql -U draco_user -d fiware_data < scripts/mock_7days.sql
--
-- How it stays compatible with your table: it copies one existing row as a template (so every column Draco
-- created keeps a valid value) and overrides only recvtime, recvtimets, entityid, location, waterconsumption,
-- maxflow and alarmstopsleaks. Columns that do not exist in your table are ignored. The table must already
-- contain at least one row.
\set t 'openiot."urnx003angsix002dldx003awaterconsumptionobservedx003awatermeter"'

BEGIN;

-- Safety copy of what is there now (created only once).
CREATE TABLE IF NOT EXISTS openiot.mock_backup AS TABLE :t;

WITH win AS (SELECT now() - interval '7 days' AS t0),
basins(entityid, location, phase, base, amp) AS (VALUES
  ('urn:ngsi-ld:WaterConsumptionObserved:watermeter001', '{"type":"Point","coordinates":[-35.21079504232839,-5.836686596468229]}', 0.0, 38, 52),
  ('urn:ngsi-ld:WaterConsumptionObserved:watermeter002', '{"type":"Point","coordinates":[-35.21328320609012,-5.83106413047082]}',   1.3, 34, 40),
  ('urn:ngsi-ld:WaterConsumptionObserved:watermeter003', '{"type":"Point","coordinates":[-35.21612631817584,-5.828103148263934]}',  2.1, 30, 28),
  ('urn:ngsi-ld:WaterConsumptionObserved:watermeter004', '{"type":"Point","coordinates":[-35.22050809904949,-5.839149587539121]}',  3.4, 42, 18)),
steps AS (SELECT g AS ts FROM win, generate_series(win.t0, now(), interval '15 minutes') g),
calc AS (
  SELECT b.entityid, b.location, s.ts,
         -- daily cycle + three rain events (days 1.8, 4.3 and 6.8 of the window) + a little noise
         GREATEST(3, LEAST(99,
           b.base
           + 8 * sin(2 * pi() * extract(epoch FROM s.ts) / 86400 + b.phase)
           + b.amp * ( exp(-power((extract(epoch FROM s.ts - st.t0) / 86400 - 1.8) / 0.30, 2))
                     + 0.8 * exp(-power((extract(epoch FROM s.ts - st.t0) / 86400 - 4.3) / 0.35, 2))
                     + 1.1 * exp(-power((extract(epoch FROM s.ts - st.t0) / 86400 - 6.8) / 0.25, 2)) )
           + (random() - 0.5) * 2)) AS vol
  FROM basins b CROSS JOIN steps s CROSS JOIN win st),
tpl AS (SELECT x AS r FROM :t x LIMIT 1)
INSERT INTO :t
SELECT (jsonb_populate_record(tpl.r, jsonb_build_object(
         'recvtime',        to_char(c.ts AT TIME ZONE 'UTC', 'MM/DD/YYYY HH24:MI:SS'),
         'recvtimets',      (extract(epoch FROM c.ts) * 1000)::bigint,
         'entityid',        c.entityid,
         'location',        c.location,
         'waterconsumption', round(c.vol::numeric, 1)::text,
         'maxflow',         round((2.5 + random())::numeric, 1)::text,
         'alarmstopsleaks', CASE WHEN random() < 0.01 THEN 'true' ELSE 'false' END))).*
FROM calc c CROSS JOIN tpl;

COMMIT;

-- Check: expect 673 rows per basin, spanning 7 days
SELECT entityid, count(*) AS rows,
       min(to_timestamp(recvtime, 'MM/DD/YYYY HH24:MI:SS')) AS first_reading,
       max(to_timestamp(recvtime, 'MM/DD/YYYY HH24:MI:SS')) AS last_reading
FROM :t GROUP BY entityid ORDER BY entityid;

-- To undo everything and go back to what you had:
--   TRUNCATE :t;  INSERT INTO :t SELECT * FROM openiot.mock_backup;