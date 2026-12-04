---
title: "Chat"
---

## Overview

Chat lets you ask questions about a patient's medical history in plain language. Answers are grounded in your actual records rather than whatever the model decides to invent: each turn prepends a bounded summary of the active patient's recent history to the system prompt, and the LLM can author a scoped SQLite `SELECT` to pull anything else it needs. There is no vector retrieval and no MCP server, the SQL path is the tool-call.

## How it works

<div class="diagram-frame">
<svg viewBox="0 0 920 300" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Chat flow" style="display:block;width:100%;height:auto;max-width:100%;">
    <defs>
      <pattern id="dots" width="22" height="22" patternUnits="userSpaceOnUse">
        <circle cx="1" cy="1" r="0.9" fill="rgba(28,25,23,0.10)"/>
      </pattern>
      <marker id="arrow" markerWidth="8" markerHeight="6" refX="7" refY="3" orient="auto">
        <polygon points="0 0, 8 3, 0 6" fill="#57534e"/>
      </marker>
      <marker id="arrow-accent" markerWidth="8" markerHeight="6" refX="7" refY="3" orient="auto">
        <polygon points="0 0, 8 3, 0 6" fill="#8E4449"/>
      </marker>
    </defs>
    <rect width="100%" height="100%" fill="#efeee5"/>
    <rect width="100%" height="100%" fill="url(#dots)" opacity="0.6"/>
    <!-- arrows -->
    <line x1="180" y1="120" x2="244" y2="120" stroke="#57534e" stroke-width="1" marker-end="url(#arrow)"/>
    <line x1="384" y1="120" x2="448" y2="120" stroke="#8E4449" stroke-width="1.2" marker-end="url(#arrow-accent)"/>
    <line x1="588" y1="120" x2="652" y2="120" stroke="#57534e" stroke-width="1" marker-end="url(#arrow)"/>
    <line x1="792" y1="120" x2="852" y2="120" stroke="#57534e" stroke-width="1" marker-end="url(#arrow)"/>
    <!-- arrow labels — centered on each segment midpoint, ~8px above the line -->
    <rect x="188" y="98" width="48" height="14" rx="2" fill="#efeee5"/>
    <text x="212" y="108" font-family="'Geist Mono',monospace" font-size="8" fill="#65655c" text-anchor="middle" letter-spacing="0.06em">PROMPT</text>
    <rect x="392" y="98" width="48" height="14" rx="2" fill="#efeee5"/>
    <text x="416" y="108" font-family="'Geist Mono',monospace" font-size="8" fill="#8E4449" text-anchor="middle" letter-spacing="0.06em">SELECT</text>
    <rect x="596" y="98" width="48" height="14" rx="2" fill="#efeee5"/>
    <text x="620" y="108" font-family="'Geist Mono',monospace" font-size="8" fill="#65655c" text-anchor="middle" letter-spacing="0.06em">ROWS</text>
    <rect x="798" y="98" width="48" height="14" rx="2" fill="#efeee5"/>
    <text x="822" y="108" font-family="'Geist Mono',monospace" font-size="8" fill="#65655c" text-anchor="middle" letter-spacing="0.06em">REPLY</text>
    <!-- nodes -->
    <!-- 1. User question -->
    <rect x="40" y="80" width="140" height="80" rx="6" fill="#faf7f2"/>
    <rect x="40" y="80" width="140" height="80" rx="6" fill="rgba(87,83,78,0.10)" stroke="#78716c" stroke-width="1"/>
    <rect x="48" y="88" width="36" height="12" rx="2" fill="transparent" stroke="rgba(120,113,108,0.40)" stroke-width="0.8"/>
    <text x="66" y="97" font-family="'Geist Mono',monospace" font-size="7" fill="rgba(120,113,108,0.9)" text-anchor="middle" letter-spacing="0.08em">USER</text>
    <text x="110" y="124" font-family="'Geist',sans-serif" font-size="12" font-weight="600" fill="#1c1917" text-anchor="middle">Question</text>
    <text x="110" y="140" font-family="'Geist Mono',monospace" font-size="9" fill="#57534e" text-anchor="middle">"last cholesterol</text>
    <text x="110" y="152" font-family="'Geist Mono',monospace" font-size="9" fill="#57534e" text-anchor="middle">results?"</text>
    <!-- 2. SQL gen LLM (focal) -->
    <rect x="244" y="80" width="140" height="80" rx="6" fill="#faf7f2"/>
    <rect x="244" y="80" width="140" height="80" rx="6" fill="rgba(142,68,73,0.10)" stroke="#8E4449" stroke-width="1.2"/>
    <rect x="252" y="88" width="36" height="12" rx="2" fill="transparent" stroke="rgba(142,68,73,0.50)" stroke-width="0.8"/>
    <text x="270" y="97" font-family="'Geist Mono',monospace" font-size="7" fill="#8E4449" text-anchor="middle" letter-spacing="0.08em">LLM</text>
    <text x="314" y="120" font-family="'Geist',sans-serif" font-size="12" font-weight="600" fill="#1c1917" text-anchor="middle">SQL generation</text>
    <text x="314" y="136" font-family="'Geist Mono',monospace" font-size="9" fill="#57534e" text-anchor="middle">schema-aware</text>
    <text x="314" y="148" font-family="'Geist Mono',monospace" font-size="9" fill="#57534e" text-anchor="middle">prompt</text>
    <!-- 3. SQLite -->
    <rect x="448" y="80" width="140" height="80" rx="6" fill="#faf7f2"/>
    <rect x="448" y="80" width="140" height="80" rx="6" fill="rgba(28,25,23,0.05)" stroke="#57534e" stroke-width="1"/>
    <rect x="456" y="88" width="36" height="12" rx="2" fill="transparent" stroke="rgba(87,83,78,0.40)" stroke-width="0.8"/>
    <text x="474" y="97" font-family="'Geist Mono',monospace" font-size="7" fill="rgba(87,83,78,0.9)" text-anchor="middle" letter-spacing="0.08em">DB</text>
    <text x="518" y="120" font-family="'Geist',sans-serif" font-size="12" font-weight="600" fill="#1c1917" text-anchor="middle">Execute query</text>
    <text x="518" y="136" font-family="'Geist Mono',monospace" font-size="9" fill="#57534e" text-anchor="middle">SQLite · read-only</text>
    <text x="518" y="148" font-family="'Geist Mono',monospace" font-size="9" fill="#57534e" text-anchor="middle">scope-checked</text>
    <!-- 4. LLM compose -->
    <rect x="652" y="80" width="140" height="80" rx="6" fill="#faf7f2"/>
    <rect x="652" y="80" width="140" height="80" rx="6" fill="#ffffff" stroke="#1c1917" stroke-width="1"/>
    <rect x="660" y="88" width="36" height="12" rx="2" fill="transparent" stroke="rgba(28,25,23,0.40)" stroke-width="0.8"/>
    <text x="678" y="97" font-family="'Geist Mono',monospace" font-size="7" fill="rgba(28,25,23,0.8)" text-anchor="middle" letter-spacing="0.08em">LLM</text>
    <text x="722" y="120" font-family="'Geist',sans-serif" font-size="12" font-weight="600" fill="#1c1917" text-anchor="middle">Compose answer</text>
    <text x="722" y="136" font-family="'Geist Mono',monospace" font-size="9" fill="#57534e" text-anchor="middle">grounded in rows</text>
    <!-- 5. Reply with sidebar -->
    <rect x="852" y="80" width="48" height="80" rx="6" fill="#faf7f2"/>
    <rect x="852" y="80" width="48" height="80" rx="6" fill="rgba(28,25,23,0.05)" stroke="#57534e" stroke-width="1"/>
    <text x="876" y="124" font-family="'Geist',sans-serif" font-size="11" font-weight="600" fill="#1c1917" text-anchor="middle">UI</text>
    <text x="876" y="140" font-family="'Geist Mono',monospace" font-size="8" fill="#57534e" text-anchor="middle">+sidebar</text>
    <!-- footer note -->
    <line x1="40" y1="220" x2="900" y2="220" stroke="rgba(28,25,23,0.10)" stroke-width="0.8"/>
    <text x="40" y="244" font-family="'Geist',sans-serif" font-size="13" fill="#57534e">SQL is generated, not retrieved — every question hits the live DB. Every cited row's document_id lands in the source documents sidebar.</text>
  </svg>
