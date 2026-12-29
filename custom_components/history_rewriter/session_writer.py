"""The integration's writer: the recorder's own session and tables, with everything a run writes in one transaction."""

from collections.abc import Callable, Iterable
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone

from homeassistant.components.recorder.db_schema import (
    StateAttributes, States, StatesMeta, Statistics, StatisticsMeta, StatisticsRuns, StatisticsShortTerm,
)
from homeassistant.components.recorder.statistics import STATISTIC_UNIT_TO_UNIT_CONVERTER
from homeassistant.const import __version__
from homeassistant.util.collection import chunked_or_all
from sqlalchemy import bindparam, delete, func, insert, select, update
from sqlalchemy.orm import Session

from .ha_history_rewriter.backup import UnsupportedStatisticError
from .ha_history_rewriter.reader import UnknownStatisticError
from .ha_history_rewriter.recorder import (
    FIVE_MINUTE_ROWS, HOURLY_ROWS, RecorderTables, Snapshot, Table, first_whole_hour,
)

MODELS = {
    model.__tablename__: model.__table__
    for model in (States, StateAttributes, Statistics, StatisticsShortTerm)
}
ROW_COLUMNS = ("mean", "mean_weight", "min", "max", "state", "sum")
IDS_PER_QUERY = 500


class SessionTables(RecorderTables):
    def __init__(self, session: Session):
        self._session = session

    def last_compile(self) -> datetime | None:
        start = self._session.scalar(select(func.max(StatisticsRuns.start)))
        return None if start is None else start.replace(tzinfo=timezone.utc)

    def transaction(self):
        """Part of the session's, which RecorderSessions commits."""
        return nullcontext()

    def find_statistic(self, statistic_id: str) -> dict | None:
        table = StatisticsMeta.__table__
        row = self._session.execute(select(table).where(table.c.statistic_id == statistic_id)).mappings().first()
        return dict(row) if row else None

    def find_entity(self, entity_id: str) -> int | None:
        return self._session.scalar(select(StatesMeta.metadata_id).where(StatesMeta.entity_id == entity_id))

    def rows(
        self, table: Table, metadata_id: int, start: float | None = None, end: float | None = None,
        *, newest_first: bool = False, limit: int | None = None,
    ) -> list[dict]:
        model = MODELS[table.name]
        at = model.c[table.time_column]
        query = select(model).where(model.c.metadata_id == metadata_id)
        if start is not None:
            query = query.where(at >= start)
        if end is not None:
            query = query.where(at < end)
        query = query.order_by(at.desc() if newest_first else at).limit(limit)
        return [dict(row) for row in self._session.execute(query).mappings()]

    def rows_by_id(self, table: Table, ids: Iterable[int]) -> dict[int, dict]:
        model = MODELS[table.name]
        row_id = model.c[table.id_column]
        return {
            row[table.id_column]: dict(row)
            for chunk in chunked_or_all(list(ids), IDS_PER_QUERY)
            for row in self._session.execute(select(model).where(row_id.in_(chunk))).mappings()
        }

    def insert_rows(self, table: Table, rows: list[dict]):
        model = MODELS[table.name]
        with_id = [row for row in rows if row.get(table.id_column) is not None]
        without_id = [row for row in rows if row.get(table.id_column) is None]
        # A backup can hold columns that only older versions of Home Assistant had
        for group, columns in (
            (with_id, model.c.keys()), (without_id, [name for name in model.c.keys() if name != table.id_column])
        ):
            if group:
                self._session.execute(insert(model), [{name: row.get(name) for name in columns} for row in group])

    def update_rows(self, table: Table, rows: list[dict]):
        model = MODELS[table.name]
        if rows:
            columns = [name for name in model.c.keys() if name != table.id_column]
            self._session.connection().execute(
                update(model).where(model.c[table.id_column] == bindparam("row_id")).values(
                    {name: bindparam(f"new_{name}") for name in columns}
                ),
                [{"row_id": row[table.id_column]} | {f"new_{name}": row.get(name) for name in columns} for row in rows],
            )

    def delete_rows(self, table: Table, ids: Iterable[int]):
        model = MODELS[table.name]
        if parameters := [{"row_id": row_id} for row_id in ids]:
            self._session.connection().execute(
                delete(model).where(model.c[table.id_column] == bindparam("row_id")), parameters
            )

    def unlink_states(self, state_ids: Iterable[int]):
        states = MODELS[States.__tablename__]
        if parameters := [{"row_id": state_id} for state_id in state_ids]:
            self._session.connection().execute(
                update(states).where(states.c.old_state_id == bindparam("row_id")).values(old_state_id=None), parameters
            )

    def add_to_sums(self, table: Table, metadata_id: int, start: float, amount: float):
        model = MODELS[table.name]
        self._session.execute(
            update(model).where(model.c.metadata_id == metadata_id, model.c.start_ts >= start)
            .values(sum=model.c.sum + amount)
        )


