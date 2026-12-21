"""seed knowledge.approve permission, knowledge agents and initial knowledge sources

Revision ID: 0004_kms_seed
Revises: 0003_kms_schema
Create Date: 2026-12-21 15:30:00

Idempotent: every insert is ``ON CONFLICT DO NOTHING`` on a natural key (permission code,
role/permission pair, agent code, source slug), so existing rows are never modified.

Conservative by design. Nothing here is approved or active:
* ``knowledge.approve`` is granted to super_admin and owner only (admin can be added later
  through the roles API if the owner decides so).
* The five agents are inactive, have a ``public`` sensitivity ceiling and no access rules.
  Agents see nothing until the owner approves access rules (default deny).
* Every source is ``pending_review``. Only public URLs are stored; no credentials.

Data is copied literally (not imported from app code), like 0002.
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004_kms_seed"
down_revision: str | Sequence[str] | None = "0003_kms_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APPROVE_PERMISSION = ("knowledge.approve", "Approve, reject and activate knowledge content")
APPROVE_ROLES = ("super_admin", "owner")

# (agent_code, registry_key, name, description)
AGENTS = [
    ("OWNER", "owner", "Owner Agent", "Answers in the founder's voice from owner-approved knowledge."),
    ("LEARNING", "learning", "Learning Agent", "Explains educational content such as episodes and guides."),
    ("COACHING", "coaching", "Coaching Agent", "Supports coaching conversations with approved methods."),
    ("PLATFORM", "platform", "Platform Agent", "Helps users with the platform, programs and FAQs."),
    ("SALES", "sales", "Sales Agent", "Answers questions about programs and services."),
]

CANONICAL_PODCAST = "dr-sarah-hensley-show"

# slug, name, source_type, base_url, trust_level, ingestion_method, sensitivity, canonical slug, metadata
SOURCES: list[tuple[str, str, str, str | None, str, str, str, str | None, dict]] = [
    (
        "doctorsarahhensley-website",
        "Dr. Sarah Hensley website",
        "website",
        "https://doctorsarahhensley.com/",
        "official",
        "web_crawl",
        "public",
        None,
        {"seed": "stage-3.1"},
    ),
    (
        "founder-voice-guide",
        "Founder Voice, Story & Podcast Guide (PDF)",
        "document",
        None,
        "official",
        "manual_upload",
        "internal",
        None,
        {"seed": "stage-3.1", "original_filename": "DSH_OWNER_VOICE_GUIDE.pdf"},
    ),
    (
        "podcast-episodes-catalog",
        "Podcast Episodes Catalog (PDF)",
        "document",
        None,
        "official",
        "manual_upload",
        "internal",
        None,
        {"seed": "stage-3.1", "original_filename": "DSH_OWNER_PODCAST_EPISODES_CATALOG.pdf", "episodes": 125},
    ),
    (
        CANONICAL_PODCAST,
        "The Dr. Sarah Hensley Show (The Love Doc Podcast)",
        "podcast_show",
        # Spelled exactly as in DSH_OWNER_VOICE_GUIDE.pdf; possibly a typo of "love". Not guessed.
        "https://doctorsarahhensley.com/the-lov-doc-podcast/",
        "official",
        "transcript_import",
        "public",
        None,
        {"seed": "stage-3.1", "url_needs_verification": True, "url_origin": "DSH_OWNER_VOICE_GUIDE.pdf"},
    ),
    (
        "youtube-dr-sarah-hensley",
        "YouTube: @Dr.SarahHensley",
        "video_platform",
        "https://www.youtube.com/@Dr.SarahHensley",
        "official",
        "transcript_import",
        "public",
        None,
        {"seed": "stage-3.1", "url_scope": "channel"},
    ),
    (
        "podbay-love-doc-podcast",
        "Podbay: The Love Doc Podcast",
        "podcast_platform",
        "https://podbay.fm/p/the-love-doc-podcast",
        "third_party",
        "reference_only",
        "public",
        CANONICAL_PODCAST,
        {"seed": "stage-3.1", "url_scope": "show"},
    ),
    (
        "castbox-love-doc-podcast",
        "Castbox: The Love Doc Podcast",
        "podcast_platform",
        "https://castbox.fm/channel/6340800?country=us",
        "third_party",
        "reference_only",
        "public",
        CANONICAL_PODCAST,
        {"seed": "stage-3.1", "url_scope": "show"},
    ),
    (
        "captivate-love-doc-podcast",
        "Captivate (podcast host)",
        "podcast_platform",
        "https://player.captivate.fm/episode/78d5de05-d60e-4197-b6af-8e6c35ca424f",
        "distribution",
        "reference_only",
        "public",
        CANONICAL_PODCAST,
        {"seed": "stage-3.1", "url_scope": "episode", "needs_show_level_url": True},
    ),
    (
        "audible-love-doc-podcast",
        "Audible",
        "podcast_platform",
        # Tracking parameters removed from the supplied link.
        "https://www.audible.in/podcast/Understanding-Attachment-Theory-with-Dr-Sarah-Hensley/B0FQKYHDWJ",
        "third_party",
        "reference_only",
        "public",
        CANONICAL_PODCAST,
        {"seed": "stage-3.1", "url_scope": "episode", "needs_show_level_url": True, "tracking_removed": True},
    ),
    (
        "podcast-addict-dr-sarah-hensley-show",
        "Podcast Addict: The Dr. Sarah Hensley Show",
        "podcast_platform",
        "https://podcastaddict.com/the-dr-sarah-hensley-show/episode/228713982",
        "third_party",
        "reference_only",
        "public",
        CANONICAL_PODCAST,
        {"seed": "stage-3.1", "url_scope": "episode", "needs_show_level_url": True},
    ),
]

SOURCE_DESCRIPTIONS = {
    "doctorsarahhensley-website": "Official website. Crawling is not implemented in Stage 3.1.",
    "founder-voice-guide": "Owner-supplied guide: bio, credentials, journey, philosophy, team, podcast.",
    "podcast-episodes-catalog": "Owner-supplied archive of 125 published episodes with show notes.",
    CANONICAL_PODCAST: "Canonical show. Each episode is one document; platform URLs are references.",
    "youtube-dr-sarah-hensley": "Official YouTube channel. Transcription is not implemented in Stage 3.1.",
}


def upgrade() -> None:
    code, description = APPROVE_PERMISSION
    op.execute(
        sa.text(
            "INSERT INTO permissions (id, code, description) VALUES (gen_random_uuid(), :code, :description) "
            "ON CONFLICT (code) DO NOTHING"
        ).bindparams(code=code, description=description)
    )
    for role in APPROVE_ROLES:  # one statement per role, so "alembic upgrade --sql" can render it
        op.execute(
            sa.text(
                "INSERT INTO role_permissions (id, role_id, permission_id) "
                "SELECT gen_random_uuid(), r.id, p.id FROM roles r, permissions p "
                "WHERE r.name = :role AND p.code = :code "
                "ON CONFLICT (role_id, permission_id) DO NOTHING"
            ).bindparams(role=role, code=code)
        )

    for agent_code, registry_key, name, agent_description in AGENTS:
        op.execute(
            sa.text(
                "INSERT INTO knowledge_agents "
                "(id, agent_code, registry_key, name, description, is_active, max_sensitivity_level, metadata) "
                "VALUES (gen_random_uuid(), :agent_code, :registry_key, :name, :description, false, 'public', "
                "CAST(:metadata AS jsonb)) "
                "ON CONFLICT (agent_code) DO NOTHING"
            ).bindparams(
                agent_code=agent_code,
                registry_key=registry_key,
                name=name,
                description=agent_description,
                metadata=json.dumps({"seed": "stage-3.1", "access_rules": "pending owner approval"}),
            )
        )

    # The canonical podcast comes before the platforms that point at it (list order).
    for slug, name, source_type, base_url, trust, method, sensitivity, canonical, metadata in SOURCES:
        op.execute(
            sa.text(
                "INSERT INTO knowledge_sources (id, slug, name, source_type, description, base_url, trust_level, "
                "ingestion_method, status, sensitivity_level, canonical_source_id, metadata) "
                "VALUES (gen_random_uuid(), :slug, :name, :source_type, :description, :base_url, :trust, "
                ":method, 'pending_review', :sensitivity, "
                "(SELECT id FROM knowledge_sources WHERE slug = :canonical), CAST(:metadata AS jsonb)) "
                "ON CONFLICT (slug) DO NOTHING"
            ).bindparams(
                slug=slug,
                name=name,
                source_type=source_type,
                description=SOURCE_DESCRIPTIONS.get(slug, "Distribution platform of the canonical podcast."),
                base_url=base_url,
                trust=trust,
                method=method,
                sensitivity=sensitivity,
                canonical=canonical,
                metadata=json.dumps(metadata),
            )
        )


def downgrade() -> None:
    connection = op.get_bind()
    agent_codes = [agent[0] for agent in AGENTS]
    rules = connection.execute(
        sa.text(
            "SELECT count(*) FROM knowledge_agent_access a JOIN knowledge_agents g ON g.id = a.agent_id "
            "WHERE g.agent_code IN :codes"
        ).bindparams(sa.bindparam("codes", expanding=True), codes=agent_codes)
    ).scalar_one()
    if rules:
        # Deleting the agents would cascade to owner-configured access rules.
        raise RuntimeError(f"Refusing to downgrade: {rules} access rule(s) reference the seeded agents.")

    # Platforms first (they reference the canonical source). Sources that already have
    # documents, references or jobs cannot be deleted (FK RESTRICT): the downgrade then fails.
    for slug in [s[0] for s in SOURCES if s[7] is not None] + [s[0] for s in SOURCES if s[7] is None]:
        op.execute(sa.text("DELETE FROM knowledge_sources WHERE slug = :slug").bindparams(slug=slug))
    for agent_code in agent_codes:
        op.execute(
            sa.text("DELETE FROM knowledge_agents WHERE agent_code = :code").bindparams(code=agent_code)
        )
    op.execute(
        sa.text(
            "DELETE FROM role_permissions WHERE permission_id IN (SELECT id FROM permissions WHERE code = :code)"
        ).bindparams(code=APPROVE_PERMISSION[0])
    )
    op.execute(sa.text("DELETE FROM permissions WHERE code = :code").bindparams(code=APPROVE_PERMISSION[0]))
