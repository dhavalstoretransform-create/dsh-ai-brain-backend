"""Business modules. Each module owns its router, service, repository, schemas and models.

Dependency direction: api -> modules -> (database, integrations, core). Modules never import from app.api,
and talk to each other only through service functions, never through another module's repository.
"""
