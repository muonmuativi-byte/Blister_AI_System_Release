CREATE TABLE blister.users (
    id UUID PRIMARY KEY,
    username TEXT NOT NULL UNIQUE CHECK(username ~ '^[a-z0-9_.-]{3,64}$'),
    password_hash TEXT NOT NULL CHECK(password_hash LIKE '$argon2id$%'),
    role TEXT NOT NULL CHECK(role IN ('OBSERVER','MANAGER')),
    is_active BOOLEAN NOT NULL DEFAULT true,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    last_login_at TIMESTAMPTZ
);
CREATE TABLE blister.auth_sessions (
    id UUID PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE CHECK(token_hash ~ '^[0-9a-f]{64}$'),
    user_id UUID NOT NULL REFERENCES blister.users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    CHECK(expires_at > created_at)
);
CREATE INDEX auth_sessions_user ON blister.auth_sessions(user_id);
CREATE INDEX auth_sessions_expiry ON blister.auth_sessions(expires_at) WHERE revoked_at IS NULL;
-- No accounts are seeded. No plaintext password, bearer token, or users FK in old audit rows.
