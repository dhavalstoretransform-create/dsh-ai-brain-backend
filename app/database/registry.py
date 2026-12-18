"""Import every module's ORM models so ``Base.metadata`` is complete.

Alembic imports this file. When a module gains a ``models.py``, add one import
line here, e.g. ``from app.modules.authentication import models as _auth_models``.
"""

from app.database.base import Base

__all__ = ["Base"]
