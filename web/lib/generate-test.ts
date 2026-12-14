import type { GenerateTestResult } from "./api";

export type GenerateTestStatus = "idle" | "loading" | "error" | "success";

/** Return true when the entrypoint can be submitted without duplicating an active request. */
export function canGenerateTest(entrypoint: string, status: GenerateTestStatus): boolean {
  return status !== "loading" && entrypoint.trim().length > 0;
}

/**
 * Build the `aria-describedby` ID list for the entrypoint input so screen
 * readers always receive the format guidance and, on failure, the error text first.
 */
export function entrypointDescribedBy(
  hintId: string,
  errorId: string,
  hasError: boolean
): string {
  return hasError ? `${errorId} ${hintId}` : hintId;
}

/**
 * Polite live-region text for request progress and completion.
 * Returns an empty string on `"idle"` and `"error"` so failures are announced
 * solely by the error alert region without competing announcements.
 */
export function requestStatusAnnouncement(
  status: GenerateTestStatus,
  result: Pick<GenerateTestResult, "fixture_filename" | "test_filename"> | null
): string {
  if (status === "loading") return "Generating test…";
  if (status === "success" && result) {
    return `Generated ${result.test_filename} and ${result.fixture_filename}.`;
  }
  return "";
}

/** Text for the persistent `role="alert"` container; empty outside error states. */
export function errorAlertMessage(
  status: GenerateTestStatus,
  errorMessage: string | null
): string {
  return status === "error" && errorMessage ? errorMessage : "";
}
