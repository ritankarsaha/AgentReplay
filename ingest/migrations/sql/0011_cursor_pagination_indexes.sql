-- Mirror of versions/0011_cursor_pagination_indexes.py (review copy).
-- Composite indexes backing stable keyset cursor pagination across all list endpoints.

CREATE INDEX ix_runs_project_started_id ON runs (project_id, started_at DESC, id DESC);
CREATE INDEX ix_spans_run_started_id ON spans (run_id, started_at ASC, id ASC);

CREATE INDEX ix_regression_cases_project_created_id ON regression_cases (project_id, created_at DESC, id DESC);
CREATE INDEX ix_regression_cases_project_status_created_id ON regression_cases (project_id, status, created_at DESC, id DESC);
CREATE INDEX ix_test_results_case_created_id ON test_results (case_id, created_at DESC, id DESC);

CREATE INDEX ix_login_events_created_id ON login_events (created_at DESC, id DESC);
CREATE INDEX ix_trust_scores_agent_computed_id ON trust_scores (agent_id, computed_at DESC, id DESC);

CREATE INDEX ix_incidents_project_created_id ON incidents (project_id, created_at DESC, id DESC);
CREATE INDEX ix_incidents_project_status_created_id ON incidents (project_id, status, created_at DESC, id DESC);
CREATE INDEX ix_filings_incident_type_id ON filings (incident_id, type ASC, id ASC);

CREATE INDEX ix_model_runs_project_created_id ON model_runs (project_id, created_at DESC, id DESC);
CREATE INDEX ix_model_runs_project_source_created_id ON model_runs (project_id, source_run_id, created_at DESC, id DESC);
