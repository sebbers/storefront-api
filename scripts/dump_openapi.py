"""Write the OpenAPI schema to stdout, without starting a server. Used by `make gen-api`."""

import json

from app.main import app

print(json.dumps(app.openapi(), indent=2))
