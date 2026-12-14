import { wrapCreate } from "./common.ts";

export interface OpenAILikeClient {
  chat: {
    completions: {
      create: (params: Record<string, unknown>, ...rest: unknown[]) => Promise<unknown>;
    };
  };
}

interface PatchedEntry {
  target: { create: (params: Record<string, unknown>, ...rest: unknown[]) => Promise<unknown> };
  original: (params: Record<string, unknown>, ...rest: unknown[]) => Promise<unknown>;
}

const patchedEntries = new Map<object, PatchedEntry>();

/**
 * Monkey-patch an OpenAI JS/TS client's `chat.completions.create` method to record spans.
 * Idempotent. Also works with OpenAI-compatible clients (e.g. NVIDIA NIM, Azure, vLLM).
 */
export function patchOpenAI(client: OpenAILikeClient): boolean {
  const completions = client?.chat?.completions;
  if (!completions || typeof completions.create !== "function") {
    return false;
  }
  if (patchedEntries.has(completions)) {
    return true;
  }

  const original = completions.create;
  completions.create = wrapCreate("openai.chat.completions.create", original);
  patchedEntries.set(completions, { target: completions, original });
  return true;
}

/**
 * Restore all patched OpenAI clients' `chat.completions.create` methods.
 */
export function unpatchOpenAI(): void {
  for (const { target, original } of patchedEntries.values()) {
    target.create = original;
  }
  patchedEntries.clear();
}
