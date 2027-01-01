# ha-history-rewriter

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=badgerwithagun&repository=ha-history-rewriter&category=integration)

Have you ever fixed a bug in a Home Assistant template sensor, or changed the formula behind one, then had to resign yourself to waiting for weeks to see if the new definition works, and to get used to the old history being wrong? No longer!

https://github.com/user-attachments/assets/d3aaea8e-fc24-46b2-a388-67f94443ff83

ha-history-rewriter comes in two parts:

* A Python CLI which allows you to backtest your new template against old data to confirm that it does what it's supposed to do, to rewrite your history to look as if the new definition had always been active, and to update history to reflect other changes, such as moving the history from one sensor to another.
* A Home Assistant integration which allows you to do all this from the comfort of the Home Assistant UI.

# Table of contents

- [Getting Started](#getting-started)
  - [Prerequisites](#prerequisites)
  - [Quickstart](#quickstart)
  - [Staying safe](#staying-safe)
- [Common behaviours](#common-behaviours)
  - [Input & output](#input--output)
  - [Settings](#settings)
  - [The recorder's database](#the-recorders-database)
  - [External databases](#external-databases)
- [Operations supported](#operations-supported)
  - [Export and restore](#export-and-restore)
  - [Backtest](#backtest)
  - [Rewrite](#rewrite)
  - [Remap](#remap)
  - [Undo](#undo)
- [CLI reference](#cli-reference)
  - [Common to every command](#common-to-every-command)
  - [ha-history-rewriter export](#ha-history-rewriter-export)
  - [ha-history-rewriter restore](#ha-history-rewriter-restore)
  - [ha-history-rewriter backtest](#ha-history-rewriter-backtest)
  - [ha-history-rewriter rewrite](#ha-history-rewriter-rewrite)
  - [ha-history-rewriter remap](#ha-history-rewriter-remap)
  - [ha-history-rewriter undo](#ha-history-rewriter-undo)
- [Home Assistant Integration](#home-assistant-integration)
  - [Fix a sensor from the sidebar](#fix-a-sensor-from-the-sidebar)
  - [Remap and restore from the sidebar](#remap-and-restore-from-the-sidebar)
  - [Backtest from Home Assistant](#backtest-from-home-assistant)
  - [Rewrite from Home Assistant](#rewrite-from-home-assistant)
  - [Remap from Home Assistant](#remap-from-home-assistant)
  - [Undo, export and restore from Home Assistant](#undo-export-and-restore-from-home-assistant)

# Getting Started

## Prerequisites

These are for the CLI. The integration needs only Home Assistant 2026.12 or later (see [Home Assistant Integration](#home-assistant-integration)).

- Home Assistant 2026.12 or later. Older versions can't clear part of a statistic, so the tool refuses to write to them.
- [Spook](https://spook.boo/), for its `recorder.import_statistics` action. Home Assistant has no action of its own to write statistics.
- A long-lived access token, from your Home Assistant profile's Security tab.
- For `--recorder-db`: the recorder's database file, `home-assistant_v2.db`. Run the tool where Home Assistant's config folder is mounted, such as a terminal add-on on Home Assistant OS. Only SQLite works: see [External databases](#external-databases).
- Python 3.12 or later. `backtest` and `rewrite` render templates with Home Assistant's own engine, pinned to the version the tests run on, which needs Python 3.14.

## Quickstart

Install the CLI, and tell it where Home Assistant is:

```bash
git clone https://github.com/badgerwithagun/ha-history-rewriter
cd ha-history-rewriter
pip install -e '.[backtest]'    # export, restore, remap and undo need only: pip install -e .
export HA_URL=ws://homeassistant.local:8123/api/websocket
export HA_TOKEN=<long-lived access token>
```

Then try it on one of your own template sensors. None of these commands changes anything in Home Assistant.

```bash
# Save a copy of the sensor's history
ha-history-rewriter export --sensor sensor.my_sensor > my_sensor.json

# Replay the sensor as it's defined now, and chart the result against its history
ha-history-rewriter backtest --sensor sensor.my_sensor --format html > my_sensor.html

# Do the same with a changed definition, before you save it in Home Assistant
ha-history-rewriter backtest --template my_new_sensor.yaml --compare-with sensor.my_sensor --format html > my_new_sensor.html

# See what a rewrite would do: without --write, it's a dry run
ha-history-rewriter rewrite --sensor sensor.my_sensor --format html > my_rewrite.html
```

Open the HTML files in a browser to compare old with new. `--sensor` alone reads the sensor's definition from Home Assistant's config folder, `/config` by default. If yours is elsewhere, set `HA_CONFIG_DIR`. If you can't reach it from where you run the CLI, use `--template`, which holds the sensor's YAML as under `template:` in `configuration.yaml`.

## Staying safe

- `rewrite` and `remap` change nothing unless given `--write`. Without it they report what they would write.
- `--write` needs `--backup FILE` and `--log-file FILE`. It refuses a `--backup` file that already exists.
- Before writing a statistic, its rows for the period are written to the `--backup` file, one line per statistic. With `--recorder-db`, the line holds the period's 5-minute rows and recorded states too. A run refused before anything was backed up leaves no backup file.
- Each write is logged to `--log-file`, one JSON line per step. `undo` needs that log and the backup file. Use one log file for every run, kept somewhere lasting.
- Try a round trip before real use: `export`, `restore` the same file, `export` again. The two backups should match apart from `exported_at` and `metadata.name`, because Spook replaces a null name with the statistic ID.
- A write to the recorder's database takes its write lock. Home Assistant's own writes wait for it, and can fail if it is held for long. Each write is one short transaction, and the output says how long it held the lock.

# Common behaviours

## Input & output

The commands work like other command line tools, so their output can be piped and redirected.

- **Standard output** carries the result: `export`'s backup, the report of `backtest` and `rewrite`, and the counts of `remap`.
- **Standard error** carries messages and warnings: what was written, what a dry run would write, what was refused.
- **Standard input** is read for a file argument given as `-`. `restore` and `undo` read it when given no file.
- **Files** are written only where an option names one. Nothing is written to the folder you run in.

Times are ISO-8601, in UTC unless they carry an offset. A period's end is exclusive.

## Settings

A settings file holds entities at states. It's YAML of `entity_id: state`, held for the whole period, or a list of such sections, each with an optional `from` and `until`. Those are ISO-8601 on the hour in UTC, and `until` is exclusive. Any other key must be an entity ID.

```yaml
- until: 2026-06-01T12:00
  input_boolean.use_correction: true
- from: 2026-06-01T12:00
  input_boolean.use_correction: false
```

- Settings change at the boundary hour within one replay, so `this` and sums carry straight across.
- Later sections and files override earlier ones for the hours they cover. `--set` overrides them all.
- An entity's settings must cover the whole period. One set for only some hours is refused, rather than falling back to its statistics or state for the rest.
- The summary and report list the hours at which a setting changed.

## The recorder's database

Home Assistant keeps a sensor's history in three places. Only the hourly statistics are kept for good.

| Kept by Home Assistant | For how long | Shown in | Changed by this tool |
|---|---|---|---|
| Hourly statistics: mean, min and max, or state and sum for a total | for good | statistics graphs, the Energy dashboard, history older than the states | `restore`, `rewrite`, `remap`, `undo` |
| 5-minute statistics | 10 days by default | statistics graphs of recent days | every command that writes, with `--recorder-db`; without it, `rewrite` and `restore` leave the period's empty |
| Recorded states | 10 days by default | history graphs, the logbook | every command that writes, with `--recorder-db` |

Home Assistant has an API for writing hourly statistics. It has none for 5-minute statistics or recorded states. For those, `--recorder-db PATH` takes the recorder's SQLite database, `home-assistant_v2.db`, and reads and writes it directly.

`--recorder-db` works the same way in every command that writes:

| Command | What it does with the 5-minute rows and recorded states |
|---|---|
| `export` | Saves the period's, whole, in the backup's `recorder` |
| `restore` | Puts them back, so the period holds exactly what was saved; refuses a backup exported without them |
| `rewrite` | Makes the hours replayed from states, and in a run to now the minutes since, hold the replay's |
| `remap` | Converts them through the table |
| `undo` | Puts back what the run replaced |

- **Rewrite's rows:** one 5-minute row for each 5 minutes the replay has a number for, compiled as the recorder compiles one. Rows are added where there were none, so a sensor created after the period gets its recent history too. Each hour's last row meets its hourly row. Utility meters' and energy costs' 5-minute rows stay empty.
- **Rewrite's states:** one state at each change of the replay's value, with the attributes of the entity's latest state, or `unavailable` where the replay has no number. They replace the states the entity had in those hours. An entity the recorder has never recorded a state for gets none.
- **Last state:** Home Assistant links an entity's next state to its latest one by ID, so the last state written takes the ID of the latest one it replaces. If a run or a restore leaves the period without states, the latest one stays, at the value from before the period.
- **Waiting for the clear:** Home Assistant carries out a clear after it has answered. Before writing, the tool waits until the cleared rows are gone from the database, for up to 60 seconds.

## External databases

If you have moved the recorder to MariaDB, MySQL or PostgreSQL, both the command line and the integration still work, but change only hourly statistics. Those are the ones kept for good. Recorded states and 5-minute statistics are kept for 10 days by default, so history graphs of recent days show the old values until those are gone.

| | Command line | Integration |
|---|---|---|
| Finds out by itself | yes, and says so on standard error | yes, and warns in Home Assistant's log at startup and on the sidebar page |
| Recorded states | left as they are | left as they are |
| 5-minute statistics | `rewrite` and `restore` leave the period's empty | left as they are |
| Later totals | shifted, in hourly and 5-minute statistics | the same |
| A rewrite or remap without an end | ends at the last whole hour that ended at least 15 minutes ago | the same |
| Backups | hold hourly statistics alone | the same |

- **Command line:** don't give `--recorder-db`. A `home-assistant_v2.db` left in the config folder from before the move is ignored.
- **Backups made on SQLite:** `restore` in the integration puts back their hourly statistics, and adds a statistic that isn't in the external database. It can't check whether such a backup was moved from another sensor, so a typo in an edited entity ID adds a new statistic. It can't `undo` a run made on SQLite, or restore a backup of recorded states alone.

Changing recorded states and 5-minute statistics there too shouldn't be hard, at least in the integration. I don't have an external database, so I can't test it on a real system, and I'm leaving it to someone who does. If that's you, a pull request is welcome: [CONTRIBUTING.md](CONTRIBUTING.md#help-wanted-full-support-for-external-databases) says where to start.

# Operations supported

| Command | What it does | Writes to Home Assistant |
|---|---|---|
| `export` | Writes a backup of a statistic's hourly rows to standard output | no |
| `restore` | Puts backups back | yes |
| `backtest` | Replays a template sensor over a past period, from its inputs' history, and compares old with new as a JSON summary, a CSV or an HTML chart | no |
| `rewrite` | Runs a backtest, then replaces the sensor's history with the replay | with `--write` |
| `remap` | Converts a sensor's stored history through a table of old values and new ones | with `--write` |
| `undo` | Puts back what a `rewrite` or `remap` replaced, from its backups | yes |

## Export and restore

```bash
ha-history-rewriter export --sensor sensor.my_sensor > my_sensor.json
ha-history-rewriter export --sensor sensor.my_sensor --start 2026-11-27 --end 2026-12-09 > my_sensor.json
ha-history-rewriter restore my_sensor.json
cat my_sensor.json other_sensor.json | ha-history-rewriter restore
```

A backup is one line of JSON per statistic: `{statistic_id, exported_at, ha_version, metadata, period_start, period_end, rows}`, and `recorder` with `--recorder-db`. Its `metadata` and `rows` are in the shape Spook's import action takes. Backups joined with `cat` make one backup file.

`restore` restores each backup in the file in turn. It clears the backup's period with `recorder/clear_statistics`, then imports the backup's rows. Hours the backup has no row for end up empty. Clearing also empties the period's 5-minute statistics, and the import can't write them, so recent statistics graphs show a gap. With `--log-file`, it appends a line to the log.

`export` saves the whole history by default, from the statistic's first hour to now. With the recorder's database, which it finds in `--config-dir` by default, it also saves the period's 5-minute rows and recorded states. `restore --recorder-db` puts them back.

An entity with recorded states and no statistics, such as a binary sensor, can be exported with the recorder's database and `--start`. Its backup holds its recorded states alone: `metadata` is null and `rows` is empty. `restore` needs `--recorder-db` for it, and puts back only those states. To correct an entity's recorded states, export the period, keep that file to undo with, edit the states in a copy, and restore the copy:

```
ha-history-rewriter export --sensor binary_sensor.my_sensor --start 2026-12-28T16:00:00Z --end 2026-12-28T17:00:00Z > before.json
jq -c '.recorder.states |= map(select(.state_id != 1234))' before.json > edited.json
ha-history-rewriter restore edited.json --recorder-db /config/home-assistant_v2.db --log-file bak/rewrites.jsonl
```

A state removed this way leaves the entity in the state before it until the next one, and a state that pointed at the removed one is linked to the one before it. `restore` changes nothing else: if the edit changes when the state last changed, set `last_changed_ts` in the later states of the copy too.

Spook's import sets two limits on `restore`:

- It takes `has_mean`, not `mean_type`, and imports a mean as an arithmetic mean, so statistics with a circular mean are refused.
- It leaves null fields in a row out of the import.

### Moving history to another sensor

To give a new sensor the history of the one it replaces, change the entity ID in a backup of the old one, then restore it:

```bash
ha-history-rewriter export --sensor sensor.old_sensor --end 2026-12-01 > old_sensor.json
sed 's/"sensor.old_sensor"/"sensor.new_sensor"/g' old_sensor.json > new_sensor.json
ha-history-rewriter restore new_sensor.json
```

- Set `--end` to the new sensor's first hour. `restore` clears the period it restores, so a later end would lose the new sensor's own rows.
- Both sensors must use the same unit.
- This suits measurements. A total's later sums don't carry on from the moved ones, so its graphs would show a jump where they meet.
- Leave out `--recorder-db`. It would write to the old sensor's 5-minute rows and recorded states, whose IDs are in the backup.

## Backtest

```bash
ha-history-rewriter backtest --sensor sensor.my_sensor
ha-history-rewriter backtest --sensor sensor.my_sensor --start 2026-11-01 --end 2026-12-01 --format csv > my_sensor.csv
ha-history-rewriter backtest --template my_sensor.yaml --settings old_settings.yaml --format html > my_sensor.html
```

Replays a template sensor over a past period, hour by hour, and compares it with a recorded statistic. It writes one report to standard output: with `--format json`, the default, the summary; with `csv`, old and new for each hour; with `html`, a chart with the summary. Warnings go to standard error. Templates render in Home Assistant's own engine, so they behave as they do in Home Assistant.

- **Template:** `--sensor ENTITY_ID` alone replays the sensor as it is defined now. Its definition is read from Home Assistant's config folder, `--config-dir`, as Home Assistant has no API that returns it. That finds a sensor under `template:` in `configuration.yaml` or a package, following `!include` tags, and a template helper made in the UI. Secrets are never read.
- **Template file:** `--template FILE` replays a definition you give instead, such as a changed one before you save it. It's YAML as under `template:` in `configuration.yaml`. If the file holds more than one sensor, pick one with `--sensor`. The entity ID is `default_entity_id`, or `sensor.<name>` slugified.
- **Period:** `--start` and `--end`. By default, from the compared statistic's first hour to the start of this hour.
- **Compared with:** the sensor's own statistic, or another given with `--compare-with STATISTIC_ID`.
- **Inputs:** every entity the template reads. An entity with statistics takes each hour's mean, min and max, or its state for a sum statistic. Others, such as `input_number` helpers, hold their current state. `--settings FILE` and `--set ENTITY_ID=STATE` hold an entity at a value instead (see [Settings](#settings)).
- **Each hour:** `now()` is the start of the hour, in Home Assistant's time zone. `variables`, `availability`, `state` and `attributes` render as Home Assistant renders them. `this` holds the previous hour's state and attributes, and is `unknown` at the start.
- **Fixed variables:** Home Assistant renders a state-based template entity's `variables` once, when it's set up, and keeps them. A state-based template whose variables read the clock, or an input that changes over the period (one with statistics, recorded changes, or settings that change), is refused, naming them. Make it trigger-based, or read those inputs in its templates.
- **Min and max:** the template also renders with every input at its minimum, and at its maximum. A row is marked `min_max_approximate` when the mean's result isn't between those two, which means the template isn't monotonic over that hour.
- **Sum sensors** (`total`, `total_increasing`): state and sum are compared. The sum starts at the old sum in the first hour and grows as the recorder's does. A `total_increasing` value falling below 90% of the one before is a reset. In an hour when a sum input reset, a `total_increasing` template also renders with that input at its value just before the reset, so a rise and a reset in the same hour count as the recorder counted them. This is exact for templates linear in their inputs. Hours where the new sum counted a reset are marked `new_reset` in the CSV, and listed in the summary and report.
- **Trigger-based sensors:** a `state` trigger fires in hours when one of its entities' hourly value changed, if the change passes its `to`, `from`, `not_to` and `not_from`. The first hour counts as a change. `for` and `attribute` are refused. `time` triggers at a time of day (one or a list, with an optional `weekday`) and `time_pattern` triggers fire in the local hours they match. They render at the first matching time in that hour, so `now()` and `trigger.now` give that time. A `time` trigger `at` an entity, an offset or a template is refused, as are other triggers. The sensor renders at most once an hour, and keeps its value between firings.
- **Recorded states:** the recorder keeps states for 10 days by default. Hours from when every input with statistics has recorded states, up to the last complete hour, replay from those states. An input without statistics, such as a helper, doesn't limit those hours: before its first recorded change it holds that change's state, with a warning. The output renders at each input change, at each setting boundary, and every minute if the template reads the clock. A trigger-based sensor renders each time a trigger fires, at the exact change or clock time. Inputs' recorded attributes are set with their states.
- **Render errors:** a render that fails leaves the output unavailable at that moment, as Home Assistant does. A template with no default fails this way when an input is briefly `unavailable` or `unknown` around a restart. The summary counts them in `render_errors`, and a warning gives the first one's time and error.
- **Compiling:** hours replayed from states are compiled as the recorder compiles them. Each 5 minutes gets a time-weighted mean of the numeric output, carrying in the last value from before it. The hour's mean is the average of those, with the min and max of all values. Sums follow every change, resets included. The CSV's `source` column, and the summary's `hours_from_statistics` and `hours_from_states`, say which hours came from where. `--statistics-only` replays statistics throughout.
- **Skipped hours:** an hour missing an input's statistics, or with `availability` false, has no new value. The summary and report give each input's first and last hour, and how many of the period's hours it's missing, with a warning for each input missing some. If no hour has statistics for every input, the backtest fails and lists each input's coverage. A template whose inputs have no statistics replays every hour of the period.

## Rewrite

```bash
ha-history-rewriter rewrite --sensor sensor.my_sensor
ha-history-rewriter rewrite --sensor sensor.my_sensor \
    --write --backup bak/2026-12-01_my_sensor.jsonl --log-file bak/rewrites.jsonl
ha-history-rewriter undo --log-file bak/rewrites.jsonl bak/2026-12-01_my_sensor.jsonl
```

After changing a template sensor's definition, `rewrite --sensor` restates its whole history, up to now, as the new definition computes it. Replays a template sensor as `backtest` does, with the same options, then replaces that period of the sensor's statistic with the replay. Afterwards the period holds exactly the replayed hours.

It writes the backtest's report to standard output, whose new rows, sums included, are the ones it writes. Without `--write` it is a dry run. On standard error it says how many hours are overwritten, added, or cleared because the replay leaves them blank, how far later sums shift, and anything `--write` would refuse.

- **Period:** its start and end must be on the hour in UTC, as Home Assistant's statistics are. In India, for example, that is at half past. A period ending less than 15 minutes ago, while the recorder may still be compiling its last hour, ends at the hour before instead, and the output says so.
- **To now:** with the recorder's database and no `--end`, the run goes to now. Hourly rows are replaced up to the last hour the recorder has compiled, and 5-minute rows and states up to the last 5 minutes it has compiled. The replay can take minutes, and the recorder goes on compiling 5-minute rows from the live sensor meanwhile: their sums are shifted to carry on from the replay's last one. So change the sensor's definition first, then run the rewrite. A write is refused in the last 10 minutes of an hour, before the recorder compiles that hour.
- **Circular means:** a sensor whose statistics have a circular mean, such as a wind direction, is refused, as the replay's means are arithmetic.
- **Order of writes:** for each statistic, the period's rows are written to the backup file, the log entry is written, later sums are shifted (see Sums below), the period's hourly and 5-minute rows are cleared with `recorder/clear_statistics`, and the replayed rows are imported, 1,000 at a time.
- **Log entry:** it names the backup by its statistic and `exported_at`, the period, the row count, the SHA-256 of the template file, and the hours that were new and that were cleared.
- **Sums:** the new sum carries on from the last row before the period, as the recorder's does, or from 0 if there is none. Home Assistant measures each hour's change from the previous row it has, so a blank hour's change counts in the next hour written. Rows after the period carried on from the last old sum up to the last hour written. They are shifted to carry on from the new sum instead, through `recorder/adjust_sum_statistics`, which also shifts the 5-minute rows the recorder carries the sum on from, so the next hours compiled carry on without a jump. Each shift is logged as `sum_adjusting` before it's made, and `sum_adjusted` or `sum_adjust_failed` after, so undo knows which were made.
- **Utility meters** (`--utility-meter STATISTIC_ID[:CYCLE]`): replaces the same period of a utility meter of the sensor, with its own line in the backup file and its own log entry. Its sum rises with each rise of the new sum. Its state resets at the start of each `hourly`, `daily`, `weekly`, `monthly`, `quarterly` or `yearly` cycle, in Home Assistant's time zone. Where hours start at half past, a reset at midnight takes effect in the hour from 00:30. Offsets and cron patterns aren't emulated.
- **Energy costs** (`--energy-cost STATISTIC_ID:PRICE` or `STATISTIC_ID:PRICE_SENSOR`): replaces the same period of the Energy dashboard's cost sum for the sensor, with its own line in the backup file and its own log entry. Its sum changes by the price times each hour's change in the new sum. A fixed price is per the sensor's statistic unit. A price sensor's hourly means price each hour: Home Assistant prices each change at the price at that moment, so in an hour when the price changed, the hourly mean is an approximation. The price sensor's unit must be per the sensor's own, such as `€/kWh` for a sensor in `kWh`, as the tool doesn't convert units. A run is refused if the price sensor has no statistics, or has no price for an hour in which the new sum changed. A dry run lists these refusals, pricing missing hours at 0. To price a past period, backfill the price sensor first, for example by rewriting it with settings that hold its price helper at each price.
- **Recorder** (`--recorder-db PATH`, by default `home-assistant_v2.db` in `--config-dir` if there is one): the hours replayed from recorded states end up holding the replay's 5-minute rows and states. See [The recorder's database](#the-recorders-database). Without it, the period's 5-minute statistics are left empty, and recorded states keep the old values until they are purged.

### Rewrite or remap?

Both restate a sensor's history. They differ in where the new values come from.

| | `rewrite` | `remap` |
|---|---|---|
| New values come from | replaying the template on its inputs' history | converting each stored value through a table of old to new |
| Use it when | the template changed, or one of its inputs did | each old value has exactly one new value, such as after a new calibration |
| Corrections already made to the history | lost, unless recreated as settings | kept, because each stored value is converted |
| Needs | the template, and Home Assistant's template engine (Python 3.14) | a CSV table |
| Hourly rows | cleared, then replaced by the replay's | changed in place |
| With `--recorder-db` | 5-minute rows and states become the replay's | 5-minute rows and states converted through the table |
| Totals that follow the sensor | `--utility-meter` and `--energy-cost` rebuild them from the new sum | `--sum` scales each hour's change by the table's slope |

## Remap

```bash
pip install -e .
ha-history-rewriter remap --table table.csv --sensor sensor.level \
    --sum sensor.used --sum sensor.used_cost
ha-history-rewriter remap --table table.csv --sensor sensor.level --start 2026-01-01 --end 2026-12-01 \
    --sum sensor.used --sum sensor.used_cost \
    --write --backup bak/2026-12-01_level.jsonl --log-file bak/rewrites.jsonl
```

Converts a measurement's history through a table of old values and new ones. Use it for a change of formula where each old value gives exactly one new value, such as a new calibration. Rows change in place, so corrections already in the old values carry over. It needs no template, settings or `homeassistant` package.

- **Table:** a CSV of `old,new` per line, old values increasing. A header line, and lines starting with `#`, are skipped. Values between points are joined by straight lines. Values outside the table take its end values, and the output counts them.
- **Measurement:** each hourly row's mean, min and max are converted. The mean of converted values isn't exactly the converted mean. Where the table is close to straight over an hour's range, the difference is small.
- **Sums** (`--sum`, repeatable): totals that count the measurement's changes, such as the amount used and its cost. Each hour's change is scaled by the table's slope across that hour's min and max, or at its mean if they're equal. Later rows carry on from the new sum, shifted with `recorder/adjust_sum_statistics` as in a rewrite. States are left alone, so a meter carries on from its own state.
- **Period:** `--start` and `--end`, on the hour in UTC. An end must be at least 15 minutes ago. By default, the period runs from the measurement's first hour to now with the recorder's database. Without the database, it runs to the start of the last hour that ended 15 minutes ago.
- **Recorder** (`--recorder-db PATH`, by default `home-assistant_v2.db` in `--config-dir` if there is one): the 5-minute rows of the measurement and the sums, and the measurement's recorded states, are converted to the end of the period. Within a converted hour, 5-minute sum rows scale by that hour's slope, so the hour's last row meets its hourly row. Without it, they keep the old values until they are purged.
- **To now:** a period to now must be written between the recorder's 5-minute compiles. `--write` waits until 20 seconds after one before connecting, and refuses if the reads take it past 170 seconds. Change the formula straight afterwards, so every later compile, hourly and 5-minute, holds only new values.

## Undo

```bash
ha-history-rewriter undo --log-file bak/rewrites.jsonl bak/2026-12-01_my_sensor.jsonl
```

Takes the backup file a run wrote, which holds a backup of each statistic it wrote, and puts back what the run replaced. Backups of several runs can be given together, newest first.

- It shifts back the later sums that were shifted, then restores the backup.
- After a `rewrite`, the period is cleared and the backed-up rows imported. After a `remap`, which kept the same hours, the backup is imported over them without clearing.
- A run that wrote the recorder's database needs `--recorder-db` to put its 5-minute rows and states back as they were. Any purged since are gone.
- An undo is refused while a later run on the same statistic stands, or if the log shows a sum shift started with no outcome.
- It can be repeated to finish one that failed part way. It appends its own log entry.
- Backups made by versions before 0.2.0 are one file per statistic, with the recorder's rows in `<backup>_recorder.json`. `undo` reads them, and finds the recorder's rows through the log. For `restore --recorder-db`, join the two first: `jq -c '. + {recorder: input}' backup.json backup_recorder.json`.

# CLI reference

Each command in the layout of a manual page. Arguments in capitals are required; options in brackets are not.

## Common to every command

```
ha-history-rewriter [--url URL] COMMAND ...
```

- `--url URL`: Home Assistant's WebSocket API. Default: `$HA_URL`, or `ws://homeassistant.local:8123/api/websocket`.
- `-h`, `--help`: print the command's usage and options, and exit.

ENVIRONMENT

- `HA_TOKEN`: a long-lived access token. Required.
- `HA_URL`: the default for `--url`.
- `HA_CONFIG_DIR`: the default for `--config-dir`.

EXIT STATUS

- `0`: done.
- `1`: Home Assistant, the recorder's database or a check refused or failed the run. The reason is on standard error.
- `2`: the command line was wrong, `HA_TOKEN` is unset, or a `--backup` file exists.

FILES

- Backup: one JSON object per statistic, one per line. `restore` and `undo` also read objects pretty-printed or joined by `cat`.
- Log: one JSON object per line, appended. Each has `time`, `action` and `statistic_id`; runs and their steps also name the `backup`.

## ha-history-rewriter export

```
ha-history-rewriter export --sensor ENTITY_ID [--start TIME] [--end TIME] [--config-dir PATH] [--recorder-db PATH]
```

Writes a backup of a statistic's hourly rows over a period to standard output. Changes nothing.

- `--sensor ENTITY_ID`: the statistic to back up, such as `sensor.my_sensor`. An entity with no statistics is backed up by its recorded states alone, with `--recorder-db` and `--start`. Required.
- `--start TIME`: ISO-8601 time the period starts. UTC if it has no offset. Default: the statistic's first hour.
- `--end TIME`: ISO-8601 time the period ends, exclusive. UTC if it has no offset. Default: now.
- `--config-dir PATH`: Home Assistant's config folder, where the recorder's database is found. Default: `$HA_CONFIG_DIR`, or `/config`.
- `--recorder-db PATH`: the recorder's `home-assistant_v2.db`. Adds the period's 5-minute rows and recorded states to the backup. Default: `home-assistant_v2.db` in `--config-dir`, if there is one.

## ha-history-rewriter restore

```
ha-history-rewriter restore [BACKUP_FILE] [--log-file FILE] [--recorder-db PATH]
```

Replaces each backup's period with its rows. Hours the backup has no row for end up empty.

- `BACKUP_FILE`: backups, as `export` or `--backup` wrote them. Default: standard input. `-` also reads standard input.
- `--log-file FILE`: appends a log entry for each backup restored. Default: no log.
- `--recorder-db PATH`: the recorder's `home-assistant_v2.db`. Puts back the 5-minute rows and recorded states the backup holds. Refuses a backup without them. Required for a backup of recorded states alone.

## ha-history-rewriter backtest

```
ha-history-rewriter backtest --sensor ENTITY_ID [--config-dir PATH] [--start TIME] [--end TIME]
    [--settings FILE]... [--set ENTITY_ID=STATE]... [--compare-with STATISTIC_ID]
    [--format json|csv|html] [--statistics-only]
ha-history-rewriter backtest --template FILE [--sensor ENTITY_ID] [--start TIME] [--end TIME] ...
```

Replays a template sensor over a period and compares it with a statistic. Writes the report to standard output and warnings to standard error. Changes nothing.

- `--sensor ENTITY_ID`: the sensor to replay. Without `--template`, its definition is read from `--config-dir`. With `--template`, required when the file holds more than one sensor. One of `--sensor` and `--template` is required.
- `--template FILE`: YAML as under `template:` in `configuration.yaml`, replayed in place of the sensor's own definition. `-` reads standard input.
- `--config-dir PATH`: Home Assistant's config folder, read for the sensor's definition: its YAML and `.storage`. Default: `$HA_CONFIG_DIR`, or `/config`.
- `--start TIME`: ISO-8601 time the period starts. UTC if it has no offset. Default: the compared statistic's first hour.
- `--end TIME`: ISO-8601 time the period ends, exclusive. UTC if it has no offset. Default: the start of this hour.
- `--settings FILE`: holds entities at states (see [Settings](#settings)). Repeatable; later files override earlier ones. `-` reads standard input.
- `--set ENTITY_ID=STATE`: holds an entity at a state for the whole period. Repeatable. Overrides `--settings`.
- `--compare-with STATISTIC_ID`: the statistic to compare with. Default: the sensor's own.
- `--format json|csv|html`: the report. `json`, the default, is the summary. `csv` is old and new for each hour. `html` is a chart with the summary.
- `--statistics-only`: replays hourly statistics even for hours whose inputs have recorded states.

## ha-history-rewriter rewrite

```
ha-history-rewriter rewrite --sensor ENTITY_ID [--template FILE] [--config-dir PATH] [--start TIME] [--end TIME]
    [--settings FILE]... [--set ENTITY_ID=STATE]... [--format json|csv|html] [--statistics-only]
    [--utility-meter STATISTIC_ID[:CYCLE]]... [--energy-cost STATISTIC_ID:PRICE|PRICE_SENSOR]...
    [--recorder-db PATH] [--write --backup FILE --log-file FILE]
```

Replaces a period of a template sensor's statistic with its replay. Without `--write`, a dry run. Writes the backtest's report to standard output, and what it writes or would write to standard error.

- `--sensor`, `--template`, `--config-dir`, `--settings`, `--set`, `--format`, `--statistics-only`: as for `backtest`.
- `--start TIME`: as for `backtest`, on the hour in UTC. Default: the sensor's first hour.
- `--end TIME`: as for `backtest`, on the hour in UTC. An end less than 15 minutes ago is cut back to the hour before. Default: now, with the recorder's database (see [Rewrite](#rewrite)); without it, the start of this hour.
- `--utility-meter STATISTIC_ID[:CYCLE]`: also rewrites a utility meter of the sensor. `CYCLE` is `hourly`, `daily`, `weekly`, `monthly`, `quarterly` or `yearly`; without it, the meter never resets. Repeatable.
- `--energy-cost STATISTIC_ID:PRICE`: also rewrites the Energy dashboard's cost sum of the sensor, at a fixed price per unit of the sensor. Repeatable.
- `--energy-cost STATISTIC_ID:PRICE_SENSOR`: as above, priced at each hour's mean of a price sensor.
- `--recorder-db PATH`: the recorder's `home-assistant_v2.db`. Also writes the replay's 5-minute rows and recorded states, and lets the run go to now. Default: `home-assistant_v2.db` in `--config-dir`, if there is one.
- `--write`: backs up, logs, then writes. Needs `--backup` and `--log-file`.
- `--backup FILE`: a new file for the backup of each statistic written. Refused if it exists. Required with `--write`.
- `--log-file FILE`: appends a log entry for each step written. Required with `--write`.

## ha-history-rewriter remap

```
ha-history-rewriter remap --table FILE --sensor ENTITY_ID [--start TIME] [--end TIME] [--sum STATISTIC_ID]...
    [--config-dir PATH] [--recorder-db PATH] [--write --backup FILE --log-file FILE]
```

Converts a measurement's stored rows through a table of old to new values, with the totals that count its changes. Without `--write`, a dry run. Writes the counts to standard output, and messages to standard error.

- `--table FILE`: CSV of `old,new`, old values increasing. `-` reads standard input. Required.
- `--sensor ENTITY_ID`: the measurement whose mean, min and max are converted. Required.
- `--start TIME`: ISO-8601 time the period starts, on the hour in UTC. UTC if it has no offset. Default: the measurement's first hour.
- `--end TIME`: ISO-8601 time the period ends, on the hour in UTC, exclusive, at least 15 minutes ago. Default: now, with the recorder's database; without it, the start of the last hour that ended 15 minutes ago.
- `--sum STATISTIC_ID`: a total that counts the measurement's changes. Each hour's change is scaled by the table's slope. Repeatable.
- `--config-dir PATH`: Home Assistant's config folder, where the recorder's database is found. Default: `$HA_CONFIG_DIR`, or `/config`.
- `--recorder-db PATH`: the recorder's `home-assistant_v2.db`. Also converts the 5-minute rows and recorded states, and lets the run go to now. Default: `home-assistant_v2.db` in `--config-dir`, if there is one.
- `--write`, `--backup FILE`, `--log-file FILE`: as for `rewrite`.

## ha-history-rewriter undo

```
ha-history-rewriter undo [BACKUP_FILE]... --log-file FILE [--recorder-db PATH]
```

Puts back what a `rewrite` or `remap` replaced, for each backup in the files, in order.

- `BACKUP_FILE`: the `--backup` file a run wrote. Repeatable, newest run first. Default: standard input. `-` also reads standard input.
- `--log-file FILE`: the log the run wrote to. Required: `undo` reads it to find the run and the sums it shifted, and appends its own entries.
- `--recorder-db PATH`: the recorder's `home-assistant_v2.db`. Required when the run wrote it.

# Home Assistant Integration

The `history_rewriter` integration backtests, rewrites, remaps, exports and restores history from inside Home Assistant, with no access token, no Spook and no command line. It needs Home Assistant 2026.12 or later. If the recorder uses an external database, such as MariaDB or PostgreSQL, it changes only hourly statistics (see [External databases](#external-databases)).

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=badgerwithagun&repository=ha-history-rewriter&category=integration)

The button opens your own Home Assistant and offers to add this repository to its Marketplace, which must be connected to GitHub. You can also add `badgerwithagun/ha-history-rewriter` there yourself, as a custom repository of type integration. Then download it, restart Home Assistant if it asks, and add **History Rewriter** under Settings > Devices & services.

To install it by hand, copy it into Home Assistant's config folder and restart Home Assistant before adding it.

```bash
cp -rL custom_components/history_rewriter /config/custom_components/
```

Administrators then have a **History Rewriter** page in the sidebar, which can fix a template sensor's history, convert a sensor's old values, and undo, export and restore. The same can be done by actions, which run from Developer tools, scripts or automations, also for administrators only:

| Action | What it does | Changes history |
|---|---|---|
| `backtest` | Replays a template sensor, and compares the result with its history | no |
| `rewrite` | Replaces the sensor's history with the replay | only with `write: true` |
| `remap` | Converts a measurement's history through a table of old values and new ones | only with `write: true` |
| `undo` | Puts back what a rewrite or remap replaced | yes |
| `export` | Saves a statistic's history as a backup | no |
| `restore` | Puts a backup back | yes |

## Fix a sensor from the sidebar

When you have changed a template sensor, its history still shows what the old definition gave. To fix that:

1. Open **History Rewriter** in the sidebar and pick the sensor.
2. Press **Preview**. The chart shows the recorded history and what the current definition gives. Nothing is changed.
3. Press **Write to history**, then **Write**. A backup is made first, and **Undo** puts back what was there.

- **Definition:** the one saved in your configuration, so a YAML edit counts before you reload it. **Try a different one** lets you edit a copy, which doesn't change the sensor.
- **Period:** all of the sensor's history up to now, or part of it, from one hour to another.
- **Values to hold:** if the definition reads an entity that no longer exists, the page asks for the value to use. With **Try a different one**, you can also hold any other entity at a value for the whole period.
- **Totals that follow:** for a sensor that is a total, you can add its utility meters and energy costs, which are recalculated with it. Give each meter's reset and each cost's price, which is fixed or from a sensor.
- **Leaving the page:** a run goes on without it. The page shows the latest run when you come back, until Home Assistant restarts.
- **Writing** recalculates first, so it takes as long as the preview, and includes hours recorded since.

## Remap and restore from the sidebar

The **Remap** tab converts a sensor's recorded values when its formula was wrong, as [Remap](#remap) describes:

1. Pick the sensor, and enter some old values with the new value for each. You can paste two columns from a spreadsheet.
2. Add the totals that count its changes, if it has any.
3. Press **Preview**, which shows how much would be converted and how many values are outside the table. Then write it, or undo it, as above.

The **Backups** tab lists the backups in the folder, newest first. **Undo** puts back what a rewrite or remap replaced. **Restore** puts back an export, and first saves what is there now as another backup. The tab also exports a sensor's history.

## Backtest from Home Assistant

The `history_rewriter.backtest` action takes a sensor, and options that match the command line's (see [Backtest](#backtest)).

```yaml
action: history_rewriter.backtest
data:
  entity_id: sensor.my_sensor
  start: "2026-11-01 00:00:00"
  settings:
    input_boolean.use_correction: true
response_variable: backtest
```

- **Response:** `summary` and `warnings`, as the command line gives them, and `chart`, a link to the HTML report. Anyone with the link can open it for 24 hours, or until Home Assistant restarts. The last 10 charts are kept.
- **Times:** in Home Assistant's time zone unless they carry an offset. The command line's are in UTC.
- **Proposed definition:** `template` replays a definition you give instead of the sensor's own. Home Assistant renders templates in an action's data before running it, so put `{% raw %}` before the YAML and `{% endraw %}` after it. Without them the replay is refused.
- **Separate process:** each replay runs in a process of its own at low priority, on Home Assistant's own version of the template engine. One runs at a time. Unloading the integration or stopping Home Assistant ends it.

## Rewrite from Home Assistant

`history_rewriter.rewrite` takes the same fields as `backtest`, apart from `compare_with`. Run it without `write` first: that is a dry run, which gives the same response and chart but changes nothing.

```yaml
action: history_rewriter.rewrite
data:
  entity_id: sensor.my_sensor
  utility_meters:
    sensor.my_sensor_daily: daily
  energy_costs:
    sensor.my_sensor_cost: 0.25
  write: true
response_variable: rewrite
```

- **Period:** as for the command line with `--recorder-db` (see [Rewrite](#rewrite)). Without `end`, it runs to now, and replaces recent states and 5-minute statistics too, except on an [external database](#external-databases). It can run at any time in the hour.
- **`utility_meters`:** a mapping of statistic ID to cycle, or to nothing for a meter that never resets. **`energy_costs`:** a mapping of statistic ID to a price per unit, or to a price sensor.
- **Response:** `backup`, the name to give `undo`; `statistics`, with the hours overwritten, added and cleared in each; and what `backtest` gives. A dry run lists in `refusals` why a write would be refused.
- **All or nothing:** each write is one transaction on the recorder's own thread. If anything fails, or Home Assistant stops part way, no history changes. States recorded meanwhile wait for it: rewriting 15 months with 10 days of states took 2 seconds on a fast machine.
- **Untested versions:** the recorder's tables can change in a new Home Assistant release. The integration refuses to write to a version of them it hasn't been tested with, and still runs backtests and dry runs.

## Remap from Home Assistant

`history_rewriter.remap` converts a measurement through a table, as the command line does (see [Remap](#remap)). Run it without `write` first: that is a dry run, which gives the counts but changes nothing.

```yaml
action: history_rewriter.remap
data:
  statistic_id: sensor.level
  table: |
    0,0
    50,60
    100,110
  sums:
    - sensor.used
    - sensor.used_cost
  write: true
response_variable: remap
```

- **`table`:** what the command line's CSV file holds, an old value and its new one on each line.
- **`sums`:** the totals that count the measurement's changes, as `--sum` takes.
- **Period:** optional `start` and `end`, on the hour in UTC. Without `end`, it runs to now, at any time in the hour. Change the sensor's formula straight afterwards, because values recorded in between are still the old formula's.
- **Response:** `backup`, the name to give `undo`; `hourly_end` and `recent_end`, where the converted hourly statistics end, and where the 5-minute statistics and states do; and `statistics`, with the rows and states converted in each, and the values outside the table. A dry run lists in `refusals` why a write would be refused.
- **All or nothing:** as for a rewrite, on the same versions of the recorder's tables.

## Undo, export and restore from Home Assistant

```yaml
action: history_rewriter.undo
data:
  backup: sensor.my_sensor_20261228T141005123456Z.jsonl
```

- **Folder:** backups, and the log `undo` reads, `rewrites.jsonl`, are in `history_rewriter` in Home Assistant's config folder. To choose another, use **Configure** under Settings > Devices & services > History Rewriter. The files are the command line's, so either can undo the other's runs. For the integration to undo the command line's, choose the folder that holds them, with the log named `rewrites.jsonl`.
- **`undo`** takes a `backup` name from a rewrite or remap, and puts back everything that run replaced.
- **`export`** takes a `statistic_id`, and optional `start` and `end` on the hour in UTC. It saves the hourly statistics with the recorded states and 5-minute statistics, by default from the first hour to the last whole one. It responds with the `backup` name.
- **`restore`** takes a `backup` name, and replaces its period with what it holds. It first saves what is there now as another backup, named in `replaced`: restore that one to go back. It refuses if the statistic's unit has changed since the backup was made.
- **Deleted statistics:** if the statistic has been deleted since the backup, for example from a repair, `restore` adds it back with the backup's metadata (source, name, unit, unit class and kind of mean), under its old ID if that is free, or a new one if another statistic has been given it since. Backups from before they held the unit class get the one Home Assistant gives the unit. Into a statistic that exists, `restore` writes rows only and leaves its metadata as it is. The backup named in `replaced` then records the statistic as absent: restoring it deletes the statistic again, unless it has rows outside the backup's period. Only the integration does this: the command line's `restore` refuses a deleted statistic.
- **Moving history to another sensor:** edit the backup as [above](#moving-history-to-another-sensor). Only its hourly statistics are restored, as its recorded states are the old sensor's. The new sensor must have statistics of its own already: `restore` refuses to add one from a backup whose recorded states are another sensor's. A backup without states can't be told apart, nor can any on an [external database](#external-databases), so check the entity ID: a typo adds a new statistic under it.