class SessionWriter:
    """A HistoryWriter. written_metadata_ids gathers the recorder's IDs of the statistics it has written.

    statistics_deleted is whether it has deleted any, which the recorder's cache of their metadata still holds.
    Outside SQLite it leaves recorded states and the 5-minute rows it can't back up as they are: tables is None.
    """

    ha_version = __version__
    adds_and_deletes_statistics = True

    def __init__(self, session: Session):
        self._session = session
        self._tables = SessionTables(session)
        self.tables = self._tables if _is_sqlite(session) else None
        self.written_metadata_ids: set[int] = set()
        self.statistics_deleted = False

    def get_statistics_metadata(self, statistic_id: str) -> dict:
        row = self._tables.find_statistic(statistic_id)
        if row is None:
            raise UnknownStatisticError(f"No statistics found for {statistic_id}")
        return {
            "statistic_id": statistic_id,
            "source": row["source"],
            "name": row["name"],
            "statistics_unit_of_measurement": row["unit_of_measurement"],
            "unit_class": row["unit_class"],
            "mean_type": row["mean_type"],
            "has_sum": bool(row["has_sum"]),
        }

    def statistics_during_period(
        self, statistic_id: str, start: datetime, end: datetime, units: dict[str, str] | None = None
    ) -> list[dict]:
        """Always in the statistic's own unit."""
        metadata_id = self._tables.statistic_metadata_id(statistic_id)
        return [
            {column: row[column] for column in ROW_COLUMNS}
            | {"start": row["start_ts"] * 1000,
               "last_reset": None if row["last_reset_ts"] is None else row["last_reset_ts"] * 1000}
            for row in self._tables.rows(HOURLY_ROWS, metadata_id, start.timestamp(), end.timestamp())
        ]

    def refusal(self, statistic_id: str) -> None:
        return None

    def require_writable(self, metadata: dict):
        """Only as the statistic is now: a backup's unit and kind aren't written."""
        current = self.get_statistics_metadata(metadata["statistic_id"])
        for name, now, backed_up in (
            ("unit", current["statistics_unit_of_measurement"], metadata["unit_of_measurement"]),
            ("mean_type", current["mean_type"], metadata["mean_type"]),
            ("has_sum", current["has_sum"], metadata["has_sum"]),
        ):
            if now != backed_up:
                raise UnsupportedStatisticError(
                    f"{metadata['statistic_id']} has a {name} of {now} now, and the backup has {backed_up}: "
                    "its values can't be put back as they are"
                )

    def replace_period(
        self, metadata: dict, start: datetime, end: datetime, rows: list[dict], recent: Snapshot | None = None
    ) -> float | None:
        metadata_id = self._written(metadata)
        for table in (HOURLY_ROWS, FIVE_MINUTE_ROWS) if self.tables else (HOURLY_ROWS,):
            old_rows = self._tables.rows(table, metadata_id, first_whole_hour(start).timestamp(), end.timestamp())
            self._tables.delete_rows(table, [row["id"] for row in old_rows])
        self.write_hours(metadata, rows)
        return None if recent is None else self.tables.replace(recent, hours_from=end)

    def write_hours(self, metadata: dict, rows: list[dict]):
        metadata_id = self._written(metadata)
        if not rows:
            return
        starts = [_timestamp(row["start"]) for row in rows]
        existing = {
            row["start_ts"]: row for row in self._tables.rows(HOURLY_ROWS, metadata_id, min(starts), max(starts) + 1)
        }
        new_rows = [
            {column: row.get(column) for column in ROW_COLUMNS}
            | {"metadata_id": metadata_id, "start_ts": start, "last_reset_ts": _timestamp(row.get("last_reset"))}
            for start, row in zip(starts, rows)
        ]
        self._tables.update_rows(
            HOURLY_ROWS, [existing[row["start_ts"]] | row for row in new_rows if row["start_ts"] in existing]
        )
        created = datetime.now().timestamp()
        self._tables.insert_rows(
            HOURLY_ROWS, [row | {"created_ts": created} for row in new_rows if row["start_ts"] not in existing]
        )

    def shift_sums(self, metadata: dict, start: datetime, adjustment: float):
        metadata_id = self._written(metadata)
        # On any database, as the recorder carries a total on from its latest 5-minute row
        for table in (HOURLY_ROWS, FIVE_MINUTE_ROWS):
            self._tables.add_to_sums(table, metadata_id, start.timestamp(), adjustment)

    def stored_name(self, metadata: dict) -> str | None:
        """Names aren't written."""
        return metadata["name"]

    def add_statistic(self, metadata: dict, metadata_id: int | None = None) -> int:
        """A backup from before backups held unit_class gets the one Home Assistant gives its unit."""
        table = StatisticsMeta.__table__
        if metadata_id is not None and (
            other := self._session.scalar(select(table.c.statistic_id).where(table.c.id == metadata_id))
        ):
            raise UnsupportedStatisticError(
                f"{metadata['statistic_id']} can't be added back under its ID, {metadata_id}: {other} has it"
            )
        if "unit_class" in metadata:
            unit_class = metadata["unit_class"]
        else:
            converter = STATISTIC_UNIT_TO_UNIT_CONVERTER.get(metadata["unit_of_measurement"])
            unit_class = converter.UNIT_CLASS if converter else None
        values = {
            "statistic_id": metadata["statistic_id"],
            "source": metadata["source"],
            "name": metadata["name"],
            "unit_of_measurement": metadata["unit_of_measurement"],
            "unit_class": unit_class,
            "mean_type": metadata["mean_type"],
            # Home Assistant 2026 leaves the column it replaced with mean_type null
            "has_mean": None,
            "has_sum": metadata["has_sum"],
        } | ({} if metadata_id is None else {"id": metadata_id})
        result = self._session.execute(insert(table).values(values))
        return metadata_id if metadata_id is not None else result.inserted_primary_key[0]

    def holds_rows(self, statistic_id: str) -> bool:
        metadata_id = self._statistic_id_row(statistic_id)
        models = (MODELS[rows.name] for rows in (HOURLY_ROWS, FIVE_MINUTE_ROWS))
        return metadata_id is not None and any(
            self._session.scalar(select(model.c.id).where(model.c.metadata_id == metadata_id).limit(1)) is not None
            for model in models
        )

    def delete_statistic(self, statistic_id: str):
        table = StatisticsMeta.__table__
        metadata_id = self._statistic_id_row(statistic_id)
        for rows in (HOURLY_ROWS, FIVE_MINUTE_ROWS):
            model = MODELS[rows.name]
            self._session.execute(delete(model).where(model.c.metadata_id == metadata_id))
        self._session.execute(delete(table).where(table.c.id == metadata_id))
        self.written_metadata_ids.add(metadata_id)
        self.statistics_deleted = True

    def _statistic_id_row(self, statistic_id: str) -> int | None:
        """Its ID in statistics_meta, read through the session: tables may not be there."""
        table = StatisticsMeta.__table__
        return self._session.scalar(select(table.c.id).where(table.c.statistic_id == statistic_id))

    def entity_of_states(self, metadata_id: int) -> str | None:
        """The entity whose recorded states have metadata_id."""
        return self._session.scalar(select(StatesMeta.entity_id).where(StatesMeta.metadata_id == metadata_id))

    def statistic_with_id(self, metadata_id: int) -> str | None:
        table = StatisticsMeta.__table__
        return self._session.scalar(select(table.c.statistic_id).where(table.c.id == metadata_id))

    def _written(self, metadata: dict) -> int:
        self.require_writable(metadata)
        metadata_id = self._tables.statistic_metadata_id(metadata["statistic_id"])
        self.written_metadata_ids.add(metadata_id)
        return metadata_id


