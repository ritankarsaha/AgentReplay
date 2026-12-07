export type GenerateTestStatus = "idle" | "loading" | "error" | "success";

export function statusAnnouncement(status: GenerateTestStatus): string {
  switch (status) {
    case "loading":
      return "Generating test…";
    case "success":
      return "Test generated.";
    default:
      return "";
  }
}
