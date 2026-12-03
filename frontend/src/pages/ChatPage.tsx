import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import api from "@/api/client";
import { usePatient } from "@/contexts/PatientContext";
import { usePointerCoarse } from "@/hooks/useMediaQuery";
import Sheet from "@/components/ui/Sheet";
import { FileText, MessageCircle, Plus, Send } from "lucide-react";
import { AiOrb } from "@/components/ui/AiOrb";
import ChatMarkdown from "@/components/chat/ChatMarkdown";

interface ChatSource {
  id: number;
  filename: string | null;
  doc_type: string | null;
  event_date: string | null;
}

/** Source-document list, shared by the lg+ sidebar and the phone Sheet. */
function SourcesList({ sources }: { sources: ChatSource[] }) {
  if (sources.length === 0) {
    return (
      <p className="px-2 py-6 text-center text-xs text-muted-foreground">
        Documents the assistant cites will show up here.
      </p>
    );
  }
  return (
    <ul className="space-y-1">
      {sources.map((src) => (
        <li key={src.id}>
          <Link
            to={`/documents/${src.id}`}
            className="flex flex-col gap-0.5 rounded-md border bg-background px-2 py-1.5 text-xs hover:bg-accent coarse:py-2.5"
            title={src.filename || `Document #${src.id}`}
          >
            <span className="flex items-center gap-1.5 font-medium">
              <FileText className="h-3 w-3 flex-shrink-0 text-primary" />
              <span className="truncate">
                {src.filename || `Document #${src.id}`}
              </span>
            </span>
            {(src.doc_type || src.event_date) && (
              <span className="pl-4 text-[10px] text-muted-foreground">
                {[src.doc_type, src.event_date].filter(Boolean).join(" • ")}
              </span>
            )}
          </Link>
        </li>
      ))}
    </ul>
  );
}

interface Message {
  role: "user" | "assistant";
  content: string;
  created_at?: string;
  sources?: ChatSource[];
}