class RecorderSessions:
    """Gives writers on the thread's own session, which the recorder's code uses too.

    written_metadata_ids gathers the recorder's IDs of the statistics written and committed, and statistics_deleted
    whether any were deleted.
    """

    def __init__(self, get_session: Callable[[], Session]):
        self._get_session = get_session
        self.written_metadata_ids: set[int] = set()
        self.statistics_deleted = False

    @contextmanager
    def read(self):
        with self._session() as session:
            if _is_sqlite(session):
                session.connection().exec_driver_sql("begin")
            yield SessionWriter(session)

    @contextmanager
    def write(self):
        """Commits at the end of its with block, or changes nothing if that fails.

        Only on the recorder's own thread, where it can't compile or record meanwhile.
        """
        with self._session() as session, _synced(session) if _is_sqlite(session) else nullcontext():
            writer = SessionWriter(session)
            yield writer
            session.commit()
        self.written_metadata_ids |= writer.written_metadata_ids
        self.statistics_deleted = self.statistics_deleted or writer.statistics_deleted

    @contextmanager
    def _session(self):
        session = self._get_session()
        try:
            yield session
        finally:
            session.rollback()
            session.close()


def _is_sqlite(session: Session) -> bool:
    return session.get_bind().dialect.name == "sqlite"


@contextmanager
def _synced(session: Session):
    """The log says a run was committed, so the commit must survive a power cut."""
    connection = session.connection()
    synchronous = connection.exec_driver_sql("pragma synchronous").scalar()
    try:
        connection.exec_driver_sql("pragma synchronous = full")
        connection.exec_driver_sql("begin immediate")
        yield
    finally:
        session.rollback()
        session.connection().exec_driver_sql(f"pragma synchronous = {synchronous}")


def _timestamp(text: str | None) -> float | None:
    return None if text is None else datetime.fromisoformat(text).timestamp()
