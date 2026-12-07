-- ==============================================================================
-- Migration: 002_github_integrations.sql
-- Project: Sholinganallur_RouteWise
-- Phase: Phase 8.5.1B – Hardened Backend-Only GitHub Plugin Integration
-- Dialect: PostgreSQL 15+ / Supabase
--
-- Table 1: public.user_github_integrations
-- Purpose: Secure multi-tenant credential storage for GitHub App OAuth connections.
-- Guarantees:
--   - Credentials encrypted at rest (encrypted_access_token, encrypted_refresh_token).
--   - Strict multi-tenant user isolation via unique constraint on user_id.
--   - Strictly backend-only access: direct client access (anon and authenticated) is denied.
--   - All client queries and disconnections must pass through RouteWise backend REST endpoints.
--   - Idempotent table, index, grant, and policy creation (safe to re-run).
--
-- Table 2: public.oauth_consumed_nonces
-- Purpose: Durable single-use store for OAuth state nonces across multiple workers and restarts.
-- ==============================================================================

BEGIN;

-- ==============================================================================
-- 1. Table: public.user_github_integrations
-- ==============================================================================
CREATE TABLE IF NOT EXISTS public.user_github_integrations (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL,
    github_user_id BIGINT NOT NULL,
    github_username TEXT NOT NULL,
    github_avatar_url TEXT,
    github_installation_id BIGINT,
    encrypted_access_token TEXT NOT NULL,
    encrypted_refresh_token TEXT,
    token_expires_at TIMESTAMPTZ,
    scope TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Unique constraint ensuring each RouteWise user has at most one active GitHub integration
CREATE UNIQUE INDEX IF NOT EXISTS uq_user_github_integrations_user_id
    ON public.user_github_integrations(user_id);

-- Lookup index for GitHub user mapping
CREATE INDEX IF NOT EXISTS idx_user_github_integrations_github_user_id
    ON public.user_github_integrations(github_user_id);

-- Lookup index for username auditing
CREATE INDEX IF NOT EXISTS idx_user_github_integrations_username
    ON public.user_github_integrations(github_username);

COMMENT ON TABLE public.user_github_integrations IS
    'Stores user-isolated, encrypted GitHub OAuth credentials for ChatGPT-style GitHub plugin (Backend-Only).';

-- Enable Row Level Security (RLS)
ALTER TABLE public.user_github_integrations ENABLE ROW LEVEL SECURITY;

-- Deny all direct client access (anon and authenticated)
DROP POLICY IF EXISTS user_github_integrations_deny_anon ON public.user_github_integrations;
DROP POLICY IF EXISTS user_github_integrations_select_own ON public.user_github_integrations;
DROP POLICY IF EXISTS user_github_integrations_delete_own ON public.user_github_integrations;
DROP POLICY IF EXISTS user_github_integrations_deny_client ON public.user_github_integrations;

CREATE POLICY user_github_integrations_deny_client
    ON public.user_github_integrations
    FOR ALL
    TO anon, authenticated
    USING (false)
    WITH CHECK (false);

-- Service role (backend application pool) has full operational access
DROP POLICY IF EXISTS user_github_integrations_service_role ON public.user_github_integrations;
CREATE POLICY user_github_integrations_service_role
    ON public.user_github_integrations
    FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

-- Explicit PostgreSQL table privileges (Defense-in-Depth)
REVOKE ALL ON TABLE public.user_github_integrations
FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.user_github_integrations TO postgres, service_role;

-- ==============================================================================
-- 2. Table: public.oauth_consumed_nonces
-- ==============================================================================
CREATE TABLE IF NOT EXISTS public.oauth_consumed_nonces (
    nonce TEXT PRIMARY KEY,
    expires_at TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_oauth_consumed_nonces_expires_at
    ON public.oauth_consumed_nonces(expires_at);

COMMENT ON TABLE public.oauth_consumed_nonces IS
    'Durable single-use store for OAuth state nonces across multiple workers and restarts (Backend-Only).';

-- Enable Row Level Security (RLS)
ALTER TABLE public.oauth_consumed_nonces ENABLE ROW LEVEL SECURITY;

-- Deny all direct client access (anon and authenticated)
DROP POLICY IF EXISTS oauth_consumed_nonces_deny_anon ON public.oauth_consumed_nonces;
DROP POLICY IF EXISTS oauth_consumed_nonces_deny_client ON public.oauth_consumed_nonces;

CREATE POLICY oauth_consumed_nonces_deny_client
    ON public.oauth_consumed_nonces
    FOR ALL
    TO anon, authenticated
    USING (false)
    WITH CHECK (false);

-- Service role (backend application pool) has full operational access
DROP POLICY IF EXISTS oauth_consumed_nonces_service_role ON public.oauth_consumed_nonces;
CREATE POLICY oauth_consumed_nonces_service_role
    ON public.oauth_consumed_nonces
    FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

-- Explicit PostgreSQL table privileges (Defense-in-Depth)
REVOKE ALL ON TABLE public.oauth_consumed_nonces
FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.oauth_consumed_nonces TO postgres, service_role;

COMMIT;
