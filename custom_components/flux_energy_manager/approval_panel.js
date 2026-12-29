/* Same-origin HA panel. The shell receives no approval credentials. */
const COPY = {
  en: {
    fences: "Persistent safety locks", inspect: "Inspect lock", resolve: "Clear verified lock",
    fenceDenied: "The physical target, independent feedback or command queue could not be verified.",
    fenceResolved: "Lock cleared. Any previous approval has been discarded.",
    fenceReady: "The target is idle and the command queue is empty. Clear this lock?",
    unclear: "Outcome unclear", reserved: "Outstanding reservation", dispatch_started: "Dispatch recorded",
    source: "Source", heuristic: "Current heuristic plan", run_end: "Estimated run ends",
    effect: "Estimated energy", grid: "grid import", pv: "PV used", blocked: "Recommendation blocked",
    future_start: "Future start. Open a new recommendation near the start time.",
    shared_budget_reserved: "The shared grid budget is already reserved by a simulation.",
    meter_identity_unverified: "The grid meter identity could not be verified.",
    meter_scope_ambiguous: "The Flux entries cannot be assigned to one verified grid connection.",
    target_identity_unverified: "The physical target could not be verified.",
    device_idle_unverified: "Fresh readings could not confirm that the device is idle.",
    quarter_data_unavailable: "Live grid readings or quarter-hour accounting are unavailable.",
    precision_budget_unverified: "The precision grid budget could not be verified.",
    battery_below_reserve: "The battery is below its configured reserve.",
    battery_data_unavailable: "Battery readings or sign convention could not be verified.",
    grid_sign_unverified: "The grid power direction could not be verified.",
    power_balance_inconsistent: "The grid, PV, battery or household readings disagree.",
    pv_or_house_data_unavailable: "Fresh PV or household measurements are unavailable.",
    no_grid_safe_window: "The current plan has no grid-safe slot for this device.",
    plan_size_limit: "This plan is too large for the simulation.",
    plan_unverified: "The independent plan check failed.",
    profile_changed: "The device profile changed. Open a new recommendation.",
    plan_changed: "The plan inputs changed. Open a new recommendation.",
    journal_fence: "An unresolved journal entry prevents confirmation.",
    title: "Flux approval simulation", intro: "Confirming a simulation cannot start a device.",
    choose: "Select a device profile", preview: "Open simulation", target: "Target",
    action: "Action", switch_on: "Switch on", start: "Start window opens", end: "Start window closes",
    expires: "Expires", status: "Status", confirm: "Confirm simulation", decline: "Decline",
    recommended: "Awaiting your decision", simulated: "Simulation confirmed. No device action.",
    declined: "Declined", expired: "Expired", replaced: "Recommendation discarded",
    unavailable: "This simulation is unavailable. It may have expired or belong to another session.",
    noProfiles: "No read-only profiles with a verified switch and feedback binding are available.",
  },
  de: {
    fences: "Dauerhafte Sicherheitssperren", inspect: "Sperre prüfen", resolve: "Geprüfte Sperre klären",
    fenceDenied: "Physisches Ziel, unabhängige Rückmeldung oder Auftragswarteschlange konnten nicht verifiziert werden.",
    fenceResolved: "Sperre geklärt. Frühere Freigaben wurden verworfen.",
    fenceReady: "Das Gerät steht still und die Auftragswarteschlange ist leer. Diese Sperre klären?",
    unclear: "Ausgang unklar", reserved: "Offene Reservierung", dispatch_started: "Ausführungsbeginn gespeichert",
    source: "Herkunft", heuristic: "Aktueller heuristischer Plan", run_end: "Voraussichtliches Laufzeitende",
    effect: "Geschätzte Energie", grid: "Netzbezug", pv: "genutzte PV-Energie", blocked: "Empfehlung gesperrt",
    future_start: "Späterer Start. Öffne zeitnah zum Start eine neue Empfehlung.",
    shared_budget_reserved: "Eine Simulation reserviert bereits das gemeinsame Netzbudget.",
    meter_identity_unverified: "Der Netz-Messpunkt konnte nicht eindeutig geprüft werden.",
    meter_scope_ambiguous: "Die Flux-Einträge lassen sich keinem gemeinsamen geprüften Netzanschluss zuordnen.",
    target_identity_unverified: "Das physische Ziel konnte nicht eindeutig geprüft werden.",
    device_idle_unverified: "Aktuelle Messungen konnten den Gerätestillstand nicht bestätigen.",
    quarter_data_unavailable: "Aktuelle Netzmesswerte oder das Viertelstundenbudget fehlen.",
    precision_budget_unverified: "Das Präzisions-Netzbudget konnte nicht verifiziert werden.",
    battery_below_reserve: "Der Ladezustand liegt unter der eingestellten Batteriereserve.",
    battery_data_unavailable: "Batteriemesswerte oder Vorzeichen konnten nicht geprüft werden.",
    grid_sign_unverified: "Die Richtung der Netzleistung konnte nicht geprüft werden.",
    power_balance_inconsistent: "Netz-, PV-, Batterie- oder Hausmesswerte widersprechen sich.",
    pv_or_house_data_unavailable: "Aktuelle PV- oder Hausverbrauchsmesswerte fehlen.",
    no_grid_safe_window: "Der aktuelle Plan enthält kein netzverträgliches Fenster für dieses Gerät.",
    plan_size_limit: "Dieser Plan ist zu groß für die Simulation.",
    plan_unverified: "Die unabhängige Planprüfung ist fehlgeschlagen.",
    profile_changed: "Das Geräteprofil wurde geändert. Öffne eine neue Empfehlung.",
    plan_changed: "Die Planungsdaten haben sich geändert. Öffne eine neue Empfehlung.",
    journal_fence: "Ein ungeklärter Journaleintrag sperrt die Bestätigung.",
    title: "Flux-Freigabesimulation", intro: "Eine Bestätigung in der Simulation kann kein Gerät starten.",
    choose: "Geräteprofil auswählen", preview: "Simulation öffnen", target: "Ziel",
    action: "Aktion", switch_on: "Einschalten", start: "Startfenster ab", end: "Startfenster bis",
    expires: "Gültig bis", status: "Status", confirm: "Simulation bestätigen", decline: "Ablehnen",
    recommended: "Entscheidung ausstehend", simulated: "Simulation bestätigt. Keine Geräteaktion.",
    declined: "Abgelehnt", expired: "Abgelaufen", replaced: "Empfehlung verworfen",
    unavailable: "Die Simulation ist nicht verfügbar. Sie ist möglicherweise abgelaufen oder einer anderen Sitzung zugeordnet.",
    noProfiles: "Keine lesenden Profile mit geprüfter Schalter- und Rückmeldezuordnung verfügbar.",
  },
};

