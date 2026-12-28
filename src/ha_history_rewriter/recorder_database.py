"""The command line's own connection to the recorder's SQLite database.

Home Assistant writes to the same database. A write here takes the database's write lock, so the recorder's own
commits wait for it, and can fail if it is held for long: each write is one short transaction.
"""

import sqlite3
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .recorder import RecorderError, RecorderTables, Table

IDS_PER_QUERY = 500


class RecorderDatabase(RecorderTables):
    def __init__(self, path: Path, timeout: float = 60):
        if not Path(path).is_file():
            raise RecorderError(f"No recorder database at {path}")
        self.connection = sqlite3.connect(path, timeout=timeout)
        self.connection.row_factory = sqlite3.Row

    def last_compile(self) -> datetime | None:
        [start] = self.connection.execute("select max(start) from statistics_runs").fetchone()
        return None if start is None else datetime.fromisoformat(start).replace(tzinfo=timezone.utc)

    @contextmanager
    def transaction(self):
        try:
            self.connection.execute("begin immediate")
            yield
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise

    def find_statistic(self, statistic_id: str) -> dict | None:
        row = self.connection.execute("select * from statistics_meta where statistic_id = ?", (statistic_id,)).fetchone()
        return dict(row) if row else None

    def find_entity(self, entity_id: str) -> int | None:
        row = self.connection.execute("select metadata_id from states_meta where entity_id = ?", (entity_id,)).fetchone()
        return row[0] if row else None

    def rows(
        self, table: Table, metadata_id: int, start: float | None = None, end: float | None = None,
        *, newest_first: bool = False, limit: int | None = None,
    ) -> list[dict]:
        at = table.time_column
        return [dict(row) for row in self.connection.execute(
            f"""select * from {table.name} where metadata_id = :metadata_id
                {f"and {at} >= :start" if start is not None else ""} {f"and {at} < :end" if end is not None else ""}
                order by {at} {"desc" if newest_first else ""} limit :limit""",
            {"metadata_id": metadata_id, "start": start, "end": end, "limit": -1 if limit is None else limit},
        )]

    def rows_by_id(self, table: Table, ids: Iterable[int]) -> dict[int, dict]:
        ids = list(ids)
        found = {}
        for first in range(0, len(ids), IDS_PER_QUERY):
            batch = ids[first:first + IDS_PER_QUERY]
            query = f"select * from {table.name} where {table.id_column} in ({', '.join('?' * len(batch))})"
            found |= {row[table.id_column]: dict(row) for row in self.connection.execute(query, batch)}
        return found

    def insert_rows(self, table: Table, rows: list[dict]):
        for row in rows:
            self.connection.execute(
                f"insert into {table.name} ({', '.join(row)}) values ({', '.join(':' + column for column in row)})", row
            )

    def update_rows(self, table: Table, rows: list[dict]):
        for row in rows:
            self.connection.execute(
                f"""update {table.name} set {', '.join(f"{column} = :{column}" for column in row)}
                    where {table.id_column} = :{table.id_column}""", row,
            )

    def delete_rows(self, table: Table, ids: Iterable[int]):
        self.connection.executemany(f"delete from {table.name} where {table.id_column} = ?", [(row_id,) for row_id in ids])

    def unlink_states(self, state_ids: Iterable[int]):
        self.connection.executemany(
            "update states set old_state_id = null where old_state_id = ?", [(state_id,) for state_id in state_ids]
        )

    def add_to_sums(self, table: Table, metadata_id: int, start: float, amount: float):
        self.connection.execute(
            f"update {table.name} set sum = sum + ? where metadata_id = ? and start_ts >= ?", (amount, metadata_id, start)
        )