export default function ChatPage() {
  const { selectedPatient } = usePatient();
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [loading, setLoading] = useState(false);
  const [sourcesOpen, setSourcesOpen] = useState(false);
  const bottomRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const coarsePointer = usePointerCoarse();

  /** Grow the composer with its content, clamped to ~4 rows. */
  const autoGrowComposer = () => {
    const el = composerRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 120)}px`;
  };

  useEffect(() => {
    if (!selectedPatient) return;
    api
      .get("/chat/history", { params: { patient_id: selectedPatient.id } })
      .then((res) => setMessages(res.data.messages || []));
  }, [selectedPatient]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  // Collect every unique source mentioned anywhere in the conversation,
  // most-recent first so the sidebar reflects the latest answer's context.
  const allSources = useMemo<ChatSource[]>(() => {
    const seen = new Set<number>();
    const list: ChatSource[] = [];
    for (let i = messages.length - 1; i >= 0; i--) {
      const srcs = messages[i].sources;
      if (!srcs) continue;
      for (const s of srcs) {
        if (seen.has(s.id)) continue;
        seen.add(s.id);
        list.push(s);
      }
    }
    return list;
  }, [messages]);

  const send = async () => {
    if (!input.trim() || loading) return;
    const msg = input.trim();
    setInput("");
    if (composerRef.current) composerRef.current.style.height = "auto";
    setMessages((m) => [...m, { role: "user", content: msg }]);
    setLoading(true);

    try {
      const res = await api.post("/chat", {
        patient_id: selectedPatient?.id,
        message: msg,
      });
      setMessages((m) => [
        ...m,
        {
          role: "assistant",
          content: res.data.response,
          sources: Array.isArray(res.data.sources) ? res.data.sources : [],
        },
      ]);
    } catch {
      setMessages((m) => [
        ...m,
        {
          role: "assistant",
          content: "Sorry, I encountered an error. Please try again.",
        },
      ]);
    } finally {
      setLoading(false);
    }
  };

  if (!selectedPatient) {
    return (
      <div className="flex flex-col items-center gap-2 py-12 text-muted-foreground">
        <MessageCircle className="h-8 w-8" />
        <p>Select a patient to start a conversation</p>
      </div>
    );
  }

  const startNewChat = async () => {
    if (loading) return;
    try {
      await api.delete("/chat/history", {
        params: { patient_id: selectedPatient?.id },
      });
      setMessages([]);
    } catch {
      // ignore — leave UI as is
    }
  };

  return (
    // h-full fills the AppLayout <main> scroll container (a definite-height
    // flex item inside the h-dvh shell), so the page never guesses at
    // top-bar/padding offsets: messages flex-fill and scroll internally,
    // the composer stays pinned at the bottom.
    <div className="flex h-full min-h-0 gap-4">
      {/* Conversation column */}
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <div className="mb-3 flex items-center justify-end gap-2">
          {allSources.length > 0 && (
            <button
              onClick={() => setSourcesOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-sm hover:bg-muted lg:hidden coarse:min-h-11"
            >
              <FileText className="h-4 w-4 text-primary" />
              Sources ({allSources.length})
            </button>
          )}
          <button
            onClick={startNewChat}
            disabled={loading}
            className="inline-flex items-center gap-2 rounded-md border px-3 py-1.5 text-sm hover:bg-muted disabled:opacity-50 coarse:min-h-11"
          >
            <Plus className="h-4 w-4" />
            Start new chat
          </button>
        </div>

        {/* Messages */}
        <div className="min-h-0 flex-1 overflow-y-auto rounded-lg border p-4">
          {messages.length === 0 && (
            <p className="py-8 text-center text-muted-foreground">
              Ask a question about {selectedPatient.display_name}'s medical
              history
            </p>
          )}
          {messages.map((msg, i) => {
            return (
              <div
                key={i}
                className={`mb-4 ${msg.role === "user" ? "text-right" : ""}`}
              >
                <div
                  className={`inline-block max-w-[80%] rounded-lg px-4 py-2 text-sm ${
                    msg.role === "user"
                      ? "bg-primary text-primary-foreground whitespace-pre-wrap text-left"
                      : "bg-muted text-left"
                  }`}
                >
                  {msg.role === "assistant" ? (
                    <div className="markdown-body">
                      <ChatMarkdown
                        content={msg.content}
                        sources={msg.sources || []}
                      />
                    </div>
                  ) : (
                    msg.content
                  )}
                </div>
                {msg.role === "assistant" &&
                  msg.sources &&
                  msg.sources.length > 0 && (
                    <div className="mt-1.5 flex flex-wrap gap-1.5">
                      <span className="text-[10px] uppercase tracking-wide text-muted-foreground mt-1">
                        Sources
                      </span>
                      {msg.sources.map((src) => (
                        <Link
                          key={src.id}
                          to={`/documents/${src.id}`}
                          className="inline-flex items-center gap-1 rounded-full border bg-background px-2 py-0.5 text-xs hover:bg-accent"
                          title={
                            [src.doc_type, src.event_date]
                              .filter(Boolean)
                              .join(" • ") || "Open document"
                          }
                        >
                          <FileText className="h-3 w-3 text-primary" />
                          <span className="truncate max-w-[240px]">
                            {src.filename || `Document #${src.id}`}
                          </span>
                        </Link>
                      ))}
                    </div>
                  )}
              </div>
            );
          })}
          {loading && (
            <div className="mb-4">
              <div className="inline-flex items-center gap-2 rounded-lg bg-muted px-4 py-2 text-sm text-muted-foreground">
                <AiOrb state="composing" aria-label="Assistant is thinking" />
                Thinking...
              </div>
            </div>
          )}
          <div ref={bottomRef} />
        </div>

        {/* Input */}
        <div className="mt-3 flex items-end gap-2">
          <textarea
            ref={composerRef}
            rows={1}
            value={input}
            onChange={(e) => {
              setInput(e.target.value);
              autoGrowComposer();
            }}
            onKeyDown={(e) => {
              // Fine pointers: Enter sends, Shift+Enter inserts a newline.
              // Coarse pointers: Enter always inserts a newline; only the
              // send button sends.
              if (e.key === "Enter" && !e.shiftKey && !coarsePointer) {
                e.preventDefault();
                send();
              }
            }}
            placeholder="Ask about medical history..."
            className="flex-1 resize-none rounded-md border bg-background px-4 py-2 text-base sm:text-sm focus:outline-none focus:ring-2 focus:ring-primary"
            disabled={loading}
          />
          <button
            onClick={send}
            disabled={loading || !input.trim()}
            aria-label="Send"
            title="Send"
            className="inline-flex h-9 w-9 flex-shrink-0 items-center justify-center rounded-md bg-primary text-primary-foreground hover:bg-primary/90 disabled:opacity-50 coarse:h-11 coarse:w-11"
          >
            <Send className="h-4 w-4" />
          </button>
        </div>
      </div>

      {/* Sources sidebar */}
      <aside className="hidden lg:flex w-72 flex-col rounded-lg border bg-card">
        <div className="flex items-center gap-2 border-b px-3 py-2">
          <FileText className="h-4 w-4 text-primary" />
          <span className="text-sm font-medium">Source documents</span>
          {allSources.length > 0 && (
            <span className="ml-auto text-xs text-muted-foreground">
              {allSources.length}
            </span>
          )}
        </div>
        <div className="flex-1 overflow-y-auto p-2">
          <SourcesList sources={allSources} />
        </div>
      </aside>

      {/* Sources sheet, below lg */}
      <Sheet
        open={sourcesOpen}
        onOpenChange={setSourcesOpen}
        title={`Source documents (${allSources.length})`}
      >
        <SourcesList sources={allSources} />
      </Sheet>
    </div>
  );
}
