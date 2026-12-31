"""Import every model so Base.metadata is complete (Alembic, `alembic check`)."""

from callbacksurvey.core.db import Base
from callbacksurvey.modules.access import models as access_models
from callbacksurvey.modules.audit import models as audit_models
from callbacksurvey.modules.bff import models as bff_models
from callbacksurvey.modules.organisation import models as organisation_models

__all__ = ["Base", "access_models", "audit_models", "bff_models", "organisation_models"]
