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
COMMIT;
