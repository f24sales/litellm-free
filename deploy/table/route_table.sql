BEGIN;
CREATE SCHEMA IF NOT EXISTS route_table;
CREATE TABLE IF NOT EXISTS route_table.measurements (
    source text NOT NULL,
    route text NOT NULL,
    platform text NOT NULL,
    model text NOT NULL,
    checked_at timestamptz NOT NULL,
    metrics jsonb NOT NULL CHECK (jsonb_typeof(metrics) = 'object'),
    PRIMARY KEY (route, platform, source, checked_at)
);
CREATE OR REPLACE VIEW route_table.latest_scan AS
SELECT DISTINCT ON (platform, route) model, platform, route, checked_at, metrics
FROM route_table.measurements WHERE source = 'scan'
ORDER BY platform, route, checked_at DESC;
GRANT USAGE ON SCHEMA route_table TO route_table_reader, route_table_writer;
GRANT SELECT ON route_table.latest_scan TO route_table_reader;
GRANT INSERT ON route_table.measurements TO route_table_writer;
-- Keep independent measurements by source. An HTTP result and its timings
-- belong to one call. Decode rates need the evidence from that same call.
CREATE OR REPLACE VIEW route_table.latest_metrics AS
WITH observations AS (
    SELECT m.platform, m.route, m.model, m.source, m.checked_at, g.kind, g.payload
    FROM route_table.measurements AS m
    CROSS JOIN LATERAL (VALUES
        ('result', jsonb_strip_nulls(jsonb_build_object(
            'http_status', metrics->'http_status', 'status', metrics->'status',
            'latency_ms', metrics->'latency_ms', 'ttft_ms', metrics->'ttft_ms'))),
        ('decode', jsonb_strip_nulls(jsonb_build_object(
            'decode_tokens_s', metrics->'decode_tokens_s', 'usage_reported', metrics->'usage_reported',
            'decode_window_ms', metrics->'decode_window_ms', 'output_tokens', metrics->'output_tokens'))),
        ('rate_limits', metrics->'rate_limits'),
        ('context_tokens', metrics->'context_tokens'),
        ('max_output_tokens', metrics->'max_output_tokens'),
        ('reasoning_none', metrics#>'{reasoning_effort,none}'),
        ('reasoning_low', metrics#>'{reasoning_effort,low}'),
        ('reasoning_medium', metrics#>'{reasoning_effort,medium}'),
        ('reasoning_high', metrics#>'{reasoning_effort,high}'),
        ('quality_low', metrics#>'{quality,low}'),
        ('quality_middle', metrics#>'{quality,middle}'),
        ('quality_hard', metrics#>'{quality,hard}')
    ) AS g(kind, payload)
    WHERE m.source IN ('scan','benchmark','extra_call','monitoring')
      AND g.payload IS NOT NULL AND g.payload NOT IN ('null'::jsonb, '{}'::jsonb)
)
SELECT DISTINCT ON (platform, route, source, kind)
       platform, route, model, source, checked_at, kind, payload
FROM observations
ORDER BY platform, route, source, kind, checked_at DESC;
GRANT SELECT ON route_table.latest_metrics TO route_table_reader;
COMMIT;
