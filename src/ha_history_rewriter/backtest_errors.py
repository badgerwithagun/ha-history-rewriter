"""Errors a backtest reports to the user. Kept free of Home Assistant imports, so the CLI can catch them cheaply."""


class BacktestError(Exception):
    pass


class TemplateFileError(BacktestError):
    pass


class MissingInputError(BacktestError):
    def __init__(self, entity_ids: list[str]):
        self.entity_ids = entity_ids
        super().__init__(
            f"No statistics, setting or current state for {', '.join(entity_ids)}: "
            "give each a value with --set ENTITY_ID=STATE or --settings FILE"
        )


class NoHoursToReplayError(BacktestError):
    def __init__(self, input_coverage: dict[str, dict]):
        self.input_coverage = input_coverage
        inputs = ", ".join(
            f"{entity_id} from {coverage['first_hour']} to {coverage['last_hour']}"
            if coverage["first_hour"]
            else f"{entity_id} has none"
            for entity_id, coverage in input_coverage.items()
        )
        super().__init__(f"No hour of the period has statistics for every input: {inputs}")


class SettingsError(BacktestError):
    pass


class FrozenVariablesError(BacktestError):
    def __init__(self, entity_id: str, reading: dict[str, list[str]]):
        self.reading = reading
        variables = "; ".join(f"{name}: reads {', '.join(read)}" for name, read in reading.items())
        super().__init__(
            f"{entity_id} is state-based, so Home Assistant renders its variables once, when it's set up, and holds "
            f"them, but these read what changes over the period ({variables}). Make it trigger-based, with a trigger "
            "on what they read, or read those in its templates instead"
        )
