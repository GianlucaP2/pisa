-- The deployment's roles reach schema `perception`.
--
-- deploy/postgres/init makes the roles `pisa_app` and `pisa_readonly` and sets default privileges for the
-- `public` schema, once, on an empty volume. This schema is made by the migration track, after that, so no
-- default reaches it and `pisa_app` could not even look inside. This file gives it what the init script gives
-- `public`: read and write for the application role, SELECT for the read-only role, and the same for every
-- table a later migration adds. It runs as the migration role, which owns the schema (no superuser needed), so
-- a deployment that already has data gets it on its next `pisa migrate`.
--
-- A database with no `pisa_app` role (one user, a developer's machine) skips each part: nothing to grant to.
-- The journal is never updated by the application role (append-only: no UPDATE), but it may DELETE: the erase
-- of the `perception` family empties it (`store.erase.erase_all`), and nothing else deletes from it.

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pisa_app') THEN
        GRANT USAGE ON SCHEMA perception TO pisa_app;
        GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA perception TO pisa_app;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA perception TO pisa_app;
        REVOKE UPDATE ON perception.change_log FROM pisa_app;
        ALTER DEFAULT PRIVILEGES IN SCHEMA perception GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO pisa_app;
        ALTER DEFAULT PRIVILEGES IN SCHEMA perception GRANT USAGE, SELECT ON SEQUENCES TO pisa_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pisa_readonly') THEN
        GRANT USAGE ON SCHEMA perception TO pisa_readonly;
        GRANT SELECT ON ALL TABLES IN SCHEMA perception TO pisa_readonly;
        ALTER DEFAULT PRIVILEGES IN SCHEMA perception GRANT SELECT ON TABLES TO pisa_readonly;
    END IF;
END $$;
