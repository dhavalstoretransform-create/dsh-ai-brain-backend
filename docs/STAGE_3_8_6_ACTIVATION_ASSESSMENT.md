# Stage 3.8.6: activation assessment for the two benchmark documents

**Status: ASSESSMENT ONLY. Nothing is activated in Phase E.** Activation is a separate decision, with separate authorization and a separate, explicit API operation.

Scope: the benchmark database only. The documents are `DSH_OWNER_PODCAST_EPISODES_CATALOG.pdf` and `DSH_OWNER_VOICE_GUIDE.pdf`, with sources `podcast-episodes-catalog` and `founder-voice-guide`. The five existing agents (OWNER, LEARNING, COACHING, PLATFORM, SALES) are not part of this.

## 1. Why activation matters for retrieval

Retrieval authorization (`access.decide`, PostgreSQL) allows a chunk only if **all** of these hold:

- the agent is active;
- the **source** is `active`;
- the **document** is `active`;
- the **version** is `active`, and its approval is `approved`;
- the sensitivity is within the agent's ceiling;
- a document or source access rule allows the agent. The default is deny (`no_rule`).

Qdrant payload filters are not an authorization boundary. Being in Qdrant (Phase E) makes nothing retrievable on its own.

## 2. State before and after Phase E

| Object | Before Phase E | After Phase E (current, verified 2026-12-24) | Needed for retrieval |
|---|---|---|---|
| Versions (2) | `approved`, approval `approved` | `indexed`, approval `approved` | `active` |
| Documents (2) | `registered` | `registered` | `active` |
| Sources (2) | `pending_review` | `pending_review` | `active` |
| Agents (5 existing) | inactive, no rules | unchanged | not used: the evaluation agent comes from the Phase F decisions |

## 3. Required transitions (each one an explicit, separate API call)

1. **Version activation**, once per version: `POST /knowledge/documents/{document_id}/versions/{version_id}/activate`.
   - Requires `knowledge.manage` **and** `knowledge.approve`.
   - Allowed only if the version's current chunking run has a `verified` indexing run, and the version status is `indexed`. Both are true only after Phase E.
   - Effect: any previously active version of the document is superseded, the version becomes `active` with `activated_at`, the **document** becomes `active` with `current_version_id` set, and a `document.activated` audit row is written. Agents and access rules are not touched.
   - There is no automatic activation: indexing never calls it (Stage 3.7 design, covered by the integration test "activation manual").
2. **Source lifecycle**, once per source: `POST /knowledge/sources/{source_id}/status`.
   - Allowed path: `pending_review → approved → active`, two calls with bodies `{"status": "approved", "reason": "…"}` and then `{"status": "active", "reason": "…"}`.
   - Requires `knowledge.approve`. **`If-Match` with the source's current ETag is mandatory** (`required=True`), so each call needs a fresh `GET` first.
   - Each call writes a `source.status_changed` audit row.

The order does not matter for authorization: retrieval needs all of them. Activating the versions first is natural, because activation does not depend on the source status.

## 4. Dependencies

- Activation depends on Phase E: a verified indexing run in the serving collection, and version status `indexed`.
- Source activation is independent of indexing, but changes an **approval-related record**. It therefore needs the same explicit authorization as version activation.
- Retrieval tests (Phase G) also need an active evaluation agent, its role mapping and access rules. These are decided in D1–D5 / Phase F (the audited `POST /knowledge/agents` endpoint, inactive by default). They are not part of activation.
- Nothing in activation touches the five existing agents, role mappings or access rules.

## 5. How to verify activation safely (when authorized)

1. Before: take a snapshot with full-row hashes, as in Phase E. Run a retrieval authorization check that is expected to be denied (for example the reason `version_not_active` or `source_not_active`) to establish a baseline.
2. Do the calls one at a time through the application API, using an account with `knowledge.approve`. There are no direct SQL writes and no automatic retries; record each response.
3. After, with read-only queries:
   - versions `active` with `activated_at`, approval `approved`;
   - documents `active` with `current_version_id` set to the version;
   - sources `active`;
   - exactly the expected audit rows (`document.activated` ×2, `source.status_changed` ×4);
   - indexing runs, the collection and the Qdrant points unchanged (`--verify-only` passes);
   - agents, roles and access rules unchanged (row hashes).
4. Retrieval is still denied until an agent with an access rule exists (`no_rule` / agent inactive). This confirms that activation alone grants nothing.
5. **Rollback** goes through the application only. A source can go `active → paused`; a version is replaced only by activating another version. There is no direct SQL.

## 6. Decision needed

Activation of the two versions and of the two sources needs explicit authorization. It is not part of Phase E and is not prepared as an executable script.
