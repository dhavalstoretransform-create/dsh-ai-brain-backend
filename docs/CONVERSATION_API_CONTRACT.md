# Conversation API contract (draft)

**Status:** draft for review by the backend and frontend teams. Last updated 2026-12-25.

This draft proposes how the frontend and backend exchange conversations: creating and listing them, sending a message, and streaming the reply with its sources. Nothing here exists in the backend yet; phase 3 of the frontend roadmap starts once both sides approve it.

## Scope and principles

The backend owns every decision about a reply. The frontend sends the user's words and a conversation id, then renders what comes back.

| Concern | Owner | Frontend role |
| --- | --- | --- |
| Conversation history and ordering | Backend (stored per conversation) | Displays it; never sends history back |
| Context resolution ("tell me more", "what about that?") | Backend | None |
| Query rewriting, intent and greeting detection | Backend | None |
| Business-scope detection | Backend | Shows a distinct out-of-scope state when told |
| Retrieval, generation and citations | Backend | Renders text with `SafeMarkdown`, shows citations |
| Which agent answers | Backend (from the user's roles) | None in version 1 |
| Authorization | Backend, on every request | Route guards for UX only |

Principles:

- **Server is the source of truth.** The client keeps no message text in web storage and restores everything from the API after a reload.
- **One message in flight per conversation.** The backend rejects a second send while a reply is generating; the frontend disables the composer meanwhile.
- **Streaming by default.** Replies arrive as Server-Sent Events over the send-message request itself, so no extra connection or socket is needed.
- **Same conventions as today.** Bearer access token, the existing error envelope, snake_case JSON, ISO 8601 timestamps in UTC.
- **Version 1 is text only.** No attachments, voice, editing past messages or branching.

## Endpoints

Seven endpoints under `/api/v1/conversations` cover version 1, following the backend's existing style: plural kebab-case paths, UUID ids, no trailing slashes and `page`/`page_size` pagination.

| Method and path | Purpose | Request | Success response |
| --- | --- | --- | --- |
| `POST /conversations` | Start a conversation | `{}` (title optional) | 201 `Conversation` |
| `GET /conversations` | List the user's conversations, most recent activity first | `?page=1&page_size=20` | 200 `ConversationPage` |
| `GET /conversations/{conversation_id}` | One conversation | none | 200 `Conversation` |
| `PATCH /conversations/{conversation_id}` | Rename | `{"title": "..."}` | 200 `Conversation` |
| `DELETE /conversations/{conversation_id}` | Delete with all its messages | none | 204 |
| `GET /conversations/{conversation_id}/messages` | History, newest first | `?page=1&page_size=50` | 200 `MessagePage` |
| `POST /conversations/{conversation_id}/messages` | Send a message and receive the reply | `SendMessageRequest`, `Accept: text/event-stream` | 200 SSE stream (see Streaming) |

Notes:

- **Pages** use the existing envelope `{items, total, page, page_size}`, as `DocumentPage` does. Page size is at most 100.
- **History is newest first** so the first page is what the chat shows; the frontend reverses it for display and loads older pages when the user scrolls up.
- **Stopping a reply** is done by closing the stream request. The backend stops generating and stores the reply as `cancelled` with the text produced so far.
- **No agent in the path.** Unlike retrieval (`/knowledge/agents/{agent_key}/...`), the backend picks the agent when the conversation starts and stores it on the conversation; see the open questions.
- **Requests forbid unknown fields**, as every backend request model does today (`extra="forbid"`).
- **Not in version 1:** feedback on replies, sharing, search across conversations, and an admin view of other users' conversations.

## Data shapes

All fields are snake_case JSON; timestamps are ISO 8601 with a UTC offset; ids are UUIDs. Citation fields reuse the names the retrieval endpoint already returns.

**Conversation**

| Field | Type | Notes |
| --- | --- | --- |
| `id` | UUID | |
| `title` | string or null | Null until set; the backend may set it from the first message |
| `agent_key` | string | The agent answering this conversation, chosen by the backend |
| `agent_name` | string | Display name, e.g. "Coaching Agent" |
| `message_count` | integer | User and assistant messages together |
| `created_at` | timestamp | |
| `updated_at` | timestamp | Rename or new message |
| `last_message_at` | timestamp or null | Sort key for the list |

**Message**

| Field | Type | Notes |
| --- | --- | --- |
| `id` | UUID | |
| `conversation_id` | UUID | |
| `role` | `user` or `assistant` | No system messages are ever returned |
| `content` | string | Markdown for assistant messages; rendered with `SafeMarkdown` |
| `status` | `generating`, `complete`, `cancelled` or `failed` | User messages are always `complete` |
| `behavior` | string or null | Assistant only: `answer`, `answer_partial`, `clarify`, `decline`, `social_reply` or `redirect`, the values the multi-turn benchmark already defines (`TurnBehavior`) |
| `citations` | `Citation[]` | Assistant only; empty when the reply uses no sources |
| `suggestions` | string[] | Assistant only; suggested follow-up questions, empty in version 1 |
| `error_code` | string or null | Set when `status` is `failed`, e.g. `model_unavailable` |
| `client_message_id` | UUID or null | User only: the id the client sent, for safe retries |
| `created_at` | timestamp | |
| `completed_at` | timestamp or null | |

**Citation**

| Field | Type | Notes |
| --- | --- | --- |
| `marker` | integer | Matches a `[n]` marker in the reply text, from 1 |
| `document_id`, `version_id`, `chunk_id` | UUID | As in `RetrievalResult` |
| `document_title` | string | |
| `source_url` | string or null | Shown as a link only when it is an absolute http(s) URL |
| `heading_path` | string[] | Section breadcrumb, e.g. `["Programs", "Couples coaching"]` |
| `page_start`, `page_end` | integer or null | |

Citations deliberately omit `content` and `score`. The retrieval endpoint returns whole chunks, but replies should cite sources rather than expose raw excerpts by default; whether to add a short excerpt is an open question.

**SendMessageRequest**

| Field | Type | Notes |
| --- | --- | --- |
| `content` | string, 1 to 4,000 characters after trimming | Proposed limit; longer input gets 422 |
| `client_message_id` | UUID | Generated by the client per message; resending the same id never creates a second message |

## Streaming

`POST /conversations/{conversation_id}/messages` answers with `Content-Type: text/event-stream`. Every event's `data` is one JSON object; the stream ends after `message.completed` or `message.failed`.

```mermaid
sequenceDiagram
    participant F as Frontend
    participant B as Backend API
    participant R as Retrieval
    participant C as Chat model
    F->>B: POST /conversations/{id}/messages
    Note over B: Authorize, save user message
    B-->>F: event: message.created
    B->>R: resolve context, retrieve
    R->>B: authorized chunks
    B->>C: generate(history, context)
    C->>B: text tokens
    B-->>F: event: message.delta (repeated)
    Note over B: Check citations, save reply
    B-->>F: event: message.completed
```

Dashed arrows are SSE events on the response to the POST.

Authorization, validation and the one-in-flight check happen before the 200 is sent, so those failures arrive as ordinary JSON errors (see Errors). After the 200, failures arrive as a `message.failed` event.

| Event | When | `data` |
| --- | --- | --- |
| `message.created` | First event, once both messages are stored | `{"user_message": Message, "assistant_message": Message}`, the reply with `status: "generating"` and empty `content` |
| `message.delta` | Zero or more times | `{"message_id": UUID, "text": "..."}`, text to append |
| `message.completed` | Last event on success | `{"message": Message}`, the final reply with full `content`, `behavior` and `citations` |
| `message.failed` | Last event on failure after the 200 | `{"message_id": UUID, "error": {"code": "...", "request_id": "..."}}` |

Rules for both sides:

- **The final message is authoritative.** The frontend replaces the streamed text with `message.completed`'s `content`, so the backend may post-process (for example, strip unsupported citation markers).
- **Keep-alive:** the backend sends an SSE comment (`: keep-alive`) at least every 15 seconds while working, because the frontend treats 30 seconds of silence as a timeout.
- **Token expiry mid-stream:** the access token is checked once, before the 200. A reply that outlives the 15-minute token is not cut off.
- **No resume in version 1.** If the connection drops, the frontend reloads the conversation's messages; the backend has already stored the reply as `cancelled` (or `complete`, if it finished first).
- **Unknown events are ignored** by the frontend, so the backend can add event types without breaking older clients.
- **Headers:** `Cache-Control: no-store` and `X-Accel-Buffering: no`, so proxies do not buffer the stream.

## Errors

Errors use the backend's existing envelope, `{"error": {"code", "message", "request_id", "details"}}`. The frontend chooses its wording from `code` and status and never displays `message`, so codes must be stable; three new codes are proposed, the rest exist today.

| Status | Code | Raised when | New? |
| --- | --- | --- | --- |
| 401 | `not_authenticated` | Missing or expired access token; the frontend refreshes once and retries | |
| 403 | `permission_denied` | User lacks `conversations.use`, or no active agent is mapped to their roles | |
| 404 | `not_found` | Conversation does not exist or belongs to someone else | |
| 409 | `reply_in_progress` | A reply in this conversation is still generating | Yes |
| 409 | `duplicate_message` | `client_message_id` was already used in this conversation | Yes |
| 422 | `validation_error` | Empty or over-long `content`, bad page values, unknown fields; `details` names the field | |
| 429 | `rate_limited` | Per-user message limit reached; `Retry-After` gives seconds | |
| 503 | `model_unavailable` | Chat model provider down or not configured | |
| 503 | `retrieval_unavailable` | Vector search down | |
| 504 | `retrieval_timeout` | Vector search too slow | |
| 500 | `internal_error` | Anything unexpected | |

Codes in a `message.failed` event (after the 200):

| Code | Meaning | Frontend shows |
| --- | --- | --- |
| `model_unavailable` | Provider failed mid-reply | Retry button on that message |
| `generation_timeout` | No output from the model within the backend's limit (new code) | Retry button on that message |
| `retrieval_unavailable`, `retrieval_timeout` | Search failed after the stream started | Retry button on that message |
| `internal_error` | Anything unexpected | Retry button on that message |

A retry is a new send with a new `client_message_id`; the failed reply stays in history with `status: "failed"`.

## Authorization and privacy

Every endpoint needs a signed-in user with a new permission, `conversations.use`, and every conversation is visible only to the user who created it. Coaching messages are sensitive personal data, so the rules below lean towards less access and less logging.

**Access**

- **New permission `conversations.use`**, granted by migration to all five roles (super_admin, owner, admin, member, coach). Today members and coaches hold only `knowledge.read`.
- **Ownership:** each conversation stores its owner; any request for another user's conversation returns 404, not 403, so ids reveal nothing. No role, including super_admin, can read other users' conversations in version 1, matching retrieval's no-bypass rule.
- **Agent check on every send:** the backend runs the existing `authorize_agent_use` (agent active, mapped to one of the user's roles, user holds `knowledge.read`) before each reply. If a user loses access, sending fails with 403 but their history stays readable and deletable.
- **Per-chunk checks stay:** retrieval keeps re-authorizing each chunk in PostgreSQL, so citations only ever point at documents the user may see.
- **No cookies or CSRF header:** these endpoints use the bearer token only, like every non-auth endpoint today.

**Limits**

| Setting (proposed name) | Proposed default | Enforced as |
| --- | --- | --- |
| `CONVERSATION_MESSAGE_MAX_CHARS` | 4,000 | 422 `validation_error` |
| `CONVERSATION_MESSAGES_PER_MINUTE` | 10 per user | 429 `rate_limited` + `Retry-After` |
| `CONVERSATION_MESSAGES_PER_DAY` | 300 per user | 429 `rate_limited` + `Retry-After` |
| `CONVERSATION_MAX_PER_USER` | 500 conversations | 409 `conflict` on create |

The limiter is PostgreSQL-backed, like the login limiter, so it holds across workers. `SECURITY_ARCHITECTURE.md` already lists chat token budgets as planned; the numbers above are starting points for the backend to tune.

**Privacy**

- **Logs never contain message text**, consistent with the existing rule against logging prompts or full LLM responses. Audit events follow the `domain.past_tense_verb` style and carry ids only: `conversations.created`, `conversations.deleted`, `conversations.message_sent`, `conversations.reply_failed`.
- **Retrieval audit** keeps storing an HMAC of the query, never the query, for 90 days as today.
- **Delete is a hard delete** of the conversation and its messages. Retention for conversations nobody deletes is an open question.
- **Frontend:** no message text in localStorage, sessionStorage, logs or analytics; drafts live in memory; all conversation state is cleared on sign-out.

## Open questions

The first question blocks any working chat: all five seeded agents (owner, learning, coaching, platform, sales) are inactive and have no role mappings, so today no user could get a reply.

| # | Question | This draft proposes | Decides |
| --- | --- | --- | --- |
| 1 | Which agent answers members and coaches, and is it one agent per role or a choice per conversation? | One agent per role, picked by the backend at creation; no picker in version 1 | Knowledge owner |
| 2 | How long are conversations kept when nobody deletes them? | A fixed retention period set in config, with a purge script like the retrieval-event one | Knowledge owner, backend |
| 3 | Should citations include a short excerpt for members and coaches? | No excerpt in version 1; title, section and page only | Knowledge owner |
| 4 | When the connection drops, does generation stop or finish in the background? | Stop and store as `cancelled`, to save cost and keep one behaviour for stop and disconnect | Backend |
| 5 | Are the proposed limits right (4,000 characters, 10 messages a minute, 300 a day, 500 conversations)? | The values in the Limits table | Backend |
| 6 | Is page-number pagination enough for long histories, or is a cursor needed? | Page numbers now, matching every other list; revisit above a few hundred messages | Backend, frontend |
| 7 | Who writes the conversation title? | First 60 characters of the first message; a generated title later | Frontend, backend |
| 8 | Is a plain JSON response (no streaming) needed for tests or integrations? | Not in version 1 | Backend |
| 9 | How do end-to-end tests get deterministic replies? | Backend adds a fake chat model behind the existing `ChatModel` protocol, used only in test environments | Backend |
| 10 | Which suggestion and recommendation fields come in phase 5 and 6? | Out of this draft; `suggestions` is reserved and stays empty | Both teams |

Once questions 1 to 5 are settled, the backend can build the endpoints and the frontend can start phase 3 against the fake chat model.
