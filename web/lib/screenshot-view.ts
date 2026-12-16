// Decides what the walkthrough shows for a screenshot given its load status.
// The overlay must only appear once the image has actually loaded: drawing
// boxes over a broken image implies evidence that is not visible.
export type ScreenshotStatus = "loaded" | "error" | undefined;

export function screenshotView(status: ScreenshotStatus) {
  return {
    showImage: status !== "error",
    showOverlay: status === "loaded",
    showUnavailable: status === "error",
  };
}
