-- Apply as the schema owner after creating the route_table_editor login.
BEGIN;
GRANT USAGE ON SCHEMA route_table TO route_table_editor;
GRANT SELECT, INSERT, UPDATE, DELETE ON route_table.measurements TO route_table_editor;
GRANT SELECT ON route_table.latest_metrics TO route_table_editor;
COMMIT;
