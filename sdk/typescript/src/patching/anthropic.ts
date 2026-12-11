import { wrapCreate } from "./common.ts";

export interface AnthropicLikeClient {
  messages: {
    create: (params: Record<string, unknown>, ...rest: unknown[]) => Promise<unknown>;
  };
}

interface PatchedEntry {
  target: { create: (params: Record<string, unknown>, ...rest: unknown[]) => Promise<unknown> };
  original: (params: Record<string, unknown>, ...rest: unknown[]) => Promise<unknown>;
}

const patchedEntries = new Map<object, PatchedEntry>();

/**
 * Monkey-patch an Anthropic JS/TS client's `messages.create` method to record spans.
 * Idempotent.
 */
export function patchAnthropic(client: AnthropicLikeClient): boolean {
  const messages = client?.messages;
  if (!messages || typeof messages.create !== "function") {
    return false;
  }
  if (patchedEntries.has(messages)) {
    return true;
  }

  const original = messages.create;
  messages.create = wrapCreate("anthropic.messages.create", original);
  patchedEntries.set(messages, { target: messages, original });
  return true;
}

/**
 * Restore all patched Anthropic clients' `messages.create` methods.
 */
export function unpatchAnthropic(): void {
  for (const { target, original } of patchedEntries.values()) {
    target.create = original;
  }
  patchedEntries.clear();
}
