// The sidebar page. It is built from Home Assistant's own elements, which custom pages aren't promised.
const HOME_ASSISTANT_ELEMENTS = [
  "ha-alert", "ha-button", "ha-card", "ha-chart-base", "ha-code-editor", "ha-menu-button", "ha-selector",
];
const ELEMENTS_TIMEOUT = 10000;
const FIELD_HEADINGS = { state: "State", sum: "Running total, which the Energy dashboard reads" };

const STYLE = `
  :host { display: block; min-height: 100vh; background: var(--primary-background-color);
    color: var(--primary-text-color); font-family: var(--ha-font-family-body, Roboto, sans-serif); }
  header { display: flex; align-items: center; gap: 8px; height: var(--header-height, 56px); padding: 0 12px;
    font-size: 20px; background: var(--app-header-background-color); color: var(--app-header-text-color);
    border-bottom: 1px solid var(--divider-color); }
  main { display: grid; grid-template-columns: minmax(0, 440px) minmax(0, 1fr); gap: 16px; padding: 16px;
    max-width: 1400px; align-items: start; }
  @media (max-width: 1000px) { main { grid-template-columns: minmax(0, 1fr); } }
  .content { display: grid; grid-template-columns: minmax(0, 1fr); gap: 16px; padding: 16px; }
  .pair { display: grid; grid-template-columns: minmax(0, 1fr) 150px; gap: 8px; align-items: end; }
  .buttons { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; justify-content: flex-end; }
  .buttons > :first-child { margin-right: auto; }
  h2 { font-size: 16px; font-weight: 500; margin: 0; }
  pre { margin: 0; padding: 12px; white-space: pre-wrap; overflow-wrap: anywhere; font-size: 13px; border-radius: 8px;
    background: var(--secondary-background-color); }
  table { border-collapse: collapse; width: 100%; font-size: 14px; }
  th, td { padding: 8px 4px; text-align: right; border-bottom: 1px solid var(--divider-color); }
  th:first-child, td:first-child { text-align: left; }
  th { font-weight: 500; color: var(--secondary-text-color); }
  progress { width: 100%; accent-color: var(--primary-color); }
  .note { color: var(--secondary-text-color); font-size: 14px; }
  .scroll { overflow-x: auto; }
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

class HistoryRewriterPage extends HTMLElement {
  #hass;
  #narrow = false;
  #sensor;
  #wholeHistory = true;
  #from = {};
  #to = {};
  #configured;
  #edited;
  #fixedValues = [];
  #run = null;
  #confirming = false;
  #shownAsCurrent;
  #unsubscribe;
  #form;
  #outcome;
  #menuButton;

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

  async connectedCallback() {
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
      this.#form = element("div", { className: "content" });
      this.#outcome = element("div", { className: "content" });
      this.#menuButton = element("ha-menu-button", { hass: this.#hass, narrow: this.#narrow });
      this.shadowRoot.append(
        element("style", { textContent: STYLE }),
        element("header", {}, this.#menuButton, "History Rewriter"),
        element("main", {}, element("ha-card", {}, this.#form), element("ha-card", {}, this.#outcome)),
      );
      this.#showForm();
      this.#showOutcome();
      this.#reportMissingElements();
    }
    const unsubscribe = this.#hass.connection.subscribeMessage(
      (run) => this.#receive(run), { type: "history_rewriter/subscribe" },
    );
    this.#unsubscribe = unsubscribe;
    unsubscribe.catch((error) => this.#outcome.prepend(alertOf("error", error.message)));
  }

  disconnectedCallback() {
    this.#unsubscribe?.then((unsubscribe) => unsubscribe()).catch(() => {});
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

  #receive(run) {
    const opened = this.#run === null && !this.#sensor;
    this.#run = run;
    this.#confirming = false;
    if (opened && run?.inputs) this.#fillFrom(run.inputs);
    if (run?.missing_inputs && run.inputs.entity_id === this.#sensor) {
      const known = this.#fixedValues.map(({ entityId }) => entityId);
      this.#fixedValues.push(...run.missing_inputs.filter((id) => !known.includes(id)).map((entityId) => ({ entityId })));
      this.#showForm();
    }
    this.#showOutcome();
  }

  #fillFrom({ entity_id, template, start, end, settings }) {
    const parts = (time) => {
      const [date, clock] = (time ?? "").split("T");
      return time ? { date, time: clock.slice(0, 8) } : {};
    };
    this.#wholeHistory = !start && !end;
    [this.#from, this.#to] = [parts(start), parts(end)];
    this.#fixedValues = Object.entries(settings ?? {}).map(([entityId, value]) => ({ entityId, value }));
    this.#chooseSensor(entity_id, template);
  }

  async #chooseSensor(entityId, edited) {
    this.#sensor = entityId;
    this.#configured = undefined;
    this.#edited = edited;
    this.#changed(true);
    if (!entityId) return;
    let configured;
    try {
      configured = { text: await this.#hass.callWS({ type: "history_rewriter/definition", entity_id: entityId }) };
    } catch (error) {
      configured = { error: error.message };
    }
    if (this.#sensor !== entityId) return;
    this.#configured = configured;
    this.#showForm();
  }

  #inputs() {
    const time = ({ date, time: clock }) => (date ? `${date}T${clock ?? "00:00:00"}` : undefined);
    const [start, end] = this.#wholeHistory ? [] : [time(this.#from), time(this.#to)];
    const settings = this.#fixedValues.filter(({ entityId, value }) => entityId && (value ?? "") !== "");
    return {
      entity_id: this.#sensor,
      ...(this.#edited !== undefined && { template: this.#edited }),
      ...(start && { start }),
      ...(end && { end }),
      ...(settings.length && {
        settings: Object.fromEntries(settings.map(({ entityId, value }) => [entityId, value])),
      }),
    };
  }

  #isOfThisForm(run) {
    const comparable = (inputs) => JSON.stringify(Object.entries(inputs).sort());
    return comparable(run.inputs) === comparable(this.#inputs());
  }

  #changed(rebuildForm = false) {
    if (rebuildForm) this.#showForm();
    // Drawing the chart again at every key typed would be slow
    if (!this.#confirming && this.#run?.inputs && this.#isOfThisForm(this.#run) === this.#shownAsCurrent) return;
    this.#confirming = false;
    this.#showOutcome();
  }

  #selector(label, selector, value, change) {
    const field = element("ha-selector", { hass: this.#hass, label, selector, value, required: false });
    field.addEventListener("value-changed", (event) => {
      event.stopPropagation();
      field.value = event.detail.value;
      change(event.detail.value);
    });
    return field;
  }

  #button(label, click, properties = {}) {
    const button = element("ha-button", properties, label);
    button.addEventListener("click", click);
    return button;
  }

  #showForm() {
    this.#form.replaceChildren(
      this.#selector(
        "Template sensor", { entity: { filter: { domain: "sensor", integration: "template" } } }, this.#sensor,
        (entityId) => { this.#fixedValues = []; this.#chooseSensor(entityId || undefined); },
      ),
      this.#selector(
        "Period", { select: { mode: "list", options: [
          { value: "whole", label: "All history, up to now" }, { value: "part", label: "Part of it" },
        ] } }, this.#wholeHistory ? "whole" : "part",
        (choice) => { this.#wholeHistory = choice === "whole"; this.#changed(true); },
      ),
      ...(this.#wholeHistory ? [] : [
        this.#timeFields("From", this.#from),
        this.#timeFields("To", this.#to),
        element("div", { className: "note" }, "Without a From date, it starts at the first hour. Without a To date, it ends now. " +
          `Times are in Home Assistant's time zone, ${this.#hass.config.time_zone}.`),
      ]),
      ...this.#definitionFields(),
      ...this.#fixedValueFields(),
      element("div", { className: "buttons" },
        this.#definitionButton(),
        this.#button("Preview", () => this.#start({ type: "history_rewriter/preview", ...this.#inputs() }), {
          id: "preview", disabled: !this.#sensor || this.#run?.status === "running",
        })),
    );
  }

  #timeFields(label, moment) {
    return element("div", { className: "pair" },
      this.#selector(label, { date: {} }, moment.date, (date) => { moment.date = date; this.#changed(); }),
      this.#selector("On the hour", { time: { no_second: true } }, moment.time ?? "00:00:00",
        (time) => { moment.time = time; this.#changed(); }));
  }

  #definitionFields() {
    if (!this.#sensor) return [];
    if (this.#edited !== undefined) {
      const editor = element("ha-code-editor", { hass: this.#hass, mode: "yaml", value: this.#edited });
      editor.addEventListener("value-changed", (event) => {
        event.stopPropagation();
        this.#edited = event.detail.value;
        this.#changed();
      });
      return [
        element("h2", {}, "Definition to try"), editor,
        element("div", { className: "note" }, "This doesn't change the sensor's own definition."),
      ];
    }
    if (!this.#configured) return [element("div", { className: "note" }, "Reading the sensor's definition")];
    if (this.#configured.error) return [alertOf("error", this.#configured.error)];
    return [
      element("h2", {}, "Definition"),
      element("div", { className: "note" }, "The one saved in your configuration now"),
      element("pre", { id: "definition", textContent: this.#configured.text }),
    ];
  }

  #definitionButton() {
    if (this.#edited !== undefined) {
      return this.#button("Use the saved one", () => {
        this.#edited = undefined;
        this.#fixedValues = [];
        this.#changed(true);
      }, { appearance: "plain" });
    }
    if (!this.#configured?.text) return element("span");
    return this.#button("Try a different one", () => {
      this.#edited = this.#configured.text;
      this.#changed(true);
    }, { appearance: "plain" });
  }

  #fixedValueFields() {
    if (this.#edited === undefined && !this.#fixedValues.length) return [];
    return [
      element("h2", {}, "Values to hold for the whole period"),
      ...this.#fixedValues.map((fixed) => element("div", { className: "pair" },
        this.#selector("Entity", { entity: {} }, fixed.entityId, (id) => { fixed.entityId = id; this.#changed(); }),
        this.#selector("Value", { text: {} }, fixed.value ?? "", (value) => { fixed.value = value; this.#changed(); }))),
      element("div", { className: "buttons" },
        this.#button("Add a value", () => { this.#fixedValues.push({}); this.#changed(true); }, { appearance: "plain" })),
    ];
  }

  async #start(message) {
    this.#confirming = false;
    try {
      await this.#hass.callWS(message);
    } catch (error) {
      this.#showOutcome();
      this.#outcome.prepend(alertOf("error", error.message));
    }
  }

  #showOutcome() {
    this.#shownAsCurrent = this.#run?.inputs && this.#isOfThisForm(this.#run);
    this.#outcome.replaceChildren(...this.#outcomeOf(this.#run));
    this.#form.querySelector("#preview").disabled = !this.#sensor || this.#run?.status === "running";
  }

  #outcomeOf(run) {
    if (!run) {
      return [
        element("h2", {}, "Fix a sensor's history"),
        element("div", { className: "note" },
          "Pick a template sensor you have changed, then preview what its history would have been with its " +
          "definition now. A preview changes nothing."),
      ];
    }
    if (run.status === "running") return this.#progressOf(run);
    if (run.status === "failed") return this.#failureOf(run);
    if (run.kind === "undo") {
      return [
        alertOf("success", "Undone: the history is back as it was."),
        this.#table(["Put back", "Hours", "5-minute rows", "States"], run.result.restored.map((restored) => [
          this.#nameOf(restored.statistic_id), restored.hours, restored.five_minute_rows, restored.states,
        ])),
      ];
    }
    return run.kind === "write" ? this.#writtenOf(run) : this.#previewOf(run);
  }

  #progressOf({ kind, progress, inputs }) {
    const doing = { preview: "Previewing", write: "Writing", undo: "Undoing" }[kind];
    const bar = element("progress", progress ? { max: progress.hours, value: progress.hours_done } : {});
    return [
      element("h2", {}, inputs ? `${doing}: ${this.#nameOf(inputs.entity_id)}` : doing),
      bar,
      element("div", { className: "note" },
        (progress ? `${progress.hours_done.toLocaleString()} of ${counted(progress.hours, "hour")} recalculated. ` : "") +
        "You can leave this page: the run goes on."),
    ];
  }

  #failureOf({ kind, error, missing_inputs: missingInputs }) {
    const what = { preview: "The preview failed", write: "Nothing was written", undo: "Nothing was undone" }[kind];
    return [
      element("h2", {}, what),
      alertOf("error", missingInputs
        ? `The definition reads ${missingInputs.join(", ")}, which Home Assistant has no value for. ` +
          "Enter the value to use on the left, then preview again."
        : error),
    ];
  }

  #previewOf(run) {
    const { result } = run;
    const current = this.#isOfThisForm(run);
    return [
      element("h2", {}, `Preview of ${this.#nameOf(run.inputs.entity_id)}: nothing written yet`),
      ...this.#comparisonOf(result),
      this.#countsOf("Would be replaced", result.statistics),
      ...result.refusals.map((refusal) => alertOf("error", `This can't be written. ${refusal}`)),
      ...(result.refusals.length ? [] : [current ? this.#writeButtons(run) : element("div", { className: "note" },
        "The fields have changed since this preview. Preview again to write.")]),
    ];
  }

  #writeButtons(run) {
    if (!this.#confirming) {
      return element("div", { className: "buttons" },
        element("span", { className: "note" }, "A backup is made first, so you can undo it."),
        this.#button("Write to history", () => { this.#confirming = true; this.#showOutcome(); }, { id: "write" }));
    }
    const total = (name) => run.result.statistics.reduce((sum, counts) => sum + counts[name], 0);
    const changes = [["replace", "hours_overwritten"], ["add", "hours_added"], ["clear", "hours_cleared"]]
      .filter(([, name]) => total(name)).map(([verb, name]) => `${verb} ${counted(total(name), "hour")}`);
    return element("div", { className: "buttons" },
      element("strong", {}, `Write to history: ${changes.join(", ") || "recent states only"}?`),
      this.#button("Cancel", () => { this.#confirming = false; this.#showOutcome(); }, { appearance: "plain" }),
      this.#button("Write", () => this.#start({ type: "history_rewriter/write", preview: run.id }), {
        id: "confirm", variant: "danger",
      }));
  }

  #writtenOf(run) {
    const { result } = run;
    return [
      alertOf("success", `The history of ${this.#nameOf(run.inputs.entity_id)} is written.`),
      ...this.#comparisonOf(result, "Before", "Now"),
      this.#countsOf("Replaced", result.statistics),
      element("div", { className: "buttons" },
        element("span", { className: "note" }, `Backup: ${result.backup}`),
        this.#button("Undo", () => this.#start({ type: "history_rewriter/undo", backup: result.backup }), {
          id: "undo", appearance: "plain",
        })),
    ];
  }

  #comparisonOf({ charts, summary, unit }, oldName = "Recorded", newName = "Recalculated") {
    return [
      ...Object.entries(charts).flatMap(([field, rows]) => [
        ...(FIELD_HEADINGS[field] ? [element("h2", {}, FIELD_HEADINGS[field])] : []),
        this.#chartOf(rows, unit, oldName, newName),
        element("div", { className: "difference" }, this.#differenceIn(rows, unit)),
      ]),
      ...summary.warnings.map((warning) => alertOf("warning", warning)),
    ];
  }

  #differenceIn(rows, unit) {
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

  #chartOf(rows, unit, oldName, newName) {
    const colour = (name) => getComputedStyle(this).getPropertyValue(name).trim();
    const line = (name, column, color) => ({
      type: "line", id: name, name, color, showSymbol: rows.length === 1, sampling: "lttb", lineStyle: { width: 1.5 },
      data: rows.map((row) => [row[0] * 1000, row[column]]),
    });
    return element("ha-chart-base", {
      hass: this.#hass,
      height: "300px",
      data: [
        line(oldName, 1, colour("--secondary-text-color") || "#727272"),
        line(newName, 2, colour("--primary-color") || "#009ac7"),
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

  #countsOf(heading, statistics) {
    const hours = ({ hours_overwritten: replaced, hours_added: added, hours_cleared: cleared }) =>
      [replaced.toLocaleString(), added && `${added.toLocaleString()} added`, cleared && `${cleared.toLocaleString()} cleared`]
        .filter(Boolean).join(", ");
    return this.#table([heading, "Hours", "5-minute rows", "States", "Later totals"], statistics.map((counts) => [
      this.#nameOf(counts.statistic_id), hours(counts), counts.five_minute_rows, counts.states,
      counts.later_sums_shifted_by ? `shifted by ${Number(counts.later_sums_shifted_by.toPrecision(6))}` : "unchanged",
    ]));
  }

  #table(headings, rows) {
    const cells = (tag, values) => element("tr", {}, ...values.map((value) =>
      element(tag, {}, typeof value === "number" ? value.toLocaleString() : value ?? "0")));
    return element("div", { className: "scroll" },
      element("table", {}, cells("th", headings), ...rows.map((row) => cells("td", row))));
  }

  #nameOf(statisticId) {
    return this.#hass.states[statisticId]?.attributes.friendly_name ?? statisticId;
  }
}

customElements.define("history-rewriter-page", HistoryRewriterPage);
