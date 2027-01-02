"""Import every model so Base.metadata is complete (Alembic, `alembic check`)."""

from callbacksurvey.core.db import Base
from callbacksurvey.modules.access import models as access_models
from callbacksurvey.modules.assignment import models as assignment_models
from callbacksurvey.modules.audit import models as audit_models
from callbacksurvey.modules.bff import models as bff_models
from callbacksurvey.modules.cases import models as cases_models
from callbacksurvey.modules.configuration import models as configuration_models
from callbacksurvey.modules.conversation import models as conversation_models
from callbacksurvey.modules.intake import models as intake_models
from callbacksurvey.modules.organisation import models as organisation_models
from callbacksurvey.modules.outbox import models as outbox_models
from callbacksurvey.modules.sources import models as sources_models

__all__ = [
    "Base",
    "access_models",
    "assignment_models",
    "audit_models",
    "bff_models",
    "cases_models",
    "configuration_models",
    "conversation_models",
    "intake_models",
    "organisation_models",
    "outbox_models",
    "sources_models",
]
