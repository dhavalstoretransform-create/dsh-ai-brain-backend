# Stage 3.1 – KMS Entity-Relationship Diagram

Column details and constraints: [KMS_DATABASE_DESIGN.md](KMS_DATABASE_DESIGN.md).

* Only keys and the most important columns are shown.
* Every KMS table also references `users` through actor columns (`created_by_id`, `approved_by_id`,
  `actor_id`, `granted_by_id`, …), all `ON DELETE SET NULL`. Those edges are drawn once, as
  `users ||--o{ ...`, to keep the diagram readable.

```mermaid
erDiagram
    users ||--o{ knowledge_audit_logs : "actor (SET NULL)"
    users ||--o{ knowledge_approvals : "actor (SET NULL)"

    knowledge_sources ||--o{ knowledge_sources : "canonical_source_id (RESTRICT)"
    knowledge_sources ||--o{ knowledge_documents : "source_id (RESTRICT)"
    knowledge_sources ||--o{ knowledge_source_references : "source_id (RESTRICT)"
    knowledge_sources ||--o{ knowledge_agent_access : "source_id (CASCADE)"
    knowledge_sources ||--o{ ingestion_jobs : "source_id (RESTRICT)"

    knowledge_documents ||--o{ knowledge_documents : "parent_document_id (RESTRICT)"
    knowledge_documents ||--o{ knowledge_document_versions : "document_id (RESTRICT)"
    knowledge_documents |o--o| knowledge_document_versions : "current_version_id, id (composite)"
    knowledge_documents ||--o{ knowledge_source_references : "document_id (RESTRICT)"
    knowledge_documents ||--o{ knowledge_agent_access : "document_id (CASCADE)"
    knowledge_documents ||--o{ knowledge_document_taxonomies : "document_id (CASCADE)"
    knowledge_documents ||--o{ ingestion_jobs : "document_id (RESTRICT)"

    knowledge_document_versions ||--o{ knowledge_chunks : "version_id, document_id (RESTRICT)"
    knowledge_document_versions ||--o{ knowledge_approvals : "version_id, document_id (RESTRICT)"
    knowledge_document_versions ||--o{ ingestion_jobs : "version_id, document_id (RESTRICT)"

    knowledge_agents ||--o{ knowledge_agent_access : "agent_id (CASCADE)"

    knowledge_taxonomies ||--o{ knowledge_taxonomies : "parent_id, taxonomy_type (RESTRICT)"
    knowledge_taxonomies ||--o{ knowledge_document_taxonomies : "taxonomy_id (CASCADE)"

    ingestion_jobs ||--o{ ingestion_job_events : "job_id (RESTRICT)"

    knowledge_sources {
        uuid id PK
        varchar slug UK
        varchar source_type
        varchar base_url UK "partial"
        varchar trust_level
        varchar ingestion_method
        varchar status
        varchar sensitivity_level
        uuid canonical_source_id FK
    }
    knowledge_documents {
        uuid id PK
        uuid source_id FK
        uuid parent_document_id FK
        uuid current_version_id FK
        varchar document_type
        varchar external_id "UK with source_id"
        varchar canonical_url UK "partial"
        varchar status
        varchar sensitivity_level
    }
    knowledge_document_versions {
        uuid id PK
        uuid document_id FK
        int version_number "UK with document_id"
        varchar content_hash "UK with document_id"
        varchar status "one active per document"
        varchar approval_status
        varchar storage_provider
        varchar storage_key
        timestamptz approved_at
        timestamptz activated_at
    }
    knowledge_chunks {
        uuid id PK
        uuid document_id FK
        uuid version_id FK
        int chunk_index "UK with version_id"
        text content
        varchar indexing_status
        uuid qdrant_point_id UK
    }
    knowledge_approvals {
        uuid id PK
        uuid version_id FK
        uuid document_id FK
        varchar status
        uuid actor_id FK
        text comment
        timestamptz created_at "append-only"
    }
    knowledge_agents {
        uuid id PK
        varchar agent_code UK
        varchar registry_key UK
        bool is_active
        varchar max_sensitivity_level
    }
    knowledge_agent_access {
        uuid id PK
        uuid agent_id FK
        uuid source_id FK "xor document_id"
        uuid document_id FK
        varchar access_level
        bool is_allowed "generated"
        timestamptz expires_at
    }
    knowledge_source_references {
        uuid id PK
        uuid source_id FK
        uuid document_id FK
        varchar reference_url UK
        varchar platform
        varchar external_id "UK with source_id"
        bool is_canonical "one per document"
    }
    knowledge_taxonomies {
        uuid id PK
        varchar taxonomy_type "UK with slug"
        varchar slug
        uuid parent_id FK
    }
    knowledge_document_taxonomies {
        uuid document_id PK
        uuid taxonomy_id PK
        varchar assignment_method
        numeric confidence
    }
    ingestion_jobs {
        uuid id PK
        varchar job_type
        varchar status
        uuid source_id FK
        uuid document_id FK
        uuid version_id FK
        smallint retry_count
        smallint max_retries
    }
    ingestion_job_events {
        uuid id PK
        uuid job_id FK
        varchar event_type
        varchar from_status
        varchar to_status
        timestamptz created_at "append-only"
    }
    knowledge_audit_logs {
        uuid id PK
        uuid actor_id FK
        varchar action
        varchar entity_type
        uuid entity_id
        jsonb old_values
        jsonb new_values
        varchar ip_address
        timestamptz created_at "append-only"
    }
```

## Episode across platforms (example)

```
knowledge_sources: dr-sarah-hensley-show (podcast_show)
   ▲ canonical_source_id            ▲ canonical_source_id
podbay-love-doc-podcast        castbox-love-doc-podcast   ... (platform sources)

knowledge_documents: "Is Your Inner Critic Keeping You Stuck? | E17"
   source = dr-sarah-hensley-show, external_id = (convention to be confirmed)
      ├── knowledge_source_references: podbay  episode URL   (source = podbay-…)
      ├── knowledge_source_references: castbox episode URL   (source = castbox-…)
      └── knowledge_source_references: YouTube video URL     (source = youtube-…), is_canonical = true
```
