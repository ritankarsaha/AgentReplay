import { Check, CreditCard, ShieldCheck } from "lucide-react";

import {
  CustomerPortalButton,
  SyncUsageButton,
  UpgradePlanButton,
} from "@/components/billing-controls";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { getBillingAccount, getBillingPlans } from "@/lib/api";
import { billingStatusLabel } from "@/lib/quota";
import { getViewerContext } from "@/lib/viewer";

export default async function BillingPage({
  searchParams,
}: {
  searchParams: Promise<{ checkout?: string }>;
}) {
  const { checkout } = await searchParams;
  const { email } = await getViewerContext();
  const [account, catalog] = await Promise.all([
    getBillingAccount(email),
    getBillingPlans(),
  ]);

  if (!account.hosted) {
    return (
      <main className="mx-auto flex w-full max-w-4xl flex-1 flex-col gap-6 px-6 py-10">
        <div>
          <h1 className="text-lg font-semibold">Usage &amp; Billing</h1>
          <p className="text-sm text-muted-foreground">
            Deployment mode and metering configuration.
          </p>
        </div>
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <ShieldCheck className="size-4 text-status-ok" />
              Self-hosted deployment
            </CardTitle>
            <CardDescription>
              This instance is running in self-hosted mode. Usage is never metered, plan quotas are
              disabled, and no data or telemetry is sent externally.
            </CardDescription>
          </CardHeader>
          <CardContent className="font-mono text-xs text-muted-foreground">
            Registered projects: {account.project_count} · Metering: disabled
          </CardContent>
        </Card>
      </main>
    );
  }

  return (
    <main className="mx-auto flex w-full max-w-5xl flex-1 flex-col gap-6 px-6 py-10">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-lg font-semibold">Usage &amp; Billing</h1>
          <p className="text-sm text-muted-foreground">
            Authoritative monthly quotas and per-seat billing for {account.owner_email}.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {account.portal_available && <CustomerPortalButton />}
          {account.stripe_configured && account.allow_overage && <SyncUsageButton />}
        </div>
      </div>

      {checkout === "success" && (
        <div className="rounded-lg border border-status-ok/40 bg-status-ok/10 px-3.5 py-2.5 text-xs text-status-ok">
          Subscription checkout completed. Your updated plan limits apply as soon as Stripe confirms the webhook.
        </div>
      )}
      {checkout === "cancel" && (
        <div className="rounded-lg border border-border bg-muted/40 px-3.5 py-2.5 text-xs text-muted-foreground">
          Checkout was canceled — your current plan has not changed.
        </div>
      )}

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <CreditCard className="size-4" />
            Current plan: {account.plan_name}
            <Badge variant={account.status === "past_due" ? "destructive" : "secondary"}>
              {billingStatusLabel(account.status)}
            </Badge>
          </CardTitle>
          <CardDescription>
            Billing month {account.period_month}
            {account.cancel_at_period_end && account.current_period_end
              ? ` · Cancels on ${new Date(account.current_period_end).toLocaleDateString("en-US")}`
              : ""}
          </CardDescription>
        </CardHeader>
        <CardContent className="grid grid-cols-2 gap-4 sm:grid-cols-4">
          <div className="flex flex-col gap-0.5">
            <span className="text-xs text-muted-foreground">Projects</span>
            <span className="font-mono text-base font-medium">
              {account.project_count} / {account.max_projects ?? "∞"}
            </span>
          </div>
          <div className="flex flex-col gap-0.5">
            <span className="text-xs text-muted-foreground">Seats</span>
            <span className="font-mono text-base font-medium">
              {account.seat_count} / {account.max_seats ?? "∞"}
            </span>
          </div>
          <div className="flex flex-col gap-0.5">
            <span className="text-xs text-muted-foreground">Spans / project / mo</span>
            <span className="font-mono text-base font-medium">
              {account.monthly_spans_limit?.toLocaleString("en-US") ?? "∞"}
            </span>
          </div>
          <div className="flex flex-col gap-0.5">
            <span className="text-xs text-muted-foreground">Hosted LLM calls / mo</span>
            <span className="font-mono text-base font-medium">
              {account.monthly_llm_calls_limit?.toLocaleString("en-US") ?? "∞"}
            </span>
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Monthly usage by project ({account.period_month})</CardTitle>
          <CardDescription>
            Authoritative span and LLM-call meters reconciled against billing.
          </CardDescription>
        </CardHeader>
        <CardContent>
          {account.projects_usage.length === 0 ? (
            <p className="text-xs text-muted-foreground">No projects yet.</p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left font-mono text-xs">
                <thead className="border-b border-border text-muted-foreground">
                  <tr>
                    <th className="py-2 pr-4 font-medium">Project</th>
                    <th className="py-2 pr-4 font-medium">Spans</th>
                    <th className="py-2 pr-4 font-medium">LLM spans</th>
                    <th className="py-2 pr-4 font-medium">Hosted LLM calls</th>
                    <th className="py-2 font-medium">Billed / target overage</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border">
                  {account.projects_usage.map((row) => (
                    <tr key={row.project_id}>
                      <td className="py-2 pr-4">{row.project_name}</td>
                      <td className="py-2 pr-4">{row.span_count.toLocaleString("en-US")}</td>
                      <td className="py-2 pr-4">{row.llm_span_count.toLocaleString("en-US")}</td>
                      <td className="py-2 pr-4">{row.server_llm_calls.toLocaleString("en-US")}</td>
                      <td className="py-2">
                        {row.billed_span_count.toLocaleString("en-US")} /{" "}
                        {row.billable_span_target.toLocaleString("en-US")}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </CardContent>
      </Card>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        {catalog.plans.map((plan) => {
          const isCurrent = plan.id === account.plan;
          return (
            <Card key={plan.id} className={isCurrent ? "ring-foreground/30" : ""}>
              <CardHeader>
                <CardTitle className="flex items-center justify-between">
                  <span>{plan.name}</span>
                  {isCurrent && <Badge variant="secondary">Current</Badge>}
                </CardTitle>
                <CardDescription>
                  <span className="font-mono text-base font-semibold text-foreground">
                    ${plan.price_per_seat_usd}
                  </span>
                  {plan.price_per_seat_usd > 0 ? " / seat / month" : " / month"}
                </CardDescription>
              </CardHeader>
              <CardContent className="flex flex-1 flex-col justify-between gap-4">
                <ul className="flex flex-col gap-1.5 text-xs text-muted-foreground">
                  <li className="flex items-center gap-1.5">
                    <Check className="size-3.5 text-status-ok" />
                    Up to {plan.max_projects ?? "unlimited"} project(s)
                  </li>
                  <li className="flex items-center gap-1.5">
                    <Check className="size-3.5 text-status-ok" />
                    {plan.monthly_spans?.toLocaleString("en-US") ?? "Unlimited"} spans / project / mo
                  </li>
                  <li className="flex items-center gap-1.5">
                    <Check className="size-3.5 text-status-ok" />
                    {plan.monthly_llm_calls?.toLocaleString("en-US") ?? "Unlimited"} hosted LLM calls / mo
                  </li>
                  <li className="flex items-center gap-1.5">
                    <Check className="size-3.5 text-status-ok" />
                    {plan.allow_overage && plan.overage_price_per_1k_spans_usd !== null
                      ? `Metered overage ($${plan.overage_price_per_1k_spans_usd.toFixed(2)} / 1k spans)`
                      : "Hard cap at included quota"}
                  </li>
                </ul>

                {(plan.id === "pro" || plan.id === "enterprise") && !isCurrent && (
                  <UpgradePlanButton
                    plan={plan.id}
                    label={`Upgrade to ${plan.name}`}
                    disabled={!account.stripe_configured}
                  />
                )}
              </CardContent>
            </Card>
          );
        })}
      </div>
    </main>
  );
}
