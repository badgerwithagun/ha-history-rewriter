// The sidebar page. It is built from Home Assistant's own elements, which custom pages aren't promised.
const HOME_ASSISTANT_ELEMENTS = [
  "ha-alert", "ha-button", "ha-card", "ha-chart-base", "ha-code-editor", "ha-menu-button", "ha-selector",
];
const ELEMENTS_TIMEOUT = 10000;
const BLUE = "#009ac7";
const ORANGE = "#ff9800";
const LEAST_COLOUR_DIFFERENCE = 100;
const FIELD_HEADINGS = { state: "State", sum: "Running total, which the Energy dashboard reads" };
const CYCLES = ["hourly", "daily", "weekly", "monthly", "quarterly", "yearly"];
const BACKUPS_SHOWN = 20;

const STYLE = `
  :host { display: block; min-height: 100vh; background: var(--primary-background-color);
    color: var(--primary-text-color); font-family: var(--ha-font-family-body, Roboto, sans-serif); }
  header { display: flex; align-items: center; gap: 8px; height: var(--header-height, 56px); padding: 0 12px;
    font-size: 20px; background: var(--app-header-background-color); color: var(--app-header-text-color);
    border-bottom: 1px solid var(--divider-color); }
  main { display: grid; grid-template-columns: minmax(0, 440px) minmax(0, 1fr); gap: 16px; padding: 16px;
    max-width: 1400px; align-items: start; }
  @media (max-width: 1000px) { main { grid-template-columns: minmax(0, 1fr); } }
  nav + ha-alert { display: block; margin: 16px 16px 0; }
  .content { display: grid; grid-template-columns: minmax(0, 1fr); gap: 16px; padding: 16px; }
  .pair { display: grid; grid-template-columns: minmax(0, 1fr) 150px; gap: 8px; align-items: end; }
  .buttons { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; justify-content: flex-end; }
  .buttons > :first-child { margin-right: auto; }
  nav { display: flex; gap: 8px; padding: 0 16px; background: var(--app-header-background-color);
    border-bottom: 1px solid var(--divider-color); }
  nav button { padding: 12px; font: inherit; font-weight: 500; cursor: pointer; background: none; border: none;
    border-bottom: 2px solid transparent; color: var(--app-header-text-color); }
  nav button[aria-selected="true"] { color: var(--primary-color); border-bottom-color: var(--primary-color); }
  nav button:focus-visible { outline: 2px solid var(--primary-color); outline-offset: -2px; }
  .halves { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
  h2 { font-size: 16px; font-weight: 500; margin: 0; }
  pre { margin: 0; padding: 12px; white-space: pre-wrap; overflow-wrap: anywhere; font-size: 13px; border-radius: 8px;
    background: var(--secondary-background-color); }
  table { border-collapse: collapse; width: 100%; font-size: 14px; }
  th, td { padding: 8px 4px; text-align: right; border-bottom: 1px solid var(--divider-color); }
  th:first-child, td:first-child, .text th, .text td { text-align: left; }
  th { font-weight: 500; color: var(--secondary-text-color); }
  progress { width: 100%; accent-color: var(--primary-color); }
  .note { color: var(--secondary-text-color); font-size: 14px; }
  .scroll { overflow-x: auto; }
  .backups { container-type: inline-size; }
  .backups td:nth-child(-n+2) { overflow-wrap: anywhere; }
  @container (max-width: 720px) {
    .backups table, .backups tbody { display: block; }
    .backups tr { display: grid; grid-template-columns: minmax(0, 1fr) auto; column-gap: 8px; padding: 8px 4px;
      border-bottom: 1px solid var(--divider-color); }
    .backups tr:has(th) { display: none; }
    .backups td { grid-column: 1; padding: 2px 0; border: none; }
    .backups td:first-child { font-weight: 500; }
    .backups td:last-child { grid-area: 1 / 2 / span 4; align-self: center; }
    .backups td:nth-child(3):not(:empty)::before { content: "Made "; }
  }
  [hidden] { display: none !important; }
`;

function element(tag, properties = {}, ...children) {
  const created = Object.assign(document.createElement(tag), properties);
  created.append(...children.filter((child) => child !== null));
  return created;
}

function alertOf(type, text) {
  return element("ha-alert", { alertType: type }, text);
}

const counted = (count, one) => `${count.toLocaleString()} ${one}${count === 1 ? "" : "s"}`;

const listed = (names) => names.join(", ");
const isEmpty = (value) => (value ?? "") === "";

/** As 2026-11-27 and 00:30:00, which is how Sweden writes them. */
const dayAndTimeIn = (timeZone, at) =>
  new Intl.DateTimeFormat("sv-SE", { timeZone, dateStyle: "short", timeStyle: "medium" }).format(at).split(" ");

/** When a day's first statistics hour starts: on the hour in UTC, which is at half past in India. */
export function firstTimeOf(date, timeZone) {
  const hour = 3_600_000;
  // The time zone furthest ahead of UTC is 14 hours ahead
  let at = Date.parse(`${date}T00:00:00Z`) - 14 * hour;
  while (dayAndTimeIn(timeZone, at)[0] < date) at += hour;
  return dayAndTimeIn(timeZone, at)[1];
}

/** All of a statistic's history, or part of it. */
class Period {
  constructor({ start, end } = {}) {
    const parts = (time) => {
      const [date, clock] = (time ?? "").split("T");
      return time ? { date, time: clock.slice(0, 8) } : {};
    };
    this.whole = !start && !end;
    this.from = parts(start);
    this.to = parts(end);
  }

