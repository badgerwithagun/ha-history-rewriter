"""A recorder database with Home Assistant 2026.12's tables, for the tests that read and write one."""

import sqlite3

SCHEMA = """
    create table state_attributes (
        attributes_id integer not null, hash bigint, shared_attrs text, primary key (attributes_id)
    );
    insert into state_attributes values (7, 1, '{}');
    create table states_meta (metadata_id integer not null, entity_id varchar(255), primary key (metadata_id));
    create table states (
        state_id integer not null, entity_id char(0), state varchar(255), attributes char(0), event_id smallint,
        last_changed char(0), last_changed_ts float, last_reported_ts float, last_updated char(0),
        last_updated_ts float, old_state_id integer, attributes_id integer, context_id char(0),
        context_user_id char(0), context_parent_id char(0), origin_idx smallint, context_id_bin blob,
        context_user_id_bin blob, context_parent_id_bin blob, metadata_id integer, primary key (state_id),
        foreign key(old_state_id) references states (state_id),
        foreign key(attributes_id) references state_attributes (attributes_id),
        foreign key(metadata_id) references states_meta (metadata_id)
    );
    create table statistics_meta (
        id integer not null, statistic_id varchar(255), source varchar(32), unit_of_measurement varchar(255),
        has_mean boolean, has_sum boolean, name varchar(255), mean_type integer not null default 0,
        unit_class varchar(255), primary key (id)
    );
    create table statistics_short_term (
        id integer not null, created datetime, start datetime, mean float, min float, max float,
        last_reset datetime, state float, sum float, metadata_id integer, created_ts float, start_ts float,
        last_reset_ts float, mean_weight float, primary key (id),
        foreign key(metadata_id) references statistics_meta (id) on delete cascade
    );
    create unique index ix_statistics_short_term_statistic_id_start_ts
        on statistics_short_term (metadata_id, start_ts);
    create table statistics (
        id integer not null, created datetime, start datetime, mean float, min float, max float,
        last_reset datetime, state float, sum float, metadata_id integer, created_ts float, start_ts float,
        last_reset_ts float, mean_weight float, primary key (id),
        foreign key(metadata_id) references statistics_meta (id) on delete cascade
    );
    create table statistics_runs (run_id integer not null, start datetime, primary key (run_id));
    create unique index ix_statistics_statistic_id_start_ts on statistics (metadata_id, start_ts);
"""


def make_recorder(path, states, rows, entity_ids=()):
    """states are (entity_id, time, state); rows are (statistic_id, start, mean, min, max, state, sum).

    Each state points at the one before it of the same entity, with attributes 7 and a context ID.
    """
    database = sqlite3.connect(path)
    database.executescript(SCHEMA)
    entity_ids = sorted({state[0] for state in states} | {row[0] for row in rows} | set(entity_ids))
    database.executemany("insert into states_meta values (?, ?)", enumerate(entity_ids, 1))
    database.executemany("insert into statistics_meta (id, statistic_id) values (?, ?)", enumerate(entity_ids, 1))
    last = {}
    for entity_id, time, state in states:
        cursor = database.execute(
            """insert into states (state, last_updated_ts, old_state_id, attributes_id, origin_idx, context_id_bin,
                                   metadata_id) values (?, ?, ?, 7, 0, ?, ?)""",
            (state, time, last.get(entity_id), bytes([len(last), 255]), entity_ids.index(entity_id) + 1),
        )
        last[entity_id] = cursor.lastrowid
    database.executemany(
        """insert into statistics_short_term (created_ts, metadata_id, start_ts, mean, min, max, state, sum)
           values (?, ?, ?, ?, ?, ?, ?, ?)""",
        [(start + 310, entity_ids.index(statistic_id) + 1, start, *values) for statistic_id, start, *values in rows],
    )
    database.commit()
    return path


def recorded(path):
    """Every state and 5-minute row, whole, in id order."""
    database = sqlite3.connect(path)
    database.row_factory = sqlite3.Row
    return (
        [dict(row) for row in database.execute("select * from states order by state_id")],
        [dict(row) for row in database.execute("select * from statistics_short_term order by id")],
    )


def clear_like_home_assistant(home_assistant, path):
    """Home Assistant's clear deletes the range's 5-minute rows too."""
    def clear(statistic_id, start, end):
        database = sqlite3.connect(path)
        database.execute(
            """delete from statistics_short_term where start_ts >= ? and start_ts < ?
               and metadata_id = (select id from statistics_meta where statistic_id = ?)""",
            (start, end, statistic_id),
        )
        database.commit()
    home_assistant.on_clear.append(clear)
