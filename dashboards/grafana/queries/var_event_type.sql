-- Variable: event_type dropdown options.
-- event_type != '' keeps a blank event type out of the list, for the reason
-- given in the agent variable's query.
SELECT DISTINCT event_type FROM `${project}.${dataset}.${table}` WHERE event_type IS NOT NULL AND event_type != '' AND $__timeFilter(timestamp) ORDER BY event_type
