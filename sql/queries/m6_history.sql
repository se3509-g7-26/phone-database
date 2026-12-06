-- Compare successive landed model snapshots. An ordered JSON array preserves
-- repeated cells and distinguishes absent fields from cells with null text.
WITH repeated AS (
    SELECT phone_key FROM phone_snapshot GROUP BY phone_key HAVING COUNT(*) > 1
), attributes(field) AS (
    VALUES ('name'), ('brand'), ('price'), ('year'), ('os'), ('internalmemory'), ('displaysize')
), observations AS (
    SELECT o.phone_key, o.retrieved_at, a.field,
           CASE WHEN a.field = 'name' THEN json_array(o.name)
                WHEN a.field = 'brand' THEN json_array(substr(o.name, 1, instr(o.name || ' ', ' ') - 1))
                ELSE (SELECT json_group_array(value_text) FROM (
                    SELECT s.value_text FROM specification s
                    WHERE s.phone_key = o.phone_key AND s.retrieved_at = o.retrieved_at
                      AND s.source_field = a.field
                    ORDER BY s.row_number
                ))
           END AS observed
    FROM phone_snapshot o JOIN repeated USING (phone_key) CROSS JOIN attributes a
), compared AS (
    SELECT *, LAG(observed) OVER (
        PARTITION BY phone_key, field ORDER BY retrieved_at
    ) AS previous
    FROM observations
)
SELECT a.field, COUNT(c.previous) AS compared_pairs,
       COUNT(CASE WHEN c.previous IS NOT NULL AND c.observed IS NOT c.previous THEN 1 END) AS changed_pairs,
       GROUP_CONCAT(CASE WHEN c.previous IS NOT NULL AND c.observed IS NOT c.previous
                         THEN p.source_id END) AS changed_source_ids
FROM attributes a LEFT JOIN compared c USING (field) LEFT JOIN phone p USING (phone_key)
GROUP BY a.field ORDER BY a.field;