  inputs(timeZone) {
    const time = ({ date, time: clock }) => (date ? `${date}T${clock ?? firstTimeOf(date, timeZone)}` : undefined);
    const [start, end] = this.whole ? [] : [time(this.from), time(this.to)];
    return { ...(start && { start }), ...(end && { end }) };
  }
}

/** A form on the left, and on the right the latest run made from it. */
class Tab {
  run = null;
  period = new Period();
  form = element("div", { className: "content" });
  outcome = element("div", { className: "content" });

  constructor(page) {
    this.page = page;
  }

  get hass() {
    return this.page.hass;
  }

  /** Of any tab, as only one goes on at a time. */
  get isRunning() {
    return this.page.latest?.status === "running";
  }

  get isLatest() {
    return this.run !== null && this.run.id === this.page.latest?.id;
  }

  show() {
    this.showForm();
    this.showOutcome();
  }

  showForm() {
    this.form.replaceChildren(...this.formFields());
  }

  showOutcome() {
    this.outcome.replaceChildren(...(this.isRunning ? this.progressOf(this.page.latest) : this.outcomeOf(this.run)));
    this.updateStartButtons();
  }

  updateStartButtons() {
    this.form.querySelectorAll(".starts-run").forEach((button) => { button.disabled = this.isRunning || !this.isReady; });
  }

  /** Called when any tab's run ends while this tab is shown. */
  runEnded() {}

  /** opened says that the run was there before the page. */
  receive(run, opened) {
    this.run = run;
    if (opened && run.inputs && !this.isReady) this.fillFrom(run.inputs);
  }

  changed(rebuildForm = false) {
    if (rebuildForm) this.showForm();
    this.showOutcome();
  }

  async start(command, fields) {
    try {
      await this.hass.callWS({ type: `history_rewriter/${command}`, ...fields });
    } catch (error) {
      this.refuse(error.message);
    }
  }

  refuse(reason) {
    this.showOutcome();
    this.outcome.prepend(alertOf("error", reason));
  }

  selector(label, selector, value, change) {
    const field = element("ha-selector", { hass: this.hass, label, selector, value, required: false });
    field.addEventListener("value-changed", (event) => {
      event.stopPropagation();
      field.value = event.detail.value;
      change(event.detail.value);
    });
    return field;
  }

  options(label, options, value, change, mode = "dropdown") {
    const listedOptions = Object.entries(options).map(([key, text]) => ({ value: key, label: text }));
    const field = this.selector(label, { select: { mode, options: listedOptions } }, value, change);
    // Else a list can be cleared
    field.required = true;
    return field;
  }

  button(label, click, properties = {}) {
    const button = element("ha-button", properties, label);
    button.addEventListener("click", click);
    return button;
  }

  startButton(label, click, properties) {
    return this.button(label, click, {
      ...properties, className: "starts-run", disabled: this.isRunning || !this.isReady,
    });
  }

  periodFields(whole = "All history, up to now", ending = "now") {
    const { period } = this;
    return [
      this.options("Period", { whole, part: "Part of it" }, period.whole ? "whole" : "part", (choice) => {
        period.whole = choice === "whole";
        this.changed(true);
      }, "list"),
      ...(period.whole ? [] : [
        this.timeFields("From", period.from),
        this.timeFields("To", period.to),
        element("div", { className: "note" },
          `Without a From date, it starts at the first hour. Without a To date, it ends ${ending}. ` +
          `Times are in Home Assistant's time zone, ${this.hass.config.time_zone}.`),
      ]),
    ];
  }

  timeFields(label, moment) {
    const clockOf = () => {
      const timeZone = this.hass.config.time_zone;
      const firstTime = firstTimeOf(moment.date ?? dayAndTimeIn(timeZone, Date.now())[0], timeZone);
      const minutePastHour = Number(firstTime.slice(3, 5));
      return {
        label: minutePastHour ? `At ${minutePastHour} minutes past` : "On the hour", value: moment.time ?? firstTime,
      };
    };
    const { label: clockLabel, value } = clockOf();
    const clock = this.selector(clockLabel, { time: { no_second: true } }, value,
      (time) => { moment.time = time; this.changed(); });
    return element("div", { className: "pair" },
      this.selector(label, { date: {} }, moment.date, (date) => {
        moment.date = date;
        Object.assign(clock, clockOf());
        this.changed();
      }),
      clock);
  }

  progressOf({ kind, progress, inputs, backup }) {
    const doing = {
      preview: "Previewing", write: "Writing", undo: "Undoing", restore: "Restoring", export: "Exporting",
    }[kind];
    const what = inputs ? this.nameOf(inputs.entity_id ?? inputs.statistic_id) : backup;
    return [
      element("h2", {}, what ? `${doing}: ${what}` : doing),
      element("progress", progress ? { max: progress.hours, value: progress.hours_done } : {}),
      element("div", { className: "note" },
        (progress ? `${progress.hours_done.toLocaleString()} of ${counted(progress.hours, "hour")} recalculated. ` : "") +
        "You can leave this page: the run goes on."),
    ];
  }

  failureOf({ kind, error }) {
    const what = {
      preview: "The preview failed", write: "Nothing was written", undo: "Nothing was undone",
      restore: "Nothing was restored", export: "Nothing was exported",
    }[kind];
    return [element("h2", {}, what), alertOf("error", error)];
  }

  undoneOf({ result }) {
    return [alertOf("success", "Undone: the history is back as it was."), this.backupCounts("Put back", result.restored)];
  }

  backupCounts(heading, statistics) {
    return this.table([heading, "Hours", "5-minute rows", "States"], statistics.map((counts) => [
      this.nameOf(counts.statistic_id), counts.hours, counts.five_minute_rows, counts.states,
    ]));
  }

