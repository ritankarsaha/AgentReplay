-- Mirror of versions/0011_usage_metering_and_billing.py (review copy).

CREATE TABLE billing_accounts (
    owner_email VARCHAR NOT NULL PRIMARY KEY,
    plan VARCHAR NOT NULL DEFAULT 'free',
    status VARCHAR NOT NULL DEFAULT 'active',
    stripe_customer_id VARCHAR,
    stripe_subscription_id VARCHAR,
    stripe_subscription_item_seat_id VARCHAR,
    stripe_subscription_item_usage_id VARCHAR,
    seat_count INTEGER NOT NULL DEFAULT 1,
    current_period_start TIMESTAMPTZ,
    current_period_end TIMESTAMPTZ,
    cancel_at_period_end BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now()
);

CREATE UNIQUE INDEX ix_billing_accounts_stripe_customer_id ON billing_accounts (stripe_customer_id);
CREATE UNIQUE INDEX ix_billing_accounts_stripe_subscription_id ON billing_accounts (stripe_subscription_id);
ALTER TABLE billing_accounts ENABLE ROW LEVEL SECURITY;

CREATE TABLE project_monthly_usage (
    project_id VARCHAR NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    period_month VARCHAR(7) NOT NULL,
    span_count INTEGER NOT NULL DEFAULT 0,
    llm_span_count INTEGER NOT NULL DEFAULT 0,
    server_llm_calls INTEGER NOT NULL DEFAULT 0,
    billed_span_count INTEGER NOT NULL DEFAULT 0,
    billed_llm_calls INTEGER NOT NULL DEFAULT 0,
    soft_warned_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ DEFAULT now(),
    PRIMARY KEY (project_id, period_month)
);

ALTER TABLE project_monthly_usage ENABLE ROW LEVEL SECURITY;

CREATE TABLE billing_events (
    id VARCHAR NOT NULL PRIMARY KEY,
    event_type VARCHAR NOT NULL,
    owner_email VARCHAR,
    processed_at TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX ix_billing_events_owner_email ON billing_events (owner_email);
ALTER TABLE billing_events ENABLE ROW LEVEL SECURITY;
