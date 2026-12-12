"""Stand-ins for the database drivers: a connection that answers one query with given rows."""

from types import SimpleNamespace

SECRET = "R0-s3cret-pw"
HOST, USER = "db.internal.example", "fione_ro"


def connections(**overrides) -> dict:
    """``FIONE_DATABASE_CONNECTIONS`` as a dict: one connection of each kind."""
    base = {"host": HOST, "database": "sales", "user": USER, "password": SECRET}
    return {
        "sales": {"kind": "postgresql", **base, **overrides},
        "shop": {"kind": "mysql", **base, **overrides},
    }


class FakePg:
    """``pg8000.native.Connection``; ``columns`` are (name, type OID)."""

    def __init__(self, columns=(), rows=(), *, fail_connect=None, fail_query=None):
        self.columns = [{"name": name, "type_oid": oid} for name, oid in columns]
        self.rows = [list(row) for row in rows]
        self.fail_connect, self.fail_query = fail_connect, fail_query
        self.sent: list[str] = []
        self.arguments: dict = {}
        self.closed = False
        self._usock = SimpleNamespace(settimeout=lambda seconds: None)
        self.message_types = {b"D": lambda data, context: None}

    def __call__(self, user, **arguments):
        self.arguments = {"user": user, **arguments}
        if self.fail_connect:
            raise self.fail_connect
        return self

    def run(self, sql):
        self.sent.append(sql)

    def execute_unnamed(self, sql):
        self.sent.append(sql)
        if sql.startswith("DECLARE"):
            if self.fail_query:
                raise self.fail_query
            return None
        n = int(sql.split()[2])
        batch, self.rows = self.rows[:n], self.rows[n:]
        for row in batch:
            self.message_types[b"D"](repr(row).encode(), None)
        return SimpleNamespace(columns=self.columns, rows=batch)

    def close(self):
        self.closed = True


class FakeMy:
    """``pymysql.connect``; ``columns`` are (name, field type, field flags)."""

    def __init__(self, columns=(), rows=(), *, version="8.4.0", fail_query=None):
        self.columns, self.rows = list(columns), [tuple(row) for row in rows]
        self.version, self.fail_query = version, fail_query
        self.sent: list[str] = []
        self.arguments: dict = {}
        self.closed = False
        self.description = None
        self._result = None
        self.connection = self
        self.shut = False
        self._sock = SimpleNamespace(shutdown=lambda how: setattr(self, "shut", True))

    def __call__(self, **arguments):
        self.arguments = arguments
        return self

    def cursor(self, kind=None):
        return self

    def thread_id(self):
        return 7

    def get_server_info(self):
        return self.version

    def execute(self, sql):
        self.sent.append(sql)
        if sql.startswith(("SET ", "START ", "KILL ")):
            return
        if self.fail_query:
            raise self.fail_query
        self.description = [(name, kind) for name, kind, _ in self.columns]
        fields = [SimpleNamespace(flags=flags) for _, _, flags in self.columns]
        self._result = SimpleNamespace(fields=fields, unbuffered_active=True)

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def close(self):
        self.closed = True