  shiftOf(shift) {
    return shift ? `shifted by ${Number(shift.toPrecision(6))}` : "unchanged";
  }

  /** A cell is text, a number or an element. */
  table(headings, rows, className = "") {
    const cells = (tag, values) => element("tr", {}, ...values.map((value) =>
      element(tag, {}, typeof value === "number" ? value.toLocaleString() : value ?? "0")));
    return element("div", { className: "scroll" },
      element("table", { className }, cells("th", headings), ...rows.map((row) => cells("td", row))));
  }

  nameOf(statisticId) {
    return this.hass.states[statisticId]?.attributes.friendly_name ?? statisticId;
  }
}

/** A form that is previewed, then written, then undone. */
class PreviewedTab extends Tab {
  confirming = false;

  receive(run, opened) {
    this.confirming = false;
    super.receive(run, opened);
  }

  isOfThisForm(run) {
    const comparable = (inputs) => JSON.stringify(Object.entries(inputs).sort());
    return comparable(run.inputs) === comparable(this.inputs());
  }

  changed(rebuildForm = false) {
    if (rebuildForm) this.showForm();
    this.updateStartButtons();
    // Drawing the chart again at every key typed would be slow
    if (!this.confirming && this.run?.inputs && this.isOfThisForm(this.run) === this.shownAsCurrent) return;
    this.confirming = false;
    this.showOutcome();
  }

  showOutcome() {
    this.shownAsCurrent = this.run?.inputs && this.isOfThisForm(this.run);
    super.showOutcome();
  }

  previewButton() {
    return this.startButton("Preview", () => {
      this.confirming = false;
      const problem = this.problem();
      if (problem) this.refuse(problem);
      else this.start(this.previewCommand, this.inputs());
    }, { id: "preview" });
  }

  outcomeOf(run) {
    if (!run) return this.introduction();
    if (run.status === "failed") return this.failureOf(run);
    return { undo: () => this.undoneOf(run), write: () => this.writtenOf(run), preview: () => this.previewOf(run) }[run.kind]();
  }

  previewOf(run) {
    const { refusals } = run.result;
    return [
      element("h2", {}, `Preview of ${this.nameOf(this.subjectOf(run))}: nothing written yet`),
      ...this.changesOf(run, false),
      ...refusals.map((refusal) => alertOf("error", `This can't be written. ${refusal}`)),
      ...(refusals.length ? [] : [this.writeButtons(run)]),
    ];
  }

  writeButtons(run) {
    const note = (text) => element("div", { className: "note" }, text);
    if (!this.isLatest) return note("Another run has been made since this preview. Preview again to write.");
    if (!this.isOfThisForm(run)) return note("The fields have changed since this preview. Preview again to write.");
    if (!this.confirming) {
      return element("div", { className: "buttons" },
        element("span", { className: "note" }, "A backup is made first, so you can undo it."),
        this.button("Write to history", () => { this.confirming = true; this.showOutcome(); }, { id: "write" }));
    }
    const { statistics } = run.result;
    const across = statistics.length > 1 ? ` across ${counted(statistics.length, "statistic")}` : "";
    return element("div", { className: "buttons" },
      element("strong", {}, `Write to history: ${this.summaryOf(statistics) || "recent states only"}${across}?`),
      this.button("Cancel", () => { this.confirming = false; this.showOutcome(); }, { appearance: "plain" }),
      this.button("Write", () => this.start("write", { preview: run.id }), { id: "confirm", variant: "danger" }));
  }

  writtenOf(run) {
    const { backup } = run.result;
    return [
      alertOf("success", `The history of ${this.nameOf(this.subjectOf(run))} is written.`),
      ...this.changesOf(run, true),
      element("div", { className: "buttons" },
        element("span", { className: "note" }, `Backup: ${backup}`),
        this.isLatest
          ? this.button("Undo", () => this.start("undo", { backup, tab: this.name }), { id: "undo", appearance: "plain" })
          : element("span", { className: "note" }, "Another run has been made since. Undo this one from the Backups tab.")),
    ];
  }
}

class RecalculateTab extends PreviewedTab {
  name = "recalculate";
  title = "Recalculate";
  previewCommand = "preview";
  fixedValues = [];
  utilityMeters = [];
  energyCosts = [];

  get isReady() {
    return Boolean(this.sensor);
  }

  subjectOf(run) {
    return run.inputs.entity_id;
  }

  introduction() {
    return [
      element("h2", {}, "Fix a sensor's history"),
      element("div", { className: "note" },
        "Pick a template sensor you have changed, then preview what its history would have been with its " +
        "definition now. A preview changes nothing."),
    ];
  }

  receive(run, opened) {
    super.receive(run, opened);
    if (run.missing_inputs && run.inputs.entity_id === this.sensor) {
      const known = this.fixedValues.map(({ entityId }) => entityId);
      this.fixedValues.push(...run.missing_inputs.filter((id) => !known.includes(id)).map((entityId) => ({ entityId })));
      this.showForm();
    }
  }

  fillFrom(inputs) {
    this.period = new Period(inputs);
    this.fixedValues = Object.entries(inputs.settings ?? {}).map(([entityId, value]) => ({ entityId, value }));
    this.utilityMeters = Object.entries(inputs.utility_meters ?? {})
      .map(([statisticId, cycle]) => ({ statisticId, cycle: cycle ?? "never" }));
    this.energyCosts = Object.entries(inputs.energy_costs ?? {}).map(([statisticId, price]) => (
      typeof price === "number" ? { statisticId, kind: "fixed", price } : { statisticId, kind: "sensor", sensor: price }));
    this.chooseSensor(inputs.entity_id, inputs.template);
  }

