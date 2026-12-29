import { useCallback, useEffect, useState } from "react";
import { Loader2, Undo2 } from "lucide-react";
import api from "@/api/client";
import Button from "@/components/ui/Button";
import Sheet from "@/components/ui/Sheet";
import { formatDateTime } from "@/lib/datetime";
import { getErrorMessage } from "@/lib/errors";
import type { NormType } from "./types";

export interface MergeUndoReport {
  aliases_restored: number;
  records_restored: number;
  target_removed: boolean;
  skipped: {
    table: string;
    document_id: number | null;
    reason: "changed" | "deleted";
    label: string | null;
  }[];
  skipped_hidden: number;
}

export interface MergeHistoryEntry {
  id: number;
  created_at: string;
  created_by: string | null;
  target_id: number;
  target_display: string | null;
  sources: {
    id: number;
    canonical_code: string | null;
    canonical_display: string | null;
  }[];
  alias_count: number;
  record_count: number;
  undone_at: string | null;
  undone_by: string | null;
  blocked_reason: string | null;
  report: MergeUndoReport | null;
}

const RECORD_LABELS: Record<string, string> = {
  alias: "Alias",
  lab_results: "Lab result",
  documents: "Document",
  medical_events: "Medical event",
  encounters: "Encounter",
  imaging_studies: "Imaging study",
  medications: "Medication",
  doctors: "Doctor",
};

export const plural = (n: number, one: string, many: string) =>
  `${n} ${n === 1 ? one : many}`;

export interface MergeHistoryModalProps {
  normType: NormType;
  /** Resolves to true when the merge was undone. */
  onUndo: (mergeId: number) => Promise<boolean>;
  onClose: () => void;
}

export default function MergeHistoryModal({
  normType,
  onUndo,
  onClose,
}: MergeHistoryModalProps) {
  const [merges, setMerges] = useState<MergeHistoryEntry[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [undoing, setUndoing] = useState<number | null>(null);

  const load = useCallback(async () => {
    try {
      const res = await api.get(`/normalization/${normType}/merges`);
      setMerges(Array.isArray(res.data) ? res.data : []);
      setError(null);
    } catch (err) {
      setError(getErrorMessage(err, "Could not load the merge history"));
    }
  }, [normType]);

  useEffect(() => {
    void load();
  }, [load]);

  const undo = async (id: number) => {
    setUndoing(id);
    try {
      if (await onUndo(id)) await load();
    } finally {
      setUndoing(null);
    }
  };

  return (
    <Sheet
      open
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title="Merge history"
      description="Undo restores the merged entries, their aliases and their linked records. Records added or changed after the merge stay as they are."
      contentClassName="sm:max-w-2xl"
    >
      {error ? (
        <p className="py-4 text-sm text-destructive">{error}</p>
      ) : merges === null ? (
        <div className="flex items-center gap-2 py-6 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" /> Loading...
        </div>
      ) : merges.length === 0 ? (
        <p className="py-4 text-sm text-muted-foreground">
          No merges recorded yet. Merges applied before version 2.1.0 are not
          listed and cannot be undone.
        </p>
      ) : (
        <ul className="divide-y rounded-md border">
          {merges.map((m) => (
            <li key={m.id} className="space-y-2 px-3 py-3 text-sm">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="min-w-0 flex-1">
                  <p className="break-words font-medium">
                    {m.sources
                      .map((s) => s.canonical_display || `#${s.id}`)
                      .join(", ")}{" "}
                    <span className="font-normal text-muted-foreground">
                      merged into
                    </span>{" "}
                    {m.target_display || `#${m.target_id}`}
                  </p>
                  <p className="text-xs text-muted-foreground">
                    {[
                      formatDateTime(m.created_at),
                      m.created_by,
                      plural(m.alias_count, "alias", "aliases"),
                      plural(m.record_count, "record", "records"),
                    ]
                      .filter(Boolean)
                      .join(" • ")}
                  </p>
                </div>
                {!m.undone_at && (
                  <Button
                    size="sm"
                    variant="secondary"
                    loading={undoing === m.id}
                    disabled={undoing !== null || !!m.blocked_reason}
                    onClick={() => void undo(m.id)}
                  >
                    {undoing !== m.id && <Undo2 className="h-3 w-3" />} Undo
                    merge
                  </Button>
                )}
              </div>
              {m.blocked_reason && (
                <p className="text-xs text-warning">{m.blocked_reason}</p>
              )}
              {m.undone_at && (
                <p className="text-xs text-muted-foreground">
                  Undone {formatDateTime(m.undone_at)}
                  {m.undone_by ? ` by ${m.undone_by}` : ""}
                </p>
              )}
              {m.report && <Skipped report={m.report} />}
            </li>
          ))}
        </ul>
      )}
    </Sheet>
  );
}

function Skipped({ report }: { report: MergeUndoReport }) {
  const total = report.skipped.length + report.skipped_hidden;
  if (total === 0) return null;
  return (
    <div className="rounded-md bg-warning-soft px-3 py-2 text-xs">
      <p className="font-medium text-warning">
        {plural(total, "item was", "items were")} not restored:
      </p>
      <ul className="mt-1 space-y-0.5">
        {report.skipped.map((s, i) => (
          <li key={i}>
            {RECORD_LABELS[s.table] ?? s.table}
            {s.label ? ` "${s.label}"` : ""}
            {s.document_id != null && (
              <>
                {" in "}
                <a
                  href={`/documents/${s.document_id}`}
                  className="underline hover:no-underline"
                >
                  document #{s.document_id}
                </a>
              </>
            )}
            {s.reason === "deleted"
              ? ", deleted since the merge"
              : ", changed since the merge"}
          </li>
        ))}
        {report.skipped_hidden > 0 && (
          <li>
            {plural(report.skipped_hidden, "record", "records")} that you cannot
            see
          </li>
        )}
      </ul>
    </div>
  );
}
