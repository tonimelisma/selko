"""Selko's data layer: one SQLite file, written by one process.

Every read and write the services make goes through functions in this
package; nothing else opens the database. Storage, transactions and
migrations: docs/design/data-layer.md; tables: docs/design/database-schema.md.
"""

from selko.db.connection import Database, Tx
from selko.db.errors import DbError
from selko.db.migrate import MigrationError, migrate

__all__ = ["Database", "DbError", "MigrationError", "Tx", "migrate"]