  async chooseSensor(entityId, edited) {
    this.sensor = entityId;
    this.configured = undefined;
    this.edited = edited;
    this.changed(true);
    if (!entityId) return;
    let configured;
    try {
      configured = { text: await this.hass.callWS({ type: "history_rewriter/definition", entity_id: entityId }) };
    } catch (error) {
      configured = { error: error.message };
    }
    if (this.sensor !== entityId) return;
    this.configured = configured;
    this.showForm();
  }

  inputs() {
    const settings = this.fixedValues.filter(({ entityId, value }) => entityId && !isEmpty(value));
    const meters = this.utilityMeters.filter(({ statisticId }) => statisticId);
    const costs = this.energyCosts.filter(({ statisticId }) => statisticId);
    return {
      entity_id: this.sensor,
      ...(this.edited !== undefined && { template: this.edited }),
      ...this.period.inputs(this.hass.config.time_zone),
      ...(settings.length && {
        settings: Object.fromEntries(settings.map(({ entityId, value }) => [entityId, value])),
      }),
      ...(meters.length && {
        utility_meters: Object.fromEntries(meters.map(({ statisticId, cycle }) => [
          statisticId, cycle === "never" ? null : cycle,
        ])),
      }),
      ...(costs.length && {
        energy_costs: Object.fromEntries(costs.map((cost) => [cost.statisticId, this.priceOf(cost)])),
      }),
    };
  }

  priceOf({ kind, price, sensor }) {
    return kind === "fixed" ? price : sensor;
  }

  problem() {
    const unpriced = this.energyCosts.filter((cost) => cost.statisticId && isEmpty(this.priceOf(cost)));
    return unpriced.length ? `Give a price for ${listed(unpriced.map(({ statisticId }) => this.nameOf(statisticId)))}.` : null;
  }

  formFields() {
    return [
      this.selector(
        "Template sensor", { entity: { filter: { domain: "sensor", integration: "template" } } }, this.sensor,
        (entityId) => {
          [this.fixedValues, this.utilityMeters, this.energyCosts] = [[], [], []];
          this.chooseSensor(entityId || undefined);
        },
      ),
      ...this.periodFields(),
      ...this.definitionFields(),
      ...this.fixedValueFields(),
      ...this.followingFields(),
      element("div", { className: "buttons" }, this.definitionButton(), this.previewButton()),
    ];
  }

  definitionFields() {
    if (!this.sensor) return [];
    if (this.edited !== undefined) {
      const editor = element("ha-code-editor", { hass: this.hass, mode: "yaml", value: this.edited });
      editor.addEventListener("value-changed", (event) => {
        event.stopPropagation();
        this.edited = event.detail.value;
        this.changed();
      });
      return [
        element("h2", {}, "Definition to try"), editor,
        element("div", { className: "note" }, "This doesn't change the sensor's own definition."),
      ];
    }
    if (!this.configured) return [element("div", { className: "note" }, "Reading the sensor's definition")];
    if (this.configured.error) return [alertOf("error", this.configured.error)];
    return [
      element("h2", {}, "Definition"),
      element("div", { className: "note" }, "The one saved in your configuration now"),
      element("pre", { id: "definition", textContent: this.configured.text }),
    ];
  }

  definitionButton() {
    if (this.edited !== undefined) {
      return this.button("Use the saved one", () => {
        this.edited = undefined;
        this.fixedValues = [];
        this.changed(true);
      }, { appearance: "plain" });
    }
    if (!this.configured?.text) return element("span");
    return this.button("Try a different one", () => {
      this.edited = this.configured.text;
      this.changed(true);
    }, { appearance: "plain" });
  }

  addButton(label, rows, row) {
    return this.button(label, () => { rows.push({ ...row }); this.changed(true); }, { appearance: "plain" });
  }

  fixedValueFields() {
    if (this.edited === undefined && !this.fixedValues.length) return [];
    return [
      element("h2", {}, "Values to hold for the whole period"),
      ...this.fixedValues.map((fixed) => element("div", { className: "pair" },
        this.selector("Entity", { entity: {} }, fixed.entityId, (id) => { fixed.entityId = id; this.changed(); }),
        this.selector("Value", { text: {} }, fixed.value ?? "", (value) => { fixed.value = value; this.changed(); }))),
      element("div", { className: "buttons" }, this.addButton("Add a value", this.fixedValues, {})),
    ];
  }

  /** Only a total has any. */
  followingFields() {
    const stateClass = this.hass.states[this.sensor]?.attributes.state_class ?? "";
    const isTotal = stateClass.startsWith("total") || this.utilityMeters.length || this.energyCosts.length;
    if (!this.sensor || !isTotal) return [];
    return [
      element("h2", {}, "Totals that follow this sensor"),
      element("div", { className: "note" }, "Add its utility meters and energy costs, so their history is recalculated too."),
      ...this.utilityMeters.map((meter) => element("div", { className: "pair" },
        this.selector("Utility meter", { statistic: {} }, meter.statisticId,
          (id) => { meter.statisticId = id; this.changed(); }),
        this.options("Resets", { never: "Never", ...Object.fromEntries(CYCLES.map((cycle) => [
          cycle, cycle[0].toUpperCase() + cycle.slice(1),
        ])) }, meter.cycle, (cycle) => { meter.cycle = cycle; this.changed(); }))),
      ...this.energyCosts.flatMap((cost) => [
        this.selector("Energy cost", { statistic: {} }, cost.statisticId,
          (id) => { cost.statisticId = id; this.changed(); }),
        element("div", { className: "halves" },
          this.options("Price", { fixed: "Fixed", sensor: "From a sensor" }, cost.kind,
            (kind) => { cost.kind = kind; this.changed(true); }),
          cost.kind === "fixed"
            ? this.selector("Per unit", { number: { mode: "box", step: "any" } }, cost.price,
              (price) => { cost.price = price; this.changed(); })
            : this.selector("Price sensor", { entity: { filter: { domain: "sensor" } } }, cost.sensor,
              (sensor) => { cost.sensor = sensor; this.changed(); })),
      ]),
      element("div", { className: "buttons" },
        this.addButton("Add a utility meter", this.utilityMeters, { cycle: "daily" }),
        this.addButton("Add an energy cost", this.energyCosts, { kind: "fixed" })),
    ];
  }