class FluxApprovalPanel extends HTMLElement {
  set hass(value) {
    this._hass = value;
    if (!this._started && this.isConnected) this.load();
  }

  connectedCallback() {
    if (this._hass && !this._started) this.load();
  }

  element(tag, text, parent = this) {
    const node = document.createElement(tag);
    node.textContent = text;
    parent.append(node);
    return node;
  }

  call(command, values = {}) {
    return this._hass.callWS({type: `flux_energy_manager/approval_${command}`, ...values});
  }

  shell() {
    this.replaceChildren();
    this.style.cssText = "display:block;max-width:42rem;margin:auto;padding:1.5rem;color:var(--primary-text-color)";
    this.copy = this._hass.language?.toLowerCase().startsWith("de") ? COPY.de : COPY.en;
    this.element("h1", this.copy.title);
    this.element("p", this.copy.intro);
  }

  failed() {
    this.shell();
    this.element("p", this.copy.unavailable).setAttribute("role", "alert");
  }

  async load() {
    this._started = true;
    this.shell();
    const params = new URLSearchParams(location.search);
    if (location.pathname === "/flux-history" || location.pathname.startsWith("/flux-history/")) {
      this.renderHistory();
      return;
    }
    const recommendation = params.get("recommendation");
    const request = params.get("request");
    try {
      if (recommendation) {
        this.render(await this.call("mobile", {recommendation_id: recommendation}));
        return;
      }
      if (request) {
        this.render(await this.call("detail", {operation_id: request}));
        return;
      }
      this.renderFences(await this.call("fences"));
      const profiles = await this.call("list");
      if (!profiles.length) {
        this.element("p", this.copy.noProfiles);
        return;
      }
      const label = this.element("label", this.copy.choose + " ");
      const select = this.element("select", "", label);
      profiles.forEach((profile, index) => {
        this.element("option", profile.name, select).value = index;
      });
      const button = this.element("button", this.copy.preview);
      button.onclick = async () => {
        button.disabled = true;
        try {
          const {entry_id, profile_id} = profiles[Number(select.value)];
          const created = await this.call("create", {entry_id, profile_id});
          if (created.blocker) {
            this.element("p", this.copy[created.blocker] ?? this.copy.blocked).setAttribute("role", "alert");
            button.disabled = false;
            return;
          }
          this.render(await this.call("detail", {operation_id: created.operation_id}));
        } catch {
          this.failed();
        }
      };
    } catch {
      this.failed();
    }
  }

