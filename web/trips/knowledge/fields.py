"""A column for embeddings: pgvector's vector type on PostgreSQL, text elsewhere."""

import json

from django.db import models


class VectorField(models.Field):
    def db_type(self, connection):
        return "vector" if connection.vendor == "postgresql" else "text"

    def from_db_value(self, value, expression, connection):
        return None if value is None else json.loads(value)

    def get_prep_value(self, value):
        # pgvector reads and writes the same "[1,2,3]" text form as JSON.
        return None if value is None else json.dumps(value, separators=(",", ":"))
