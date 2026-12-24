"""Import every module's ORM models so ``Base.metadata`` is complete.

Alembic and the worker entry points (app/workers) import this file: a worker process does not
load the API routers, so without it foreign keys to other modules' tables cannot resolve.
When a module gains a ``models.py``, add one import line here.
"""

from app.database.base import Base
from app.modules.audit import models as _audit_models  # noqa: F401
from app.modules.authentication import models as _authentication_models  # noqa: F401
from app.modules.chunking import models as _chunking_models  # noqa: F401
from app.modules.crawling import models as _crawling_models  # noqa: F401
from app.modules.embeddings import models as _embeddings_models  # noqa: F401
from app.modules.extraction import models as _extraction_models  # noqa: F401
from app.modules.indexing import models as _indexing_models  # noqa: F401
from app.modules.ingestion import models as _ingestion_models  # noqa: F401
from app.modules.knowledge import models as _knowledge_models  # noqa: F401
from app.modules.retrieval import models as _retrieval_models  # noqa: F401
from app.modules.users import models as _users_models  # noqa: F401

__all__ = ["Base"]