  renderHistory() {
    const language = this._hass.language?.toLowerCase().startsWith("de") ? "de" : "en";
    const de = language === "de";
    const labels = de
      ? {month: "Monatshistorie", original_peak: "Historische Spitze", costs: "Kosten", present: "Vorhanden", damaged: "Beschädigt", registered: "Registriert", pending: "Ausstehend", quarantined: "Quarantäne"}
      : {month: "Monthly history", original_peak: "Historical peak", costs: "Costs", present: "Present", damaged: "Damaged", registered: "Registered", pending: "Pending", quarantined: "Quarantined"};
    this.replaceChildren();
    this.element("h1", de ? "Flux-Historie" : "Flux history");
    const target = this.element("input", "", this.element("label", de ? "Ziel-Entry-ID " : "Target entry ID "));
    const source = this.element("input", "", this.element("label", de ? "Quell-Entry-ID " : "Source entry ID "));
    const action = this.element("select", "", this.element("label", de ? "Vorgang " : "Action "));
    const actions = de
      ? [["inventory", "Inventar"], ["initialize", "Neue Historie"], ["restore", "Wiederherstellen"], ["delete_preview", "Löschvorschau"], ["delete_status", "Löschstatus"]]
      : [["inventory", "Inventory"], ["initialize", "New history"], ["restore", "Restore"], ["delete_preview", "Review deletion"], ["delete_status", "Deletion status"]];
    for (const [value, label] of actions) {
      this.element("option", label, action).value = value;
    }
    const preview = this.element("button", de ? "Prüfen" : "Review");
    const confirm = this.element("button", de ? "Bestätigen" : "Confirm");
    const message = this.element("p", "");
    message.setAttribute("role", "status");
    const details = this.element("dl", "");
    let pending = null;
    let revision = 0;
    const invalidate = () => {
      revision += 1;
      pending = null;
      confirm.disabled = true;
      confirm.textContent = de ? "Bestätigen" : "Confirm";
      details.replaceChildren();
    };
    for (const field of [target, source, action]) field.addEventListener("input", invalidate);
    invalidate();
    const call = request => this._hass.callWS({type: "flux_energy_manager/history", language, ...request});
    const display = result => {
      message.textContent = result.message;
      if (result.uuid) {
        this.element("dt", de ? "Installations-UUID" : "Installation UUID", details);
        this.element("dd", result.uuid, details);
      }
      if (result.catalogue_status) {
        this.element("dt", de ? "Katalogstatus" : "Catalogue status", details);
        this.element("dd", labels[result.catalogue_status] ?? result.catalogue_status, details);
      }
      for (const [role, state] of Object.entries(result.legacy_sources ?? {})) {
        this.element("dt", labels[role] ?? role, details);
        this.element("dd", labels[state] ?? state, details);
      }
      for (const [role, range] of Object.entries(result.objects ?? {})) {
        this.element("dt", labels[role] ?? role, details);
        this.element("dd", [range.from, range.through].filter(Boolean).join(" – ") || "—", details);
      }
      if (Number.isInteger(result.generation)) {
        this.element("dt", "Generation", details);
        this.element("dd", String(result.generation), details);
      }
      const deletionScope = de
        ? {exclusive_meters: "Exklusive Messstellen", exclusive_tariffs: "Exklusive Tarife", shared_meters: "Geteilte Messstellen"}
        : {exclusive_meters: "Exclusive meters", exclusive_tariffs: "Exclusive tariffs", shared_meters: "Shared meters"};
      for (const [field, label] of Object.entries(deletionScope)) {
        if (Number.isInteger(result[field])) {
          this.element("dt", label, details);
          this.element("dd", String(result[field]), details);
        }
      }
      if (result.excluded?.length) {
        const excluded = de
          ? {legacy: "Altbestände", safety: "Safety-Journal", recorder: "Recorder", backups: "Backups",
             shared_precision: "Messhistorie", precision_tariffs: "Präzisionstarife"}
          : {legacy: "Legacy records", safety: "Safety journal", recorder: "Recorder", backups: "Backups",
             shared_precision: "Meter history", precision_tariffs: "Precision tariffs"};
        this.element("dt", de ? "Ausgeschlossen" : "Excluded", details);
        this.element("dd", result.excluded.map(key => excluded[key] ?? key).join(", "), details);
      }
      if (result.baseline) {
        this.element("dt", de ? "Zählerbaseline" : "Counter baseline", details);
        this.element("dd", result.baseline === "present" ? (de ? "Vorhanden" : "Present") : (de ? "Nicht gesetzt" : "Unset"), details);
      }
    };
    preview.onclick = async () => {
      invalidate();
      const requestRevision = revision;
      preview.disabled = true;
      const request = {action: action.value, entry_id: target.value.trim()};
      if (action.value === "restore") request.source = source.value.trim();
      try {
        const result = await call(request);
        if (revision !== requestRevision || request.entry_id !== target.value.trim() || request.action !== action.value
            || (request.action === "restore" && request.source !== source.value.trim())) return;
        display(result);
        if (request.action === "delete_preview") {
          if (result.status === "deletion_preview" && typeof result.preview_ref === "string" && result.preview_ref) {
            pending = {action: "delete_confirm", entry_id: request.entry_id, preview_ref: result.preview_ref};
            confirm.textContent = de ? "Historie löschen" : "Delete history";
            confirm.disabled = false;
          } else if (result.status === "deletion_preview") {
            message.textContent = de ? "Löschvorschau nicht kompatibel. Lade das Flux-Panel neu." : "Incompatible deletion preview. Reload the Flux panel.";
          }
        } else if (result.nonce) {
          pending = {...request, nonce: result.nonce};
          confirm.disabled = false;
        }
      } catch (error) {
        if (revision === requestRevision) {
          message.textContent = error.message || (de ? "Historie nicht verfügbar." : "History unavailable.");
        }
      } finally {
        preview.disabled = false;
      }
    };
    confirm.onclick = async () => {
      const request = pending;
      invalidate();
      if (!request) return;
      const requestRevision = revision;
      try {
        const result = await call(request);
        if (revision === requestRevision) display(result);
      } catch (error) {
        if (revision === requestRevision) {
          message.textContent = error.message || (de ? "Bestätigung fehlgeschlagen." : "Confirmation failed.");
        }
      }
    };
  }

