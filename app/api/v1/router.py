from fastapi import APIRouter

from app.api.v1.endpoints import (
    auth,
    health,
    knowledge_agents,
    knowledge_chunking,
    knowledge_crawling,
    knowledge_documents,
    knowledge_extraction,
    knowledge_indexing,
    knowledge_retrieval,
    knowledge_sources,
    users,
)

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(auth.router)
api_router.include_router(users.users_router)
api_router.include_router(users.roles_router)
api_router.include_router(knowledge_sources.router)
api_router.include_router(knowledge_documents.router)
api_router.include_router(knowledge_crawling.router)
api_router.include_router(knowledge_extraction.router)
api_router.include_router(knowledge_chunking.router)
api_router.include_router(knowledge_indexing.router)
api_router.include_router(knowledge_agents.router)
api_router.include_router(knowledge_retrieval.router)
