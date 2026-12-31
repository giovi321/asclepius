import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import api from "@/api/client";
import MergeHistoryModal, { type MergeHistoryEntry } from "./MergeHistoryModal";

vi.mock("@/api/client", () => ({ default: { get: vi.fn() } }));
const get = vi.mocked(api.get);

const entry = (over: Partial<MergeHistoryEntry> = {}): MergeHistoryEntry => ({
  id: 1,
  created_at: "2026-12-29 10:00:00",
  created_by: "admin",
  target_id: 9,
  target_display: "Target",
  sources: [
    { id: 2, canonical_code: "a", canonical_display: "Alpha" },
    { id: 3, canonical_code: "b", canonical_display: "Beta" },
  ],
  alias_count: 1,
  record_count: 4,
  undone_at: null,
  undone_by: null,
  blocked_reason: null,
  report: null,
  ...over,
});

function show(onUndo = vi.fn().mockResolvedValue(true)) {
  render(
    <MergeHistoryModal
      normType="lab_tests"
      onUndo={onUndo}
      onClose={vi.fn()}
    />,
  );
  return onUndo;
}

describe("MergeHistoryModal", () => {
  beforeEach(() => vi.clearAllMocks());

  it("undoes a merge and reloads the list", async () => {
    get.mockResolvedValueOnce({ data: [entry()] });
    get.mockResolvedValueOnce({
      data: [
        entry({
          undone_at: "2026-12-29 11:00:00",
          undone_by: "admin",
          report: {
            aliases_restored: 1,
            records_restored: 3,
            target_removed: false,
            skipped: [
              {
                table: "lab_results",
                document_id: 35,
                reason: "changed",
                label: "Albumin",
              },
            ],
            skipped_hidden: 2,
          },
        }),
      ],
    });
    const onUndo = show();
    expect(await screen.findByText(/Alpha, Beta/)).toBeInTheDocument();
    expect(screen.getByText(/1 alias • 4 records/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Undo merge/ }));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
    expect(onUndo).toHaveBeenCalledWith(1);
    expect(await screen.findByText(/3 items were not restored/)).toBeVisible();
    expect(screen.getByRole("link", { name: "document #35" })).toHaveAttribute(
      "href",
      "/documents/35",
    );
    expect(screen.queryByRole("button", { name: /Undo merge/ })).toBeNull();
  });

  it("disables undo and says why when a later merge blocks it", async () => {
    get.mockResolvedValueOnce({
      data: [entry({ blocked_reason: "Undo that merge first." })],
    });
    show();
    expect(await screen.findByText("Undo that merge first.")).toBeVisible();
    expect(screen.getByRole("button", { name: /Undo merge/ })).toBeDisabled();
  });

  it("explains an empty history", async () => {
    get.mockResolvedValueOnce({ data: [] });
    show();
    expect(await screen.findByText(/before version 2\.1\.0/)).toBeVisible();
  });
});
