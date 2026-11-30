-- Enable required QueryPulse extensions
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
CREATE EXTENSION IF NOT EXISTS hypopg;

-- Create least-privilege read-only role for safe target inspection & hypopg simulation
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'qp_readonly') THEN
        CREATE ROLE qp_readonly LOGIN PASSWORD 'qp_readonly_pass';
    END IF;
END
$$;

GRANT CONNECT ON DATABASE querypulse_target TO qp_readonly;
GRANT USAGE ON SCHEMA public TO qp_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO qp_readonly;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO qp_readonly;
GRANT pg_read_all_stats TO qp_readonly;