// Vitest global setup: extends `expect` with @testing-library/jest-dom
// matchers (toBeInTheDocument, toHaveAttribute, ...) and auto-cleans the
// rendered DOM between tests. Wired in via the `test.setupFiles` entry in
// vite.config.ts.
import "@testing-library/jest-dom/vitest";
import "@/i18n";
import React from "react";
import { afterEach, vi } from "vitest";
import { cleanup } from "@testing-library/react";

// thinking-orbs paints on a canvas every animation frame. Under fake timers
// (vi.advanceTimersByTimeAsync fakes requestAnimationFrame) that loop eats
// the test budget, and jsdom cannot render it anyway, so tests get a static
// stand-in that keeps the role and label.
vi.mock("thinking-orbs", () => ({
  ThinkingOrb: ({ "aria-label": label }: { "aria-label"?: string }) =>
    React.createElement("span", { role: "img", "aria-label": label }),
}));

afterEach(() => {
  cleanup();
});
