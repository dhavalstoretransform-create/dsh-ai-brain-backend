# Stage 3.8.6 – Owner Decision Request (D1–D5)

Prepared 2026-12-24. **Status: all five decisions are PENDING.** No answer has been preselected.

## Why these decisions are needed

We want to measure how well the knowledge base finds the right passages for real questions. To do that, two of
your documents have to be loaded into an isolated **test database on the development computer**, and a test agent
has to be set up to search them.

Nothing here touches the live platform, the production database, members or staff. No document is loaded, made
searchable or used, and no agent is created, until you answer in writing. Each decision covers only its own step:
approving one does not approve any other.

## The decisions

### D1 · Founder Voice Guide

Should `DSH_OWNER_VOICE_GUIDE.pdf` (2 pages) be loaded into the test database as the source "Founder Voice, Story &
Podcast Guide", marked **internal** (staff and approved agents only, never public)? The file check found no
warnings.

| Choice | Consequence |
|---|---|
| ☐ Approve | The file is uploaded, checked and indexed in the test database. It is **not** searchable until D3 is approved. |
| ☐ Reject | The file is not loaded. Benchmark questions about the voice guide cannot be tested. |

### D2 · Podcast Episodes Catalog

Should `DSH_OWNER_PODCAST_EPISODES_CATALOG.pdf` (78 pages) be loaded into the test database as the source "Podcast
Episodes Catalog", marked **internal**?

**About the warning.** The automatic file check accepted the file with one warning, "possible JavaScript"
(`pdf_active_content:JS`). It found the letters `/JS`, which in a PDF can mark an embedded script. On inspection,
the letters sit inside compressed image or text data, and the file has none of the entries that actually run a
script. This is very likely a false alarm, but it is an assessment, not a guarantee. Whatever you decide:

- the warning stays on record and is never hidden or removed;
- the file is not altered;
- PDF scripts are never run: text is read in a locked-down process with network access turned off.

| Choice | Consequence |
|---|---|
| ☐ Approve (warning reviewed) | The current file is uploaded with the warning on record, then checked and indexed. It is **not** searchable until D3 is approved. |
| ☐ Approve after re-export | You save a fresh copy of the PDF from the program that created it and send it. That copy is checked again. If it raises any warning, we come back to you before loading it. |
| ☐ Reject | The file is not loaded. Benchmark questions about podcast episodes cannot be tested. |

### D3 · Make the documents searchable

Should the sources approved under D1 and/or D2 be switched from "pending review" to "active" in the **test
database only**, so the test agent can search them?

This is a separate decision from D1 and D2. Loading a document does not make it searchable, and approving this
step does not approve loading any document. The other eight sources stay in "pending review". A source can be
paused at any time, which stops it being searched immediately.

| Choice | Consequence |
|---|---|
| ☐ Approve | Loaded and indexed documents become searchable in the test database. |
| ☐ Reject | Documents may be stored, but no search returns them, so no benchmark can run. |

### D4 · Test agent setup

How should the agent used for testing be set up? The platform has no screen for creating new agents. The five
existing agents (Coaching, Learning, Owner, Platform, Sales) are currently switched off.

| Choice | What happens | Consequence |
|---|---|---|
| ☐ A. Dedicated local evaluation agent | A new, test-only agent is added directly to the test database, switched off and with no access. Its access to the approved documents and the switch-on then go through the normal, recorded admin screens. | The five existing agents are untouched. Two small placeholder records are added outside the recorded admin screens. No software change. |
| ☐ B. Reuse a seeded agent | One of the five existing agents (for example Owner) is switched on and given access in the test database. | Changes an existing agent, which conflicts with the current rule that all five stay unchanged and switched off. Fully recorded. |
| ☐ C. New agent-registration workflow | New software is built so agents can be created through the admin screens. | The five existing agents are untouched and everything is recorded. Needs development, testing and review first, which delays the benchmark. |

Under every option the test agent may search only documents approved under D1/D2 and D3, at sensitivity
**internal** at most.

### D5 · The 90-question performance report

How may `RAG_AI_Performance_Report_90Q.pdf` be used? It was generated on 14 December 2026 by an earlier, separate
system. It holds 90 questions (15 per bot). Its "expected answers" are three generic templates, not answers to
specific questions, and it names no usable source passages. It therefore cannot serve as an answer key.

| Choice | Consequence |
|---|---|
| ☐ Draft questions only | The 15 Owner Agent questions are copied into a private draft file (not shared, not in the code repository), each marked "draft". You later review each question, mark the correct passages and approve it before it counts. The report's answers are never copied or treated as correct answers. |
| ☐ Do not use | The report is not used. Benchmark questions are drafted from other material you approve. |

## How to reply

Please confirm each decision **in writing**, in one of these ways:

- tick one choice per decision above, then sign and date below and return this page;
- reply by email or written message, giving each decision ID and your choice (for example "D1: …");
- fill in the "Your decisions" table, or comment, in the shared doc "Stage 3.8.6 owner decisions D1–D5".

You may decide some items now and leave others open. Any decision without a written answer stays PENDING, and its
step does not start. Verbal agreement, silence or lack of objection is not treated as a decision. The technical
operator carries out each approved step under their own administrator account, citing your written decision and
its date. The system never records the action as yours.

| Decision | Your choice |
|---|---|
| D1 · Founder Voice Guide | |
| D2 · Podcast Episodes Catalog | |
| D3 · Make documents searchable | |
| D4 · Test agent setup | |
| D5 · 90-question report | |

Owner name: ______________________________

Decision date: ______________________________

Signature or written confirmation reference: ______________________________