</div>

1. **Patient context rollup**. Before the LLM sees the question, `build_patient_context` assembles a short summary of the active patient and attaches it to the system prompt: identity (name, DOB, sex), the last 10 documents, the last 20 lab results, and the last 10 medications. This runs on every turn so simple questions ("what's my date of birth?", "what was my last blood test?") never need a SQL round-trip.
2. **SQL generation**. For anything outside the rollup, the LLM turns your natural-language question into a SQL query against the structured tables (`documents`, `lab_results`, `encounters`, `medications`, …).
3. **Query execution**. The SQL runs in a sandbox: a separate read-only connection where the patient tables hold only the active patient's rows, so the query cannot reach another patient whatever its `WHERE` clause says. Only `SELECT` statements on those tables and on shared reference tables are allowed; users, sessions and the schema tables are off limits. A query stops after 5 seconds and returns at most 100 rows. A question without a selected patient is refused unless you are an admin.
4. **Answer generation**. The LLM uses the patient rollup and any rows it got back to compose a natural-language reply.
5. **Source documents**. Every document referenced in the conversation is listed in the **Source documents** sidebar to the right, newest answer first. Click a row to jump to its detail page. When the LLM's SQL touches the `documents` table but forgets to select `documents.id`, the backend falls back to matching the result rows against the documents table by `original_filename` / `doc_date` / `doc_type` (scoped to the active patient) so the sidebar still populates.

