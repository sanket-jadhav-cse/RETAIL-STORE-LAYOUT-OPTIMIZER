"""Read-only deployment preflight for the runtime-visible PostgreSQL schema."""

import sys

from app.config import engine
from app.schema_compat import check_schema

result = check_schema(engine)
print(result)
if not result["compatible"]:
    sys.exit(1)
