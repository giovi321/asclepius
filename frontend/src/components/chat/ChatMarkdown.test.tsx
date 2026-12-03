import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import ChatMarkdown from "./ChatMarkdown";
import { resolveChatHref } from "@/lib/chatLinks";

const sources = [{ id: 7, filename: "lab-2024.pdf" }];

function renderMd(content: string) {
  return render(
    <MemoryRouter>
      <ChatMarkdown content={content} sources={sources} />
    </MemoryRouter>,
  );
}

describe("resolveChatHref", () => {
  it("keeps document routes and maps source file names", () => {
    expect(resolveChatHref("/documents/12", sources)).toBe("/documents/12");
    expect(resolveChatHref("lab-2024.pdf", sources)).toBe("/documents/7");
    expect(resolveChatHref("/documents/lab-2024.pdf", sources)).toBe(
      "/documents/7",
    );
  });

  it("refuses everything else", () => {
    expect(resolveChatHref("https://evil.example/login", sources)).toBeNull();
    expect(resolveChatHref("javascript:alert(1)", sources)).toBeNull();
    expect(resolveChatHref("mailto:x@example.com", sources)).toBeNull();
    expect(resolveChatHref(undefined, sources)).toBeNull();
  });
});

describe("ChatMarkdown", () => {
  it("renders external links as plain text", () => {
    const { container } = renderMd(
      "Log in [here](https://evil.example/login) to see results.",
    );
    expect(screen.getByText("here").closest("a")).toBeNull();
    expect(container.querySelector('a[href^="https://"]')).toBeNull();
  });

  it("links source documents through the SPA", () => {
    renderMd("See [the lab report](lab-2024.pdf).");
    expect(screen.getByText("the lab report").closest("a")).toHaveAttribute(
      "href",
      "/documents/7",
    );
  });

  it("never renders images", () => {
    const { container } = renderMd(
      "![x](https://evil.example/pixel.png?data=secret)",
    );
    expect(container.querySelector("img")).toBeNull();
  });
});
