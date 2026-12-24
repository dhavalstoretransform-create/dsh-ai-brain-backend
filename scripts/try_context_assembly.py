"""Stage 3.8.5 end to end: run a real Stage 3.8.4 search as a user, then assemble its context.

Usage (from the backend folder, virtual environment active, LOCAL database only):

    python -m scripts.try_context_assembly --email coach@example.com --agent my_test_agent \\
        --query "How do members book a coaching session?"
    ... --limit 10 --max-tokens 1500     # more results, a smaller budget
    ... --text                            # also print the rendered context text
    ... --json                            # print the whole AssembledContext as JSON

What it needs (exactly what the search endpoint needs):
- the API's .env: DATABASE_URL (local), QDRANT_URL, EMBEDDING_*, RETRIEVAL_AUDIT_HMAC_KEY,
  QUERY_EMBEDDING_URL and QUERY_EMBEDDING_SERVICE_TOKEN;
- the query embedding service running (python -m app.workers.query_embedder);
- an active user (--email) whose role is mapped to an ACTIVE agent (--agent) that has a
  retrieve/full rule on a source with active, indexed documents.

The search runs through ``retrieval.search.search`` with that user's real roles and permissions,
so authorisation, PostgreSQL checks and the retrieval audit are exactly those of the API (one audit
row per run, with the HMAC of the query, never the text). Nothing else is written. The password is
not needed and no session is created: this is a developer tool for a local database.

It refuses any database that is not on this machine (Neon included). Secrets are never printed.
"""

import argparse
import asyncio
import json
import sys
import uuid
from urllib.parse import urlsplit

from sqlalchemy import select

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.database.session import Database
from app.integrations.qdrant.client import QdrantConnection
from app.integrations.qdrant.index import QdrantVectorIndex
from app.integrations.query_embedding import QueryEmbeddingClient
from app.modules.authentication.principal import AuthenticatedUser
from app.modules.rag.context import AssembledContext, ContextStatus, assemble_context
from app.modules.retrieval import search as retrieval
from app.modules.retrieval.hashing import QueryHasher
from app.modules.users.models import User

# The same role and permission lookups the API uses when it authenticates a request.
from app.modules.users.service import (
    _user_permissions_subquery,
    _user_roles_subquery,
    normalize_email,
)

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
DENIED_HELP = """\
The search was refused (403). Every one of these must hold:
  - the user is active and has knowledge.read (owner, admin, coach, member and super_admin do);
  - the agent exists and is ACTIVE (POST /knowledge/agents/{key}/activate);
  - one of the user's roles is mapped to the agent (PUT /knowledge/agents/{key}/roles/{role});
    super_admin and owner get no implicit access.
Unknown, inactive and unmapped agents all give this same answer, by design."""


async def load_user(database: Database, email: str) -> AuthenticatedUser | None:
    async with database.session_factory() as session:
        row = (
            await session.execute(
                select(User, _user_roles_subquery(), _user_permissions_subquery()).where(
                    User.email == normalize_email(email), User.is_active.is_(True)
                )
            )
        ).one_or_none()
    if row is None:
        return None
    user, roles, permissions = row
    return AuthenticatedUser(
        id=user.id,
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        is_verified=user.is_verified,
        last_login_at=user.last_login_at,
        roles=frozenset(roles or ()),
        permissions=frozenset(permissions or ()),
        session_id=uuid.uuid4(),  # not used by search; no session row is created
    )


