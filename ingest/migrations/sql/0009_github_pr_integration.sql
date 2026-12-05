-- Mirror of versions/0009_github_pr_integration.py (review copy). Additive and reversible.

CREATE TABLE github_installations (
    id VARCHAR NOT NULL PRIMARY KEY,
    project_id VARCHAR NOT NULL,
    installation_id BIGINT NOT NULL,
    app_id VARCHAR NOT NULL,
    account_login VARCHAR,
    account_type VARCHAR,
    repository_selection VARCHAR NOT NULL DEFAULT 'selected',
    permissions JSONB NOT NULL DEFAULT '{}',
    repositories JSONB NOT NULL DEFAULT '[]',
    status VARCHAR NOT NULL DEFAULT 'active',
    installed_by_email VARCHAR,
    installed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at TIMESTAMPTZ,
    revoked_by_email VARCHAR,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX ix_github_installations_project_id ON github_installations (project_id);
CREATE INDEX ix_github_installations_installation_id ON github_installations (installation_id);

CREATE TABLE github_install_states (
    nonce VARCHAR NOT NULL PRIMARY KEY,
    project_id VARCHAR NOT NULL,
    owner_email VARCHAR NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_github_install_states_project_id ON github_install_states (project_id);

CREATE TABLE github_project_configs (
    project_id VARCHAR NOT NULL PRIMARY KEY,
    repository_full_name VARCHAR,
    base_branch VARCHAR,
    test_dir VARCHAR NOT NULL DEFAULT 'tests/agentreplay',
    fixture_dir VARCHAR NOT NULL DEFAULT 'tests/agentreplay',
    spec_dir VARCHAR NOT NULL DEFAULT 'tests/agentreplay/specs',
    test_filename_template VARCHAR NOT NULL DEFAULT 'test_{slug}.py',
    fixture_filename_template VARCHAR NOT NULL DEFAULT 'fixture_{slug}.py',
    spec_filename_template VARCHAR NOT NULL DEFAULT '{slug}.json',
    branch_name_template VARCHAR NOT NULL DEFAULT 'agentreplay/regression-{slug}',
    pr_title_template VARCHAR NOT NULL DEFAULT '[AgentReplay] Add regression test for {failure_class} ({run_id})',
    commit_fixture BOOLEAN NOT NULL DEFAULT true,
    commit_test BOOLEAN NOT NULL DEFAULT true,
    commit_spec BOOLEAN NOT NULL DEFAULT true,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE generated_test_prs (
    id VARCHAR NOT NULL PRIMARY KEY,
    project_id VARCHAR NOT NULL,
    run_id VARCHAR NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    repository_full_name VARCHAR NOT NULL,
    branch_name VARCHAR NOT NULL,
    base_branch VARCHAR NOT NULL,
    pr_number INTEGER,
    pr_url VARCHAR,
    pr_state VARCHAR NOT NULL DEFAULT 'pending',
    entrypoint VARCHAR NOT NULL,
    fixture_path VARCHAR NOT NULL,
    test_path VARCHAR NOT NULL,
    spec_path VARCHAR NOT NULL,
    files_sha256 VARCHAR(64) NOT NULL,
    content_sha256 VARCHAR(64) NOT NULL,
    last_commit_sha VARCHAR,
    last_error VARCHAR,
    created_by VARCHAR,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_generated_test_prs_project_run_repo UNIQUE (project_id, run_id, repository_full_name)
);
CREATE INDEX ix_generated_test_prs_project_id ON generated_test_prs (project_id);
CREATE INDEX ix_generated_test_prs_run_id ON generated_test_prs (run_id);

CREATE TABLE github_audit_logs (
    id VARCHAR NOT NULL PRIMARY KEY,
    project_id VARCHAR NOT NULL,
    actor VARCHAR NOT NULL,
    action VARCHAR NOT NULL,
    installation_id BIGINT,
    repository_full_name VARCHAR,
    details JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_github_audit_logs_project_id ON github_audit_logs (project_id);
CREATE INDEX ix_github_audit_logs_created_at ON github_audit_logs (created_at);

ALTER TABLE github_installations ENABLE ROW LEVEL SECURITY;
ALTER TABLE github_install_states ENABLE ROW LEVEL SECURITY;
ALTER TABLE github_project_configs ENABLE ROW LEVEL SECURITY;
ALTER TABLE generated_test_prs ENABLE ROW LEVEL SECURITY;
ALTER TABLE github_audit_logs ENABLE ROW LEVEL SECURITY;