  failureOf(run) {
    if (!run.missing_inputs) return super.failureOf(run);
    return super.failureOf({
      ...run,
      error: `The definition reads ${listed(run.missing_inputs)}, which Home Assistant has no value for. ` +
        "Enter the value to use on the left, then preview again.",
    });
  }

  summaryOf(statistics) {
    const total = (name) => statistics.reduce((sum, counts) => sum + counts[name], 0);
    return listed([["replace", "hours_overwritten"], ["add", "hours_added"], ["clear", "hours_cleared"]]
      .filter(([, name]) => total(name)).map(([verb, name]) => `${verb} ${counted(total(name), "hour")}`));
  }

  changesOf({ result }, written) {
    return [
      ...(written ? this.comparisonOf(result, "Before", "Now") : this.comparisonOf(result)),
      this.countsOf(written ? "Replaced" : "Would be replaced", result.statistics),
    ];
  }

  comparisonOf({ charts, summary, unit }, oldName = "Recorded", newName = "Recalculated") {
    return [
      ...Object.entries(charts).flatMap(([field, rows]) => [
        ...(FIELD_HEADINGS[field] ? [element("h2", {}, FIELD_HEADINGS[field])] : []),
        this.chartOf(rows, unit, oldName, newName),
        element("div", { className: "difference" }, this.differenceIn(rows, unit)),
      ]),
      ...summary.warnings.map((warning) => alertOf("warning", warning)),
    ];
  }

  differenceIn(rows, unit) {
    const removed = rows.filter(([, recorded, recalculated]) => recorded !== null && recalculated === null).length;
    const added = rows.filter(([, recorded, recalculated]) => recorded === null && recalculated !== null).length;
    const both = rows.filter(([, recorded, recalculated]) => recorded !== null && recalculated !== null);
    const changed = both.filter(([, recorded, recalculated]) =>
      Math.abs(recorded - recalculated) > 1e-6 * Math.max(1, Math.abs(recorded), Math.abs(recalculated)));
    const largest = changed.reduce((most, [, old, recalculated]) => Math.max(most, Math.abs(old - recalculated)), 0);
    const amount = largest.toLocaleString(undefined, { maximumSignificantDigits: 4 }) + (unit ? ` ${unit}` : "");
    const differing = changed.length + removed + added;
    const compared = counted(both.length + removed + added, "hour");
    return [
      differing ? `${differing.toLocaleString()} of ${compared} differ` : `No difference in ${compared}`,
      changed.length ? `, by up to ${amount}.` : ".",
      removed ? ` Recorded but not recalculated: ${counted(removed, "hour")}.` : "",
      added ? ` Recalculated but not recorded: ${counted(added, "hour")}.` : "",
    ].join("");
  }

  chartOf(rows, unit, oldName, newName) {
    const [oldColour, newColour] = this.lineColours();
    const line = (name, column, color) => ({
      type: "line", id: name, name, color, showSymbol: rows.length === 1, sampling: "lttb",
      // So that each line shows through the other
      lineStyle: { width: 1.5, opacity: 0.5 },
      data: rows.map((row) => [row[0] * 1000, row[column]]),
    });
    return element("ha-chart-base", {
      hass: this.hass,
      height: "300px",
      data: [
        line(oldName, 1, oldColour),
        line(newName, 2, newColour),
      ],
      options: {
        xAxis: { type: "time" },
        yAxis: { type: "value", scale: true, name: unit ?? "" },
        grid: { top: 40, left: 8, right: 8, bottom: 8, containLabel: true },
        legend: { show: true, top: 0, right: 0 },
        tooltip: { trigger: "axis" },
      },
    });
  }

  /** The theme's primary and accent colours, or another in place of an accent that looks like the primary. */
  lineColours() {
    const recorded = this.rgbOf(`var(--primary-color, ${BLUE})`);
    const recalculated = [`var(--accent-color, ${ORANGE})`, ORANGE, BLUE].map((colour) => this.rgbOf(colour))
      .find((rgb) => Math.hypot(...rgb.map((value, index) => value - recorded[index])) >= LEAST_COLOUR_DIFFERENCE);
    return [recorded, recalculated].map((rgb) => `rgb(${rgb.join(", ")})`);
  }

  /** The chart can't read every kind of CSS colour, such as light-dark(), so the browser works it out. */
  rgbOf(colour) {
    const sample = element("span");
    sample.style.color = colour;
    this.page.shadowRoot.append(sample);
    const context = element("canvas", { width: 1, height: 1 }).getContext("2d");
    context.fillStyle = getComputedStyle(sample).color;
    sample.remove();
    context.fillRect(0, 0, 1, 1);
    return [...context.getImageData(0, 0, 1, 1).data.slice(0, 3)];
  }