### Example questions

- "What were my last cholesterol results?"
- "When was my last blood test?"
- "What medications am I currently taking?"
- "Show me all visits to Dr. Mueller"
- "What diagnoses have been made in the last year?"
- "How has my hemoglobin changed over time?"
- "When is my next follow-up appointment?"

Answers are rendered as Markdown with two restrictions, because the model's output can be steered by text inside a document: links only work when they point at a document in Asclepius (`/documents/<id>`, or a source file name that resolves to one), anything else is shown as plain text, and images are never rendered.

## Chat history

Chat history is persisted per user and per patient, including the source documents attached to each assistant reply, so reloading the page restores the links exactly as they were. Click **Start new chat** in the header to clear the current conversation. That removes the chat history for the active user/patient pair on the server (`DELETE /api/chat/history`) and empties the visible message list.

## Custom system prompt

The chat system prompt and SQL generation prompt can be customized from **Settings → Document Analysis → Prompts**:

- `chat_system` -- The system prompt that defines the assistant's personality and behavior
- `sql_generation` -- The prompt that instructs the LLM how to generate SQL queries from questions

See [LLM Configuration](../../admin-guide/llm-configuration/#custom-prompts) for details.

## Limitations

- The chat queries structured data only -- it does not search raw OCR text (use Search for that)
- The patient-context rollup is bounded (10 most recent documents, 20 most recent labs, 10 most recent medications). Older items are only reachable through the SQL path.
- Complex analytical questions may produce incorrect SQL queries
- Response quality depends on the LLM model used (larger models produce better SQL)
- Each user can send 10 messages per minute and 300 per day; above that the server answers `429` until the window passes
- A single query returns at most 100 rows and is cancelled after 5 seconds