def report(context: AssembledContext, show_text: bool) -> None:
    b, s = context.budget, context.statistics
    print(
        f"\nstatus: {context.status.value}   agent: {context.agent_key}"
        f"   context version: {context.context_version}"
    )
    print(
        f"budget: {b.used_tokens}/{b.maximum_tokens} tokens used, {b.remaining_tokens} left "
        f"(tokenizer {b.tokenizer}{', ESTIMATED' if b.estimated else ''})"
    )
    print(
        f"results: {s.received} received, {s.included} included, {s.duplicates_removed} duplicates, "
        f"{s.empty_removed} empty, {s.over_budget} over budget, {s.truncated} truncated"
    )
    if context.segments:
        print("\nincluded excerpts (in retrieval order):")
    for seg in context.segments:
        p = seg.provenance
        where = " > ".join(p.heading_path) or "-"
        pages = f"  pages {p.page_start}-{p.page_end or p.page_start}" if p.page_start is not None else ""
        flags = " TRUNCATED" if seg.truncated else ""
        print(
            f"  {seg.position}. rank {seg.rank}  score {seg.retrieval_score:.4f}"
            f"  {seg.token_count} tokens{flags}"
        )
        print(f"     {p.title or '(no title)'} | {p.source_url or '(no URL)'} | section: {where}{pages}")
        print(f"     chunk {seg.chunk_id}  document {seg.document_id}  version {seg.version_id}")
        preview = " ".join(seg.content.split())
        print(f'     "{preview[:160]}{"..." if len(preview) > 160 else ""}"')
        for d in seg.duplicates:
            print(
                f"     + duplicate rank {d.rank} ({d.reason.value}): "
                f"{d.title or '(no title)'} | {d.source_url or '(no URL)'}"
            )
    if context.excluded:
        print("\nexcluded:")
        for e in context.excluded:
            extra = f" (duplicate of {e.duplicate_of})" if e.duplicate_of else ""
            print(f"  rank {e.rank}: {e.reason.value}{extra}")
    if context.status is not ContextStatus.OK:
        print("\nNo usable context: the agent has no knowledge to answer from. Nothing is invented.")
    if show_text and context.text:
        print(
            "\n--- rendered context (untrusted data, for a user/data message, never system instructions) ---"
        )
        print(context.text)
        print("--- end of rendered context ---")


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    host = urlsplit(settings.DATABASE_URL.get_secret_value()).hostname or ""
    if host not in LOCAL_HOSTS:
        print(f"Refusing: DATABASE_URL points to {host!r}, not this machine. Use a local database.")
        return 2
    if settings.RETRIEVAL_AUDIT_HMAC_KEY is None:
        print("RETRIEVAL_AUDIT_HMAC_KEY is not set: every search would be refused (503). Set it in .env.")
        return 2

    database = Database(settings)
    qdrant = QdrantConnection(settings)
    embedder = QueryEmbeddingClient.from_settings(settings)
    try:
        if embedder is None:
            print(
                "QUERY_EMBEDDING_SERVICE_TOKEN (or the embedding settings) is missing: search is unavailable."
            )
            return 2
        if not await embedder.ready():
            print(f"The query embedding service at {settings.QUERY_EMBEDDING_URL} is not ready.")
            print("Start it with: python -m app.workers.query_embedder  (same token in both .env files).")
            return 2
        user = await load_user(database, args.email)
        if user is None:
            print("No active user with that email.")
            return 2
        print(f"user roles: {', '.join(sorted(user.roles)) or '(none)'}")

        index = QdrantVectorIndex(qdrant.client, timeout_seconds=settings.RETRIEVAL_QDRANT_TIMEOUT_SECONDS)
        async with database.session_factory() as session:
            result = await retrieval.search(
                session,
                settings,
                user,
                args.agent,
                args.query,
                args.limit,
                embedder=embedder,
                index=index,
                hasher=QueryHasher.from_settings(settings),
            )
        print(f"search: {len(result.results)} authorised result(s) (limit {result.limit})")

        context = assemble_context(result, settings, max_tokens=args.max_tokens)
        if args.json:
            print(json.dumps(json.loads(context.model_dump_json()), indent=2, ensure_ascii=False))
        else:
            report(context, args.text)
        return 0
    except AppError as exc:
        print(f"\nrefused: {exc.status_code} {exc.code}: {exc.message}")
        if exc.code == "permission_denied":
            print(DENIED_HELP)
        return 1
    finally:
        if embedder is not None:
            await embedder.close()
        await qdrant.close()
        await database.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--email", required=True, help="the user to search as (their real roles are used)")
    parser.add_argument("--agent", required=True, help="the agent's registry key")
    parser.add_argument("--query", required=True, help="the question, in English")
    parser.add_argument(
        "--limit", type=int, default=None, help="results wanted (default RETRIEVAL_DEFAULT_LIMIT)"
    )
    parser.add_argument("--max-tokens", type=int, default=None, help="a smaller context budget for this run")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--text", action="store_true", help="also print the rendered context text")
    output.add_argument("--json", action="store_true", help="print the whole context as JSON")
    args = parser.parse_args()
    if args.max_tokens is not None and args.max_tokens < 1:
        parser.error("--max-tokens must be a positive integer")
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