  countsOf(heading, statistics) {
    const hours = ({ hours_overwritten: replaced, hours_added: added, hours_cleared: cleared }) => listed(
      [replaced.toLocaleString(), added && `${added.toLocaleString()} added`, cleared && `${cleared.toLocaleString()} cleared`]
        .filter(Boolean));
    return this.table([heading, "Hours", "5-minute rows", "States", "Later totals"], statistics.map((counts) => [
      this.nameOf(counts.statistic_id), hours(counts), counts.five_minute_rows, counts.states,
      this.shiftOf(counts.later_sums_shifted_by),
    ]));
  }
}

/** The decimal mark of Home Assistant's number format. */
const decimalMarkOf = ({ language, number_format: format } = {}) => {
  const mark = { comma_decimal: ".", quote_decimal: ".", decimal_comma: ",", space_comma: "," }[format];
  const formatter = new Intl.NumberFormat(format === "language" ? language : undefined);
  return mark ?? formatter.formatToParts(0.5).find(({ type }) => type === "decimal").value;
};

/** A number as a spreadsheet shows it, such as 1,234.5 or 1.234,5. NaN if it isn't one. */
function shownNumber(cell, decimalMark) {
  const text = (cell ?? "").replace(/[\s'’]/g, "");
  const marks = [...text].filter((character) => character === "," || character === ".");
  const last = marks.at(-1);
  // One mark before three digits, as in 1,000, can be either
  const isEither = marks.length === 1 && /^[-+]?[1-9]\d{0,2}[,.]\d{3}$/.test(text);
  const isRepeated = marks.length > 1 && marks.every((mark) => mark === last);
  const decimal = isEither ? decimalMark : isRepeated ? undefined : last;
  const [whole, fraction] = decimal ? text.split(decimal) : [text];
  if (/[,.]/.test(whole) && !/^[-+]?\d{1,3}([,.]\d{3})+$/.test(whole)) return NaN;
  const plain = whole.replace(/[,.]/g, "") + (fraction === undefined ? "" : `.${fraction}`);
  return plain ? Number(plain) : NaN;
}

class RemapTab extends PreviewedTab {
  name = "remap";
  title = "Remap";
  previewCommand = "preview_remap";
  sums = [];
  points = [{}, {}];
  unreadLines = [];

  get isReady() {
    return Boolean(this.statisticId);
  }

  subjectOf(run) {
    return run.inputs.statistic_id;
  }

  introduction() {
    return [
      element("h2", {}, "Convert a sensor's history"),
      element("div", { className: "note" },
        "Use this when a sensor's formula was wrong and you know the right value for some of the old ones. Pick the " +
        "sensor and list old values with their new ones. Values between two rows are converted in proportion. " +
        "A preview changes nothing."),
    ];
  }

  fillFrom(inputs) {
    this.statisticId = inputs.statistic_id;
    this.sums = inputs.sums ?? [];
    this.period = new Period(inputs);
    ({ points: this.points, unreadLines: this.unreadLines } = this.pointsIn(inputs.table));
    this.showForm();
  }

  inputs() {
    const points = this.points.filter((point) => !isEmpty(point.old) && !isEmpty(point.new));
    return {
      statistic_id: this.statisticId,
      table: points.sort((one, other) => one.old - other.old).map((point) => `${point.old},${point.new}`).join("\n"),
      ...(this.sums.length && { sums: this.sums }),
      ...this.period.inputs(this.hass.config.time_zone),
    };
  }

  problem() {
    const half = this.points.findIndex((point) => isEmpty(point.old) !== isEmpty(point.new));
    if (half >= 0) return `Row ${half + 1} of the table has only one of its two values.`;
    const whole = this.points.filter((point) => !isEmpty(point.old));
    return whole.length < 2 ? "The table needs at least two rows, each an old value and its new one." : null;
  }

  /** Two numbers on each line, as a spreadsheet copies them or as CSV. Headings hold no numbers. */
  pointsIn(text) {
    const separator = ["\t", ";"].find((candidate) => text.includes(candidate));
    const decimalMark = decimalMarkOf(this.hass.locale);
    const number = (cell) => (separator ? shownNumber(cell, decimalMark) : cell?.trim() ? Number(cell) : NaN);
    const points = [];
    const unreadLines = [];
    for (const line of text.split(/\r?\n/)) {
      const cells = line.split(separator ?? ",");
      const [old, converted] = cells.map(number);
      if (Number.isFinite(old) && Number.isFinite(converted)) points.push({ old, new: converted });
      else if (cells.some((cell) => /^\W*\d/.test(cell))) unreadLines.push(line);
    }
    return { points, unreadLines };
  }

  formFields() {
    return [
      this.selector("Sensor to convert", { statistic: {} }, this.statisticId,
        (id) => { this.statisticId = id || undefined; this.changed(); }),
      ...this.tableFields(),
      element("h2", {}, "Totals that follow this sensor"),
      element("div", { className: "note" }, "Totals that count its changes, such as the amount used or its cost."),
      this.selector("Totals", { statistic: { multiple: true } }, this.sums,
        (sums) => { this.sums = (sums ?? []).filter(Boolean); this.changed(); }),
      ...this.periodFields(),
      element("div", { className: "buttons" }, element("span"), this.previewButton()),
    ];
  }

  tableFields() {
    const number = (label, point, name) => this.selector(
      label, { number: { mode: "box", step: "any" } }, point[name], (value) => { point[name] = value; this.changed(); });
    const rows = element("div", { className: "content", id: "table", style: "padding: 0; gap: 8px" },
      ...this.points.map((point) => element("div", { className: "halves" },
        number("Old value", point, "old"), number("New value", point, "new"))));
    rows.addEventListener("paste", (event) => {
      const pasted = this.pointsIn(event.clipboardData.getData("text"));
      if (!pasted.points.length) return;
      event.preventDefault();
      event.stopPropagation();
      ({ points: this.points, unreadLines: this.unreadLines } = pasted);
      this.changed(true);
    }, true);
    return [
      element("h2", {}, "Old values and their new ones"),
      element("div", { className: "note" }, "You can paste two columns from a spreadsheet into any of these."),
      rows,
      ...this.unreadWarning(),
      element("div", { className: "buttons" },
        this.button("Add a row", () => { this.points.push({}); this.changed(true); }, { appearance: "plain" })),
    ];
  }

  /** Stays while the lines are typed in by hand, until it is dismissed. */
  unreadWarning() {
    if (!this.unreadLines.length) return [];
    const warning = alertOf("warning", "Left out of what you pasted, as each needs two numbers: " +
      this.unreadLines.map((line) => line.trim().replace(/\s+/g, " ")).join("; "));
    warning.dismissable = true;
    warning.addEventListener("alert-dismissed-clicked", () => { this.unreadLines = []; this.changed(true); });
    return [warning];
  }

  summaryOf(statistics) {
    const hours = statistics.reduce((sum, counts) => sum + counts.hours, 0);
    return hours ? `convert ${counted(hours, "hour")}` : "";
  }

  changesOf({ inputs, result }, written) {
    const outside = result.statistics.reduce((sum, counts) => sum + counts.values_outside_table, 0);
    const ended = Boolean(inputs.end);
    return [
      this.table(
        [written ? "Converted" : "Would be converted", "Hours", "5-minute rows", "States", "Outside the table", "Later totals"],
        result.statistics.map((counts) => [
          this.nameOf(counts.statistic_id), counts.hours, counts.five_minute_rows, counts.states,
          counts.values_outside_table, this.shiftOf(counts.later_sums_shifted_by),
        ])),
      ...(outside ? [alertOf("warning", `${counted(outside, "value")} outside the table ${written ? "were" : "would be"} ` +
        "set to the new value of the table's nearest row.")] : []),
      ...(written ? [alertOf("warning", (ended ? "" : "Change the sensor's formula now, as what it records from here on isn't " +
        "converted. ") + "Writing this again would convert the history a second time.")] : []),
    ];
  }
}

class BackupsTab extends Tab {
  name = "backups";
  title = "Backups";
  list = null;
  shown = BACKUPS_SHOWN;
  chosen = null;

  get isReady() {
    return Boolean(this.statisticId);
  }

  show() {
    super.show();
    this.readList();
  }

  receive(run, opened) {
    super.receive(run, opened);
    this.chosen = null;
  }

  runEnded() {
    this.readList();
  }

  async readList() {
    try {
      this.list = await this.hass.callWS({ type: "history_rewriter/backups", count: this.shown });
    } catch (error) {
      this.list = { error: error.message };
    }
    this.showOutcome();
  }

  formFields() {
    return [
      element("h2", {}, "Export a sensor's history"),
      element("div", { className: "note" }, "Saves it as a backup, which you can restore later. It changes nothing."),
      this.selector("Sensor", { statistic: {} }, this.statisticId,
        (id) => { this.statisticId = id || undefined; this.changed(); }),
      ...this.periodFields("All history, to the last whole hour", "at the last whole hour"),
      element("div", { className: "buttons" }, element("span"),
        this.startButton("Export", () => this.start("export", {
          statistic_id: this.statisticId, ...this.period.inputs(this.hass.config.time_zone),
        }), { id: "export" })),
    ];
  }

  outcomeOf(run) {
    return [
      ...(this.chosen ? this.confirmationOf(this.chosen) : run ? this.resultOf(run) : []),
      element("h2", {}, "Backups"),
      ...this.listFields(),
    ];
  }

  resultOf(run) {
    if (run.status === "failed") return this.failureOf(run);
    const { result } = run;
    return {
      undo: () => this.undoneOf(run),
      restore: () => [
        alertOf("success", `Restored. What was there before is saved as ${result.replaced}.`),
        this.backupCounts("Put back", result.restored),
      ],
      export: () => [
        alertOf("success", `Exported as ${result.backup}.`), this.backupCounts("Saved", [result.exported]),
      ],
    }[run.kind]();
  }

  confirmationOf({ file, command }) {
    const names = listed(file.statistics.map(({ statistic_id: id }) => this.nameOf(id)));
    const cancel = this.button("Cancel", () => { this.chosen = null; this.showOutcome(); }, { appearance: "plain" });
    const [title, note, label] = command === "undo"
      ? [`Undo the ${file.made_by} of ${names}?`, `It was made ${this.timeOf(file.made_at)}.`, "Undo"]
      : [`Restore ${names}?`, `The history from this period goes back to how it was ${this.timeOf(file.made_at)}. ` +
        "What is there now is saved as another backup first.", "Restore"];
    return [
      element("h2", {}, title),
      element("div", { className: "note" }, note),
      this.backupCounts("Would be put back", file.statistics),
      element("div", { className: "buttons" }, element("span"), cancel,
        this.button(label, () => this.start(command, { backup: file.name }), { id: "confirm", variant: "danger" })),
    ];
  }

  listFields() {
    const note = (text) => element("div", { className: "note" }, text);
    if (!this.list) return [note("Reading the backups")];
    if (this.list.error) return [alertOf("error", this.list.error)];
    const { folder, total, backups } = this.list;
    if (!backups.length) return [note(`There are none yet in ${folder}.`)];
    return [
      note(`In ${folder}, newest first.`),
      element("div", { className: "backups" },
        this.table(["Sensor", "Period", "Made", "By", ""], backups.map((file) => this.rowOf(file)), "text")),
      ...(total > backups.length ? [element("div", { className: "buttons" },
        note(`${backups.length.toLocaleString()} of ${total.toLocaleString()} shown.`),
        this.button("Show more", () => { this.shown += BACKUPS_SHOWN; this.readList(); }, { appearance: "plain" }))] : []),
    ];
  }

  rowOf(file) {
    if (file.error) return [file.name, file.error, "", "", ""];
    const [first] = file.statistics;
    const canUndo = file.made_by && !file.undone;
    const madeBy = { rewrite: "Rewrite", remap: "Remap" }[file.made_by] ?? "Export or restore";
    const command = canUndo ? "undo" : "restore";
    const choose = () => { this.chosen = { file, command }; this.showOutcome(); };
    return [
      element("span", { title: file.name }, listed(file.statistics.map(({ statistic_id: id }) => this.nameOf(id)))),
      `${this.timeOf(first.period_start)} to ${this.timeOf(first.period_end)}`,
      this.timeOf(file.made_at),
      file.undone ? `${madeBy}, undone` : madeBy,
      this.button(canUndo ? "Undo" : "Restore", choose, { appearance: "plain", size: "small" }),
    ];
  }

  timeOf(time) {
    return new Date(time).toLocaleString(this.hass.locale?.language, {
      dateStyle: "medium", timeStyle: "short", timeZone: this.hass.config.time_zone,
    });
  }
}

// From 2027.1, Home Assistant loads its selectors when something needs them, such as a card's editor.
async function loadSelector() {
  if (customElements.get("ha-selector") || !window.loadCardHelpers) return;
  const { createCardElement } = await window.loadCardHelpers();
  const card = createCardElement({ type: "entities", entities: [] }).localName;
  await customElements.whenDefined(card);
  await customElements.get(card).getConfigElement();
}

class HistoryRewriterPage extends HTMLElement {
  latest = undefined;
  #hass;
  #narrow = false;
  #tabs = [];
  #active;
  #tabChosen = false;
  #navigation;
  #main;
  #unsubscribe;
  #menuButton;

  get hass() {
    return this.#hass;
  }

  set hass(hass) {
    this.#hass = hass;
    this.shadowRoot?.querySelectorAll("ha-selector, ha-menu-button, ha-chart-base").forEach((child) => {
      child.hass = hass;
    });
  }

  set narrow(narrow) {
    this.#narrow = narrow;
    if (this.#menuButton) this.#menuButton.narrow = narrow;
  }

  connectedCallback() {
    if (!this.shadowRoot) this.#build();
    this.#unsubscribe = this.#hass.connection.subscribeMessage(
      (run) => this.#receive(run), { type: "history_rewriter/subscribe" },
    );
    this.#unsubscribe.catch((error) => this.#active.refuse(error.message));
  }

  disconnectedCallback() {
    this.#unsubscribe?.then((unsubscribe) => unsubscribe()).catch(() => {});
  }

  #build() {
    this.attachShadow({ mode: "open" });
    this.#tabs = [new RecalculateTab(this), new RemapTab(this), new BackupsTab(this)];
    this.#menuButton = element("ha-menu-button", { hass: this.#hass, narrow: this.#narrow });
    this.#main = element("main");
    this.#navigation = element("nav", { role: "tablist" }, ...this.#tabs.map((tab) => {
      const button = element("button", { type: "button", role: "tab" }, tab.title);
      button.addEventListener("click", () => {
        this.#tabChosen = true;
        this.#show(tab);
      });
      return button;
    }));
    this.shadowRoot.append(
      element("style", { textContent: STYLE }),
      element("header", {}, this.#menuButton, "History Rewriter"),
      this.#navigation,
      ...(this.panel?.config?.warning ? [alertOf("warning", this.panel.config.warning)] : []),
      this.#main,
    );
    this.#show(this.#tabs[0]);
    loadSelector().catch((error) => console.error("History Rewriter couldn't load ha-selector", error));
    this.#reportMissingElements();
  }

  #show(tab) {
    this.#active = tab;
    this.#tabs.forEach((each, index) => {
      this.#navigation.children[index].setAttribute("aria-selected", String(each === tab));
    });
    this.#main.replaceChildren(element("ha-card", {}, tab.form), element("ha-card", {}, tab.outcome));
    tab.show();
  }

  #receive(run) {
    const opened = this.latest === undefined;
    const finished = this.latest?.status === "running" && run?.status !== "running";
    this.latest = run;
    if (run) {
      const tab = this.#tabs.find(({ name }) => name === run.tab);
      tab.receive(run, opened);
      if (opened && !this.#tabChosen && tab !== this.#active) {
        this.#show(tab);
        return;
      }
    }
    this.#active.showOutcome();
    if (finished) this.#active.runEnded();
  }

  async #reportMissingElements() {
    await Promise.race([
      Promise.all(HOME_ASSISTANT_ELEMENTS.map((name) => customElements.whenDefined(name))),
      new Promise((resolve) => setTimeout(resolve, ELEMENTS_TIMEOUT)),
    ]);
    const missing = HOME_ASSISTANT_ELEMENTS.filter((name) => !customElements.get(name));
    if (missing.length) {
      this.shadowRoot.querySelector("header").after(element("p", { className: "content" },
        `This version of Home Assistant doesn't give this page ${missing.join(", ")}, so parts of it won't show. ` +
        "The actions under Developer tools still work. Look for an update of History Rewriter."));
    }
  }
}

customElements.define("history-rewriter-page", HistoryRewriterPage);
