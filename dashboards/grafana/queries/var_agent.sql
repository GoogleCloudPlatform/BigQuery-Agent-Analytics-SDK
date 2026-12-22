-- Variable: agent dropdown options.
-- Lists every agent active in the time range, alphabetically.
-- The LIMIT is a defensive cap, not an expected truncation: agent cardinality
-- is normally a handful of names, so 1000 only bites on a runaway deployment
-- that would otherwise hand Grafana more options than its frontend can render.
-- Truncation drops the alphabetically last agents; narrow the dashboard's time
-- range so the window holds fewer than 1000 agents to bring them back, or type
-- the agent name straight into the picker, which accepts custom values.
-- agent != '' keeps a blank name out of the list. An import of the gallery
-- export has no saved selection, and Grafana then starts the variable at ''
-- and keeps it if an option matches, so one blank-named event would narrow
-- every panel to itself instead of All. The panels still count such events
-- under All.
SELECT DISTINCT agent
FROM `${project}.${dataset}.${table}`
WHERE $__timeFilter(timestamp)
  AND agent IS NOT NULL
  AND agent != ''
ORDER BY agent
LIMIT 1000
