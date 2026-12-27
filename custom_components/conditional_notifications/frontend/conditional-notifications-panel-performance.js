import { ConditionalNotificationsPanel as BasePanel } from "./conditional-notifications-panel-editor-ux.js";

const WS = "conditional_notifications";
const LOAD_TIMEOUT_MS = 10000;
const HISTORY_REFRESH_DELAY_MS = 500;

function errorMessage(error) {
  return error?.message || String(error || "Unknown error");
}

function withTimeout(promise, timeoutMs = LOAD_TIMEOUT_MS) {
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(
      () => reject(new Error("Home Assistant did not respond in time.")),
      timeoutMs,
    );
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

const PAGE_SIZE = 200;

export function effectiveDelivery(definition, preferences, canUseServices) {
  const delivery =
    definition.delivery?.use_defaults === false
      ? definition.delivery
      : preferences?.delivery;
  if (!delivery) return {};
  const targets = new Set([
    ...(delivery.persistent_notification ? ["Home Assistant"] : []),
    ...(delivery.notify_entities || []).filter(Boolean),
    ...(delivery.assist_satellites || []).filter(Boolean),
  ]);
  const { names, invalid } = BasePanel.serviceTargets(delivery);
  if (canUseServices) {
    for (const name of names) targets.add(name);
  }
  const summary = { destinations: [...targets].join(", ") || "None" };
  if (!targets.size) {
    summary.warning = names.size
      ? "No usable delivery target. Legacy services require an administrator-owned watch. Choose a notify entity or a persistent notification."
      : "No delivery target is configured. Choose a destination or change the defaults.";
  } else if (names.size && !canUseServices) {
    summary.warning =
      "Legacy services require an administrator-owned watch. Other selected channels can still deliver.";
  }
  if (invalid) {
    summary.warning = [
      "Invalid notify service name. Check the service targets.",
      summary.warning,
    ]
      .filter(Boolean)
      .join(" ");
  }
  return summary;
}

function historyRequest(panel, before) {
  const request = { type: `${WS}/history`, limit: PAGE_SIZE };
  if (before) request.before = before;
  else if (panel.historyLoaded && panel.history[0]?.id)
    request.since = panel.history[0].id;
  return request;
}

export function applyHistoryPage(panel, response, request) {
  // A legacy response is a complete array. New responses are newest first.
  if (Array.isArray(response)) {
    panel.history = response;
    panel.historyTotal = response.length;
    panel.historyCursor = null;
  } else {
    const { items, total, reset } = response;
    const merge = !reset && (request.before || request.since);
    const rows = !merge
      ? items
      : request.before
        ? [...panel.history, ...items]
        : [...items, ...panel.history];
    panel.history = [
      ...new Map(rows.map((item) => [item.id, item])).values(),
    ].slice(0, total);
    panel.historyTotal = total;
    panel.historyCursor =
      panel.history.length < total ? panel.history.at(-1)?.id : null;
    if (reset) panel.historyVisibleCount = PAGE_SIZE;
    else if (request.before)
      panel.historyVisibleCount =
        (panel.historyVisibleCount || PAGE_SIZE) + PAGE_SIZE;
  }
  panel.historyLoaded = true;
  panel.historyLoadError = "";
}

export function patchRecords(records, payload) {
  if (!payload || payload.event === "reloaded") {
    return { records, requiresRefresh: true };
  }
  const id = payload.notification_id || payload.record?.id;
  if (!id) return { records, requiresRefresh: true };
  if (payload.event === "deleted") {
    return {
      records: records.filter((record) => record.id !== id),
      requiresRefresh: false,
    };
  }
  if (!payload.record) return { records, requiresRefresh: true };

  const next = records.filter((record) => record.id !== id);
  next.push(payload.record);
  next.sort((left, right) =>
    String(right.updated_at || "").localeCompare(String(left.updated_at || "")),
  );
  return { records: next, requiresRefresh: false };
}

class ConditionalNotificationsPanel extends BasePanel {
  applyHass(value) {
    const previous = this.hass?.user;
    if (
      previous &&
      (previous.id !== value?.user?.id ||
        previous.is_admin !== value?.user?.is_admin)
    ) {
      // The same element can be reused after a sign-in or a permissions change.
      this.clearLiveSubscription();
      this.resetHistory();
      this.metadataPromise = this.loadPromise = this.refreshPromise = undefined;
      this.refreshGeneration = (this.refreshGeneration || 0) + 1;
      this.loadGeneration = (this.loadGeneration || 0) + 1;
      this.preferences = this.editor = this.detailId = null;
      this.records = [];
      this.quarantined = [];
      this.search = this.toast = "";
      this.tab = "active";
      this.loaded = this.dirty = this.editorSaving = false;
      this._conditionalNotificationsSavePromise = undefined;
      this.loading = true;
      this.render();
    }
    super.applyHass(value);
  }

  handleConnectionReady() {
    // Permission and retention changes may have happened while offline.
    this.resetHistory();
    this.metadataPromise = undefined;
    const ready = super.handleConnectionReady();
    if (this.tab === "history") void this.ensureHistoryLoaded();
    return ready;
  }

  preview(definition) {
    const preview = super.preview(definition);
    if (this.editor?.definition === definition) {
      // Adoption validates and dispatches with the administrator's privileges.
      const ownerId =
        this.editor.recovering && this.editor.original?.takeOwnership
          ? this.hass?.user?.id
          : this.editor.original?.owner_id;
      const canUseServices =
        ownerId === null ||
        (this.hass?.user?.is_admin &&
          (!ownerId ||
            ownerId === this.hass.user.id ||
            this.preferences?.admin_owner_ids?.includes(ownerId)));
      Object.assign(
        preview,
        effectiveDelivery(definition, this.preferences, canUseServices),
      );
    }
    return preview;
  }

  load(force = false) {
    if (!this.hass) return Promise.resolve();
    if (!force && this.loadPromise) return this.loadPromise;

    // Both paths replace the same list. A new bootstrap owns all later updates.
    this.refreshGeneration = (this.refreshGeneration || 0) + 1;
    this.refreshPromise = undefined;
    const hass = this.hass;
    const connection = hass.connection;
    const generation = (this.loadGeneration || 0) + 1;
    this.loadGeneration = generation;
    const updates = [];
    this.pendingListUpdates = updates;
    this.loading = true;
    this.loadError = "";
    this.render();

    let promise;
    promise = (async () => {
      try {
        void this.ensureSubscription();
        const records = await withTimeout(hass.callWS({ type: `${WS}/list` }));
        if (
          this.loadGeneration !== generation ||
          this.hass?.connection !== connection
        )
          return;

        this.records = updates.reduce(
          (rows, update) => patchRecords(rows, update).records,
          records,
        );
        this.loaded = true;
        this.loading = false;
        this.loadError = "";
        this.render();
        // Detaching clears the caches but keeps the selected tab or watch.
        // Restore only the visible view once the new list is authoritative.
        if (this.tab === "history") void this.ensureHistoryLoaded();
        if (
          this.detailId &&
          this.detailHistoryId !== this.detailId &&
          this.records.some((record) => record.id === this.detailId)
        )
          void this.loadDetailHistory(this.detailId);
        void this.loadPanelMetadata?.();
      } catch (error) {
        if (this.loadGeneration !== generation) return;
        this.loaded = false;
        this.loading = false;
        this.loadError = errorMessage(error);
        this.render();
      }
    })().finally(() => {
      if (this.pendingListUpdates === updates)
        this.pendingListUpdates = undefined;
      if (this.loadPromise === promise) this.loadPromise = undefined;
    });

    this.loadPromise = promise;
    return promise;
  }

  refresh(force = false) {
    if (!this.hass) return Promise.resolve();
    if (this.loadPromise) return force ? this.load(true) : this.loadPromise;
    if (!force && this.refreshPromise) return this.refreshPromise;

    const hass = this.hass;
    const connection = hass.connection;
    const generation = (this.refreshGeneration || 0) + 1;
    this.refreshGeneration = generation;
    const updates = [];
    this.pendingListUpdates = updates;

    let promise;
    promise = (async () => {
      try {
        const records = await withTimeout(hass.callWS({ type: `${WS}/list` }));
        if (
          this.refreshGeneration !== generation ||
          this.hass?.connection !== connection
        )
          return;

        this.records = updates.reduce(
          (rows, update) => patchRecords(rows, update).records,
          records,
        );
        void this.loadPanelMetadata?.();
        if (this.detailId) void this.loadDetailHistory(this.detailId);
        if (!this.editor) this.render();
        if (this.historyLoaded) await this.ensureHistoryLoaded(true);
      } catch (error) {
        if (
          this.refreshGeneration === generation &&
          this.hass?.connection === connection
        ) {
          this.showToast(
            `Couldn't refresh notifications: ${errorMessage(error)}`,
          );
        }
      }
    })().finally(() => {
      if (this.pendingListUpdates === updates)
        this.pendingListUpdates = undefined;
      if (this.refreshPromise === promise) this.refreshPromise = undefined;
    });

    this.refreshPromise = promise;
    return promise;
  }

  ensureHistoryLoaded(force = false, before = null) {
    if (!this.hass) return Promise.resolve();
    if (this.historyPromise) {
      if (force && !before) this.historyDirty = true;
      return this.historyPromise;
    }
    if (
      !force &&
      this.historyLoaded &&
      !this.historyDirty &&
      !this.historyLoadError
    )
      return Promise.resolve(this.history);
    this.historyDirty = false;
    const request = historyRequest(this, before);

    const hass = this.hass;
    const connection = hass.connection;
    const generation = (this.historyGeneration || 0) + 1;
    this.historyGeneration = generation;
    this.historyLoading = true;
    this.historyLoadError = "";
    if (this.tab === "history" && !this.editor) this.render();

    let promise;
    promise = (async () => {
      try {
        const history = await withTimeout(hass.callWS(request));
        if (
          this.historyGeneration !== generation ||
          this.hass?.connection !== connection
        )
          return this.history;
        applyHistoryPage(this, history, request);
        this.historyLoading = false;
        if (!this.editor) this.render();
        return this.history;
      } catch (error) {
        if (this.historyGeneration === generation) {
          this.historyLoading = false;
          this.historyLoadError = errorMessage(error);
          if (!this.editor) this.render();
          this.showToast(`Couldn't load history: ${this.historyLoadError}`);
        }
        return this.history;
      }
    })().finally(() => {
      if (this.historyPromise === promise) {
        this.historyPromise = undefined;
        if (this.historyGeneration === generation) {
          this.historyLoading = false;
          if (this.historyDirty) this.scheduleHistoryRefresh();
        }
      }
    });

    this.historyPromise = promise;
    return promise;
  }

  async loadDetailHistory(id) {
    const generation = (this.detailGeneration || 0) + 1;
    this.detailGeneration = generation;
    const connection = this.hass.connection;
    if (this.detailHistoryId !== id) this.detailHistory = [];
    this.detailHistoryId = id;
    this.detailHistoryError = "";
    this.detailHistoryLoading = true;
    try {
      const result = await withTimeout(
        this.hass.callWS({
          type: `${WS}/history`,
          notification_id: id,
          limit: 25,
        }),
      );
      if (
        this.detailGeneration !== generation ||
        this.detailId !== id ||
        this.hass?.connection !== connection
      )
        return;
      this.detailHistory = Array.isArray(result) ? result : result.items;
    } catch (error) {
      if (this.detailGeneration === generation && this.detailId === id)
        this.detailHistoryError = errorMessage(error);
    } finally {
      if (this.detailGeneration === generation) {
        this.detailHistoryLoading = false;
        if (!this.editor && this.detailId === id) this.render();
      }
    }
  }

  scheduleHistoryRefresh() {
    if (!this.hass) return;
    if (this.historyLoaded || this.historyLoading) this.historyDirty = true;
    if (this.historyRefreshTimer || (this.tab !== "history" && !this.detailId))
      return;
    this.historyRefreshTimer = setTimeout(() => {
      this.historyRefreshTimer = undefined;
      if (this.tab === "history") void this.ensureHistoryLoaded(true);
      if (this.detailId) void this.loadDetailHistory(this.detailId);
    }, HISTORY_REFRESH_DELAY_MS);
  }

  resetHistory() {
    clearTimeout(this.historyRefreshTimer);
    this.historyRefreshTimer = undefined;
    this.historyGeneration = (this.historyGeneration || 0) + 1;
    this.detailGeneration = (this.detailGeneration || 0) + 1;
    this.detailHistory = [];
    this.detailHistoryId = undefined;
    this.detailHistoryLoading = false;
    this.detailHistoryError = "";
    this.historyPromise = undefined;
    this.historyLoaded = this.historyLoading = this.historyDirty = false;
    this.historyLoadError = "";
    this.historyVisibleCount = PAGE_SIZE;
    this.historyCursor = this.historyTotal = null;
    this.history = [];
  }

  applyLivePayload(payload) {
    if (
      ["history_cleared", "history_pruned", "reloaded"].includes(payload?.event)
    ) {
      this.resetHistory();
      if (this.tab === "history") void this.ensureHistoryLoaded();
      if (this.detailId) void this.loadDetailHistory(this.detailId);
      if (payload.event === "reloaded") {
        this.metadataPromise = undefined;
        void this.refresh(true);
      }
      if (!this.editor) this.render();
      return;
    }

    const patched = patchRecords(this.records || [], payload);
    if (patched.requiresRefresh) {
      void this.refresh(true);
      return;
    }
    this.pendingListUpdates?.push(payload);
    this.records = patched.records;
    if (
      payload.event === "deleted" &&
      payload.owner_id === null &&
      !this.hass?.user?.is_admin
    ) {
      // A deleted shared watch's old history is no longer visible to this user.
      this.resetHistory();
      if (this.tab === "history") void this.ensureHistoryLoaded();
    }
    if (payload.event === "recovered") {
      this.metadataPromise = undefined;
      this.quarantined = this.quarantined?.filter(
        (item) => item.id !== payload.notification_id,
      );
    }
    this.scheduleHistoryRefresh();
    if (!this.editor) this.render();
  }

  ensureSubscription() {
    if (!this.hass || this.unsubscribe)
      return Promise.resolve(this.unsubscribe);
    if (this.subscriptionPromise) return this.subscriptionPromise;

    const connection = this.hass.connection;
    const generation = (this.subscriptionGeneration || 0) + 1;
    this.subscriptionGeneration = generation;

    let promise;
    promise = (async () => {
      try {
        const unsubscribe = await connection.subscribeMessage(
          (payload) => {
            if (
              this.subscriptionGeneration === generation &&
              this.hass?.connection === connection
            )
              this.applyLivePayload(payload);
          },
          { type: `${WS}/subscribe` },
        );
        if (
          this.subscriptionGeneration !== generation ||
          this.hass?.connection !== connection
        ) {
          void this.releaseSubscription(unsubscribe);
          return undefined;
        }
        this.unsubscribe = unsubscribe;
        return unsubscribe;
      } catch (error) {
        if (this.subscriptionGeneration === generation) {
          this.showToast(`Live updates unavailable: ${errorMessage(error)}`);
        }
        return undefined;
      }
    })().finally(() => {
      if (this.subscriptionPromise === promise)
        this.subscriptionPromise = undefined;
    });

    this.subscriptionPromise = promise;
    return promise;
  }

  bind() {
    super.bind();
    if (!this.shadowRoot) return;
    const root = this.shadowRoot;

    root
      .querySelector('[data-tab="history"]')
      ?.addEventListener("click", () => {
        void this.ensureHistoryLoaded();
      });
  }

  render() {
    const focused = this.shadowRoot?.activeElement;
    const inDialog = focused?.closest?.('[role="dialog"]');
    const focusSelector = !inDialog
      ? null
      : focused.id
        ? `#${CSS.escape(focused.id)}`
        : focused.dataset?.path
          ? `[data-path="${CSS.escape(focused.dataset.path)}"]${focused.type === "radio" ? `[value="${CSS.escape(focused.value)}"]` : ""}`
          : focused.dataset?.action && focused.dataset?.id
            ? `[data-action="${CSS.escape(focused.dataset.action)}"][data-id="${CSS.escape(focused.dataset.id)}"]`
            : null;
    const selection =
      ["input", "textarea"].includes(focused?.localName) &&
      typeof focused.selectionStart === "number"
        ? [focused.selectionStart, focused.selectionEnd]
        : null;
    super.render();
    if (!this.shadowRoot) return;
    const root = this.shadowRoot;
    if (this.editorSaving && this.editor) this.setEditorSavingState(true);
    for (const [field, originalValue] of [
      ["delivery", this.editor?.repairDelivery],
      ["definition", this.editor?.repairDefinition],
    ]) {
      if (!originalValue) continue;
      const delivery = field === "delivery";
      const notice = document.createElement("section");
      notice.className = `${field}-repair`;
      const title = document.createElement("h3");
      title.textContent = delivery
        ? "Check delivery settings"
        : "Check watch settings";
      const note = document.createElement("p");
      note.textContent =
        "Some saved settings had an invalid format. Compare the original values below with the corrected fields before restoring the notification.";
      const original = document.createElement("pre");
      original.style.cssText = "white-space:pre-wrap;overflow-wrap:anywhere";
      original.textContent = originalValue;
      const label = document.createElement("label");
      label.className = "check";
      const review = document.createElement("input");
      review.id = `review-${field}`;
      review.type = "checkbox";
      review.checked = Boolean(this.editor[`${field}Reviewed`]);
      review.addEventListener("change", () => {
        this.editor[`${field}Reviewed`] = review.checked;
      });
      label.append(
        review,
        delivery
          ? "I reviewed the corrected delivery settings"
          : "I reviewed the corrected watch settings",
      );
      notice.append(title, note, original, label);
      root.querySelector(".editor-body")?.prepend(notice);
    }
    const restored = focusSelector && root.querySelector(focusSelector);
    if (restored && !restored.disabled) {
      restored.focus({ preventScroll: true });
      if (selection) restored.setSelectionRange?.(...selection);
    }
    this.bindModalFocus();
    const timezone = root.querySelector('[data-option-key="schedule"]');
    if (timezone && !timezone.querySelector(".timezone-note")) {
      const note = document.createElement("p");
      note.className = "timezone-note";
      note.textContent = `Dates use your browser timezone (${Intl.DateTimeFormat().resolvedOptions().timeZone}). Recurring hours use Home Assistant (${this.preferences?.time_zone || this.hass?.config?.time_zone || "configured timezone"}).`;
      timezone.append(note);
    }
    if (this.quarantined?.length) {
      const warning = document.createElement("details");
      warning.className = "quarantine-warning";
      const summary = document.createElement("summary");
      summary.textContent = `${this.quarantined.length} notification(s) need repair`;
      warning.append(summary);
      for (const item of this.quarantined) {
        const row = document.createElement("p");
        row.textContent = `${item.name}: ${item.reason}. `;
        const repair = document.createElement("button");
        repair.className = "secondary";
        repair.textContent = "Inspect and repair";
        repair.addEventListener("click", () =>
          this.openEditor({ ...item, quarantined: true }),
        );
        row.append(repair);
        if (
          this.hass?.user?.is_admin &&
          item.owner_id &&
          item.owner_id !== this.hass.user.id
        ) {
          const adopt = document.createElement("button");
          adopt.className = "secondary";
          adopt.textContent = "Repair as my own";
          adopt.addEventListener("click", () => {
            if (
              window.confirm(
                "Only watches with deleted owners can be adopted. Review all triggers, templates and delivery targets. Saving runs this watch with your administrator permissions.",
              )
            ) {
              this.openEditor({
                ...item,
                quarantined: true,
                takeOwnership: true,
              });
            }
          });
          row.append(adopt);
        }
        const remove = document.createElement("button");
        remove.className = "secondary";
        remove.textContent = "Delete quarantined watch";
        remove.addEventListener("click", async () => {
          if (
            !window.confirm(
              `Permanently delete the quarantined watch "${item.name}"? This cannot be undone.`,
            )
          )
            return;
          const session = this.hass.connection;
          remove.disabled = true;
          try {
            await this.hass.callWS({
              type: `${WS}/delete_quarantined`,
              notification_id: item.id,
            });
            if (session === this.hass?.connection)
              await this.loadPanelMetadata();
          } catch (error) {
            if (session === this.hass?.connection)
              this.showToast(errorMessage(error));
          } finally {
            remove.disabled = false;
          }
        });
        row.append(remove);
        warning.append(row);
      }
      root.querySelector("main")?.prepend(warning);
    }
    if (!this.historyLoaded) {
      root.querySelector('[data-tab="history"] .count')?.remove();
    }
    if (this.tab !== "history" || this.loading) return;

    const content = root.querySelector(".content");
    if (!content) return;
    if (this.historyLoading && !this.historyLoaded) {
      content.innerHTML =
        '<div class="cards"><div class="skeleton"></div><div class="skeleton"></div></div>';
      return;
    }
    if (this.historyLoadError && !this.historyLoaded) {
      content.innerHTML = `<div class="empty"><div class="empty-icon">⚠️</div><h2>Couldn't load history</h2><p>${String(this.historyLoadError).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c])}</p><button class="primary" id="retry-history">Retry</button></div>`;
      root.querySelector("#retry-history")?.addEventListener("click", () => {
        void this.ensureHistoryLoaded(true);
      });
    }
  }

  bindModalFocus() {
    const root = this.shadowRoot;
    for (const dialog of root.querySelectorAll('[role="dialog"]')) {
      if (dialog.dataset.focusBound) continue;
      dialog.dataset.focusBound = "true";
      const background = root.querySelector("main");
      if (background) background.inert = true;
      dialog.addEventListener("keydown", (event) => {
        if (event.key !== "Tab" || event.defaultPrevented) return;
        const focusable = [
          ...dialog.querySelectorAll(
            'button,a[href],input,select,textarea,ha-selector,ha-entity-picker,[tabindex="0"]',
          ),
        ].filter(
          (element) =>
            !element.disabled &&
            !element.closest("[hidden]") &&
            element.getClientRects().length,
        );
        if (!focusable.length) {
          event.preventDefault();
          return;
        }
        const active = root.activeElement;
        const first = focusable[0],
          last = focusable.at(-1);
        if (event.shiftKey && (active === first || !dialog.contains(active))) {
          event.preventDefault();
          last.focus();
        } else if (
          !event.shiftKey &&
          (active === last || !dialog.contains(active))
        ) {
          event.preventDefault();
          first.focus();
        }
      });
    }
  }

  async loadPanelMetadata() {
    const connection = this.hass?.connection;
    if (!connection || this.metadataPromise) return this.metadataPromise;
    const promise = withTimeout(
      Promise.all(
        ["preferences", "quarantine"].map(async (endpoint) =>
          this.hass.callWS({ type: `${WS}/${endpoint}` }),
        ),
      ),
    )
      .then(([preferences, quarantined]) => {
        if (
          this.hass?.connection !== connection ||
          this.metadataPromise !== promise
        )
          return;
        this.preferences = preferences;
        this.quarantined = quarantined;
        if (!this.editor) this.render();
        else this.updatePreview();
      })
      .catch((error) => {
        if (this.metadataPromise === promise)
          this.showToast(
            `Couldn't load settings and repair status: ${errorMessage(error)}`,
          );
      })
      .finally(() => {
        if (this.metadataPromise === promise) this.metadataPromise = undefined;
      });
    this.metadataPromise = promise;
    return promise;
  }

  disconnectedCallback() {
    this.metadataPromise = undefined;
    this.resetHistory();
    super.disconnectedCallback();
  }
}

export { ConditionalNotificationsPanel };

if (!customElements.get("conditional-notifications-panel")) {
  customElements.define(
    "conditional-notifications-panel",
    ConditionalNotificationsPanel,
  );
}
