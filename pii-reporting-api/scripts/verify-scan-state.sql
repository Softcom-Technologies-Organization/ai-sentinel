-- Same output before/after a local maintenance window with scans paused.
-- Run with psql -XAt -v ON_ERROR_STOP=1. Rows and credentials stay in PostgreSQL.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT name, count(*), md5(string_agg(digest, '' ORDER BY digest))
FROM (
    SELECT 'checkpoint' AS name, md5(row_to_json(t)::text) AS digest FROM scan_checkpoints t
    UNION ALL SELECT 'detectors', md5(row_to_json(t)::text) FROM pii_detection_config t
    UNION ALL SELECT 'types', md5(row_to_json(t)::text) FROM pii_type_config t
    UNION ALL SELECT 'remediation', md5(row_to_json(t)::text) FROM pii_finding_remediation t
    UNION ALL SELECT 'events', md5(row_to_json(t)::text) FROM scan_events t
    UNION ALL SELECT 'space_stats', md5(row_to_json(t)::text) FROM scan_space_stats t
    UNION ALL SELECT 'detector_stats', md5(row_to_json(t)::text) FROM scan_detector_stats t
    UNION ALL SELECT 'type_counts', md5(row_to_json(t)::text) FROM scan_pii_type_counts t
    UNION ALL SELECT 'severity_counts', md5(row_to_json(t)::text) FROM scan_severity_counts t
) AS groups
GROUP BY name ORDER BY name;
COMMIT;
