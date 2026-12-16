"use client";

import { useState, useTransition } from "react";
import { ArrowUpRight, ExternalLink, Loader2, RefreshCw } from "lucide-react";

import {
  openBillingPortalAction,
  startCheckoutAction,
  syncBillingUsageAction,
} from "@/app/actions";
import { Button } from "@/components/ui/button";

export function UpgradePlanButton({
  plan,
  label,
  disabled,
}: {
  plan: "pro" | "enterprise";
  label: string;
  disabled?: boolean;
}) {
  const [pending, startTransition] = useTransition();
  const [error, setError] = useState<string | null>(null);

  return (
    <div className="flex flex-col gap-1.5">
      <Button
        type="button"
        disabled={pending || disabled}
        onClick={() => {
          setError(null);
          startTransition(async () => {
            const res = await startCheckoutAction(plan);
            if (!res.ok) {
              setError(res.message);
              return;
            }
            window.location.assign(res.url);
          });
        }}
      >
        {pending ? <Loader2 className="animate-spin" /> : <ArrowUpRight />}
        {label}
      </Button>
      {error && <p className="text-xs text-status-failure">{error}</p>}
    </div>
  );
}

export function CustomerPortalButton({ disabled }: { disabled?: boolean }) {
  const [pending, startTransition] = useTransition();
  const [error, setError] = useState<string | null>(null);

  return (
    <div className="flex flex-col gap-1.5">
      <Button
        type="button"
        variant="outline"
        disabled={pending || disabled}
        onClick={() => {
          setError(null);
          startTransition(async () => {
            const res = await openBillingPortalAction();
            if (!res.ok) {
              setError(res.message);
              return;
            }
            window.location.assign(res.url);
          });
        }}
      >
        {pending ? <Loader2 className="animate-spin" /> : <ExternalLink />}
        Manage billing &amp; invoices
      </Button>
      {error && <p className="text-xs text-status-failure">{error}</p>}
    </div>
  );
}

export function SyncUsageButton({ disabled }: { disabled?: boolean }) {
  const [pending, startTransition] = useTransition();
  const [message, setMessage] = useState<string | null>(null);
  const [isError, setIsError] = useState(false);

  return (
    <div className="flex flex-col gap-1.5">
      <Button
        type="button"
        variant="outline"
        size="sm"
        disabled={pending || disabled}
        onClick={() => {
          setMessage(null);
          setIsError(false);
          startTransition(async () => {
            const res = await syncBillingUsageAction();
            if (!res.ok) {
              setIsError(true);
              setMessage(res.message);
              return;
            }
            setMessage(
              `Synced ${res.sync.synced_spans.toLocaleString("en-US")} spans across ${res.sync.projects_synced} project(s).`
            );
          });
        }}
      >
        {pending ? <Loader2 className="animate-spin" /> : <RefreshCw />}
        Sync usage to billing
      </Button>
      {message && (
        <p className={`text-xs ${isError ? "text-status-failure" : "text-muted-foreground"}`}>
          {message}
        </p>
      )}
    </div>
  );
}
