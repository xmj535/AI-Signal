"""Read the active configuration at the boundary of each network stage."""
import sqlite3
from contextlib import closing
from pathlib import Path

from .collection_settings import enabled_sources, identity
from .credentials import CredentialStore
from .storage import initialize, recent_github


class RuntimeSettings:
    def __init__(self, db_path):
        self.path = Path(db_path).resolve()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            initialize(db)

    def credential(self, service):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            return CredentialStore(self.path, identity(db), service)

    def collection(self):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            sources = enabled_sources(db)
            store = CredentialStore(self.path, identity(db), "github")
            return sources, store.read().value

    def github_history(self, day):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            return recent_github(db, day)
