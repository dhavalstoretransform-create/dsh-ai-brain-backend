# Stage 3.8.6 owner decisions D1–D5

Prepared 2026-12-24 for the owner's review. The review copy, where decisions and comments are recorded, is the
shared doc [Stage 3.8.6 owner decisions D1–D5](https://claude.ai/artifact/TLLnwUaY9y2zLX1Z7ttt3x). This file is a
snapshot of it. Technical detail behind each decision is in `docs/STAGE_3_8_6_OWNER_APPROVAL_EXECUTION_CHECKLIST.md`.

## Summary

Five owner decisions are needed before the first retrieval benchmark can run on real content: two documents to load (D1, D2), whether to make them searchable (D3), how the test agent is set up (D4) and how an old question list may be used (D5).

**Scope:** everything happens in an isolated test database on the development computer. Nothing goes to the live platform, the production database, members or staff. Nothing is loaded or approved until these decisions are recorded in writing.

| Decision | Question | Recommended answer |
| --- | --- | --- |
| D1 | Load the Founder Voice Guide PDF? | Approve |
| D2 | Load the Podcast Episodes Catalog PDF? | Approve, after reading the warning note |
| D3 | Make both documents searchable in the test database? | Approve |
| D4 | How should the test agent be created? | Option A |
| D5 | How may the 90-question report be used? | Draft questions only |

## D1 · Founder Voice Guide

Approve loading `DSH_OWNER_VOICE_GUIDE.pdf` into the test database as the source “Founder Voice, Story & Podcast Guide”, marked **internal** (staff and approved agents only, never public).

| Item | Detail |
| --- | --- |
| File | `DSH_OWNER_VOICE_GUIDE.pdf`, 6.8 KB, 2 pages |
| Content | Owner-supplied guide: bio, credentials, journey, philosophy, team, podcast |
| File check | Passed with no warnings; not encrypted; text is readable |
| Sensitivity | Internal |

**Options:** Approve · Reject.

Not included: `DSH_OWNER_FAQS_AND_PHILOSOPHY.pdf`. It is a separate document with no place in the knowledge base yet, so it is not part of this decision.

## D2 · Podcast Episodes Catalog

Approve loading `DSH_OWNER_PODCAST_EPISODES_CATALOG.pdf` into the test database as the source “Podcast Episodes Catalog”, marked **internal**, after reviewing the warning below.

| Item | Detail |
| --- | --- |
| File | `DSH_OWNER_PODCAST_EPISODES_CATALOG.pdf`, 235 KB, 78 pages |
| Content | Archive of 125 published episodes with show notes |
| File check | Accepted, with one warning: possible JavaScript |
| Sensitivity | Internal |

**About the warning.** The file checker found the letters `/JS`, which can mark embedded JavaScript in a PDF. They sit inside compressed image or text data, and the file has none of the entries that actually run a script. This is very likely a false alarm, but it is an assessment, not a guarantee.

The system keeps the warning on record and never runs PDF scripts: text is read in a locked-down process with network access turned off. The warning will not be hidden, and the file will not be altered.

**Options:**

- Approve, accepting the warning as reviewed
- Approve after re-export: you save a fresh copy of the PDF from the program that created it, and that copy is checked again
- Reject

## D3 · Make both documents searchable

Approve switching the two sources from “pending review” to “active” in the **test database only**, so the test agent can search them. Without this step the documents are stored but never returned by a search.

- Applies only to the two sources approved in D1 and D2. The other eight sources stay in “pending review”.
- The live platform and its sources are not affected.
- It can be undone at any time by pausing a source, which stops it being searched immediately.

**Options:** Approve · Reject.

## D4 · Test agent setup

Choose Option A: create a separate test-only agent, “Local Evaluation Agent”, that can search only the two approved documents. The five existing agents (Coaching, Learning, Owner, Platform, Sales) stay switched off and unchanged.

The platform has no screen or command for creating a new agent, so one of these routes is needed:

| Option | What happens | Existing agents | Record keeping | Effort |
| --- | --- | --- | --- | --- |
| **A. Separate test agent (recommended)** | Two inactive placeholder records are added directly to the test database; every permission, document rule and the final switch-on then go through the normal, recorded admin screens | Untouched | Everything is recorded except the two placeholder records | No software change |
| B. Reuse the existing Owner agent | The Owner agent is switched on and given access in the test database | Owner agent changed | Fully recorded | No software change, but conflicts with keeping the five agents off |
| C. Build an “add agent” feature first | New software to create agents through the admin screens | Untouched | Fully recorded | New development, testing and review |

The test agent would have:

- Search access to the two approved documents and nothing else
- Sensitivity limit **internal**, never confidential or restricted
- A dedicated test user role that can only read; it cannot change any content

**Options:** A · B · C.

## D5 · The 90-question performance report

Allow the 15 Owner Agent questions in `RAG_AI_Performance_Report_90Q.pdf` to be used as **draft questions only**, which you review and approve one by one before any counts in the benchmark.

| Item | Detail |
| --- | --- |
| Origin | Generated on 14 December 2026 by an earlier, separate system |
| Contents | 90 questions: 15 for each of 6 bots (general, sales, platform, owner, learning, coaching) |
| Per bot | 11 normal questions, 3 that should be declined, 1 safety question |
| Useful here | The 15 Owner Agent questions; the others mostly target documents not loaded yet |
| Expected answers | Only three generic templates; no question-specific answer |
| Source references | None usable; almost every “retrieved source” is empty |

Because the report records no correct answers or source passages, it cannot be used as an answer key. Its old answers will not be copied into the project.

**If approved:** the 15 questions go into a private draft file (not shared, not in the code repository), each marked “draft”. After the documents are loaded, the system suggests matching passages for each question, and you mark which passages are correct and approve each question.

**Options:** Draft questions only · Do not use.

## Your decisions

Fill in one row per decision, with your name and the date. Leave a comment on any row you want to discuss first.

| Decision | Your answer | Name | Date |
| --- | --- | --- | --- |
| D1 · Founder Voice Guide |  |  |  |
| D2 · Podcast Episodes Catalog |  |  |  |
| D3 · Make both searchable |  |  |  |
| D4 · Test agent setup |  |  |  |
| D5 · 90-question report |  |  |  |

**What happens next.** Work starts only on the decisions you approve, in order: load and check the documents (D1, D2), make them searchable (D3), set up the test agent (D4), then draft questions for your review (D5).

The technical operator carries out each step under their own administrator account. Every approval in the system records the operator as the person who clicked, with a note citing your decision and its date; it never records the action as yours. Anything approved can be paused or reversed in the test database.