  renderFences(fences) {
    if (!fences.length) return;
    const section = this.element("section", "");
    this.element("h2", this.copy.fences, section);
    for (const fence of fences) {
      const row = this.element("div", "", section);
      this.element("p", `${this.copy[fence.status]} (${fence.operation_id})`, row);
      const inspect = this.element("button", this.copy.inspect, row);
      const status = this.element("p", "", row);
      status.setAttribute("role", "status");
      inspect.onclick = async () => {
        inspect.disabled = true;
        const payload = {operation_id: fence.operation_id};
        try {
          const result = await this.call("inspect", payload);
          status.textContent = result.eligible ? `${result.target} · ${this.copy.fenceReady}` : this.copy.fenceDenied;
          if (!result.eligible) return;
          const resolve = this.element("button", this.copy.resolve, row);
          resolve.onclick = async () => {
            resolve.remove();
            try {
              const result = await this.call("resolve", payload);
              status.textContent = result.resolved ? this.copy.fenceResolved : this.copy.fenceDenied;
              if (result.resolved) inspect.remove();
            } catch {
              status.textContent = this.copy.fenceDenied;
            } finally {
              inspect.disabled = false;
            }
          };
        } catch {
          status.textContent = this.copy.fenceDenied;
        } finally {
          inspect.disabled = row.querySelectorAll("button").length > 1;
        }
      };
    }
  }

  render(item) {
    this.shell();
    const values = this.element("dl", "");
    const format = (date) => new Date(date).toLocaleString(this._hass.language);
    for (const [key, value] of [
      ["target", item.target], ["action", this.copy[item.action]],
      ["start", format(item.start)], ["end", format(item.end)],
      ["expires", format(item.expires)], ["source", this.copy[item.source]],
      ["run_end", format(item.run_end)],
      ["effect", `${item.grid_kwh} kWh ${this.copy.grid}, ${item.pv_kwh} kWh ${this.copy.pv}`], ["status", this.copy[item.status] ?? item.status],
    ]) {
      this.element("dt", this.copy[key], values);
      this.element("dd", value, values);
    }
    if (item.blocker) {
      this.element("p", this.copy[item.blocker] ?? this.copy.blocked).setAttribute("role", "alert");
    }
    if (!item.can_decide) return;
    const buttons = (item.can_confirm ? ["confirm", "decline"] : ["decline"]).map((cmd) => {
      const button = this.element("button", this.copy[cmd]);
      button.onclick = async () => {
        buttons.forEach((control) => { control.disabled = true; });
        try {
          this.render(await this.call(cmd, {operation_id: item.operation_id}));
        } catch {
          this.failed();
        }
      };
      return button;
    });
  }
}

customElements.define("flux-approval-panel", FluxApprovalPanel);
