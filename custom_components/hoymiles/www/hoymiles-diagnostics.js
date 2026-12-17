/* ============================================================================
 * Hoymiles Micro Storage — Diagnostics card
 * ----------------------------------------------------------------------------
 * Lovelace card: `custom:hoymiles-diagnostics`
 *
 * The Diagnostics page sits next to Control.  It is built on the integration's
 * recorder (`diag_log.py` / `diag_ws.py`), so nothing here opens its own MQTT
 * subscription:
 *
 *   - device status (online, last message, heartbeat) in plain language;
 *   - which optional features the unit announced after its last reconnect;
 *   - the bounded history log (time + topic + JSON payload), readable and
 *     searchable across reloads;
 *   - a live stream of every message while the page is open (including the
 *     heartbeats that are sampled in the stored history);
 *   - recent controls and any active auto-repeat jobs;
 *   - export / copy diagnostics for support, and a temporary full-recording
 *     window (for when every single heartbeat matters).
 *
 * Card config:
 *   type: custom:hoymiles-diagnostics
 *   dev_id: MSA-280520260806
 *   title: Diagnostics         # optional, hidden unless set
 *   subtitle: false            # optional, hide the device id under the title
 * ========================================================================== */

function _hmDiagnosticsRegister() {
  const LitElement = Object.getPrototypeOf(customElements.get("ha-panel-lovelace"));
  const html = LitElement.prototype.html;
  const css = LitElement.prototype.css;

  /* ------------------------------------------------------------------ *
   * Language
   * ------------------------------------------------------------------ */
  const T_DE = {
    "Diagnostics": "Diagnose",
    "History": "Verlauf",
    "Live": "Live",
    "All": "Alle",
    "Reported": "Gemeldet",
    "Sent": "Gesendet",
    "Connection": "Verbindung",
    "Online": "Online",
    "Offline": "Offline",
    "Heartbeat": "Heartbeat",
    "Healthy": "In Ordnung",
    "Delayed": "Verzögert",
    "Lost": "Unterbrochen",
    "Unknown": "Unbekannt",
    "Log storage": "Protokollspeicher",
    "Model": "Modell",
    "Firmware": "Firmware",
    "Role": "Rolle",
    "Master": "Master",
    "Slave": "Slave",
    "Stand-alone": "Einzelgerät",
    "Feature check": "Funktionsprüfung",
    "Recent controls": "Letzte Steuerbefehle",
    "Auto-repeat": "Automatische Wiederholung",
    "Export history": "Verlauf exportieren",
    "Export live": "Live exportieren",
    "Clear history": "Verlauf löschen",
    "Confirm clear?": "Löschen bestätigen?",
    "Refresh": "Aktualisieren",
    "Clear": "Leeren",
    "Pause": "Pause",
    "Resume": "Fortsetzen",
    "Load older": "Ältere laden",
    "Loading…": "Wird geladen…",
    "Search topic or payload…": "Thema oder Inhalt suchen…",
    "No log entries match": "Keine passenden Einträge",
    "Waiting for live traffic…": "Warte auf Live-Verkehr…",
    "No control commands yet": "Noch keine Steuerbefehle",
    "Detected": "Erkannt",
    "Not detected": "Nicht erkannt",
    "Confirmed": "Bestätigt",
    "Failed": "Fehlgeschlagen",
    "Saved.": "Gespeichert.",
  };

  function hmNormalise(value) {
    const raw = String(value == null ? "" : value).toLowerCase();
    if (raw.startsWith("zh")) return "zh";
    if (raw.startsWith("de")) return "de";
    if (raw.startsWith("en")) return "en";
    return "";
  }

  const LANG_KEY = "hoymiles.language";
  const LANG_EVENT = "hoymiles-language";

  function hmStored() {
    try {
      return hmNormalise(window.localStorage.getItem(LANG_KEY));
    } catch (err) {
      return "";
    }
  }

  function hmLang(hass, config) {
    const locale = hass && hass.locale;
    const ui = (locale && locale.language) || (hass && hass.language);
    return hmStored()
      || hmNormalise(config && config.language)
      || hmNormalise(ui)
      || "en";
  }

  function hmPick(lang, en, zh) {
    if (lang === "zh") return zh;
    if (lang === "de") {
      const de = T_DE[en];
      return de == null ? en : de;
    }
    return en;
  }

  function hmText(value, lang) {
    if (value && typeof value === "object" && !Array.isArray(value)) {
      const hit = value[lang];
      if (hit != null) return hit;
      if (value.en != null) return value.en;
      const first = Object.values(value)[0];
      return first == null ? "" : first;
    }
    return value == null ? "" : String(value);
  }

  const POLL_MS = 5000;
  const HISTORY_PAGE = 300;
  const LIVE_MAX = 300;
  const PREVIEW_MAX = 280;

  class HoymilesDiagnostics extends LitElement {
    static get properties() {
      return {
        _config: { type: Object },
        _summary: { type: Object, state: true },
        _loading: { type: Boolean, state: true },
        _err: { type: String, state: true },
        _tab: { type: String, state: true },
        _histEntries: { type: Array, state: true },
        _histHasMore: { type: Boolean, state: true },
        _histLoading: { type: Boolean, state: true },
        _histError: { type: String, state: true },
        _histDir: { type: String, state: true },
        _histQuery: { type: String, state: true },
        _livePaused: { type: Boolean, state: true },
        _liveErr: { type: String, state: true },
        _liveDir: { type: String, state: true },
        _liveQuery: { type: String, state: true },
        _clearArmed: { type: Boolean, state: true },
        _busyExport: { type: Boolean, state: true },
        _toast: { type: String, state: true },
        _toastErr: { type: Boolean, state: true },
      };
    }

    constructor() {
      super();
      this._config = null;
      this._hass = null;
      this._summary = null;
      this._loading = false;
      this._err = "";
      this._tab = "history";
      this._histEntries = [];
      this._histHasMore = false;
      this._histLoading = false;
      this._histError = "";
      this._histDir = "all";
      this._histQuery = "";
      this._liveEntries = [];
      this._livePaused = false;
      this._liveErr = "";
      this._liveDir = "all";
      this._liveQuery = "";
      this._liveSkipped = 0;
      this._liveSubscribed = false;
      this._clearArmed = false;
      this._busyExport = false;
      this._toast = "";
      this._toastErr = false;
      this._histAutoBottom = false;
      this._histQueued = false;
      this._connected = false;
      this._booted = false;
      this._pollTimer = null;
      this._liveUnsub = null;
      this._liveGen = 0;
      this._liveTimer = null;
      this._liveRenderTimer = null;
      this._liveAutoScroll = true;
      this._histTimer = null;
      this._clearTimer = null;
      this._toastTimer = null;
    }

    /* ------------------------------ config ------------------------------ */

    setConfig(config) {
      if (!config || !config.dev_id) {
        throw new Error("hoymiles-diagnostics: dev_id is required");
      }
      this._config = { ...config };
    }

    getCardSize() {
      return 14;
    }

    static getStubConfig() {
      return { dev_id: "MSA-000000000000" };
    }

    _dev() {
      return (this._config && this._config.dev_id) || "";
    }

    _title() {
      return hmText(
        (this._config && this._config.title) || this._t("Diagnostics", "设备诊断"),
        this._lang(),
      );
    }

    _lang() {
      return hmLang(this._hass, this._config);
    }

    _t(en, zh) {
      return hmPick(this._lang(), en, zh);
    }

    _txt(value) {
      return hmText(value, this._lang());
    }

    /* ------------------------------ hass ------------------------------ */

    set hass(hass) {
      this._hass = hass;
      if (this._connected && !this._booted && hass) {
        this._ensureBoot();
      }
    }

    get hass() {
      return this._hass;
    }

    _isAdmin() {
      return !!(this._hass && this._hass.user && this._hass.user.is_admin);
    }

    connectedCallback() {
      super.connectedCallback();
      this._connected = true;
      this._onLangChange = () => this.requestUpdate();
      window.addEventListener(LANG_EVENT, this._onLangChange);
      if (!this._hass) return;
      if (!this._booted) {
        this._ensureBoot();
        return;
      }
      /* Dashboard view switches detach and re-attach the same card: resume
         polling and the live stream instead of staying silent after the first
         disconnect. */
      this._startPolling();
      this._refreshSummary();
      if (this._tab === "live") this._startLive(true);
      else if (this._tab === "history") this._loadHistory(true);
    }

    disconnectedCallback() {
      this._connected = false;
      if (this._onLangChange) {
        window.removeEventListener(LANG_EVENT, this._onLangChange);
      }
      this._stopPolling();
      this._stopLive();
      if (this._histTimer) clearTimeout(this._histTimer);
      if (this._clearTimer) clearTimeout(this._clearTimer);
      if (this._toastTimer) clearTimeout(this._toastTimer);
      super.disconnectedCallback();
    }

    async _ensureBoot() {
      if (this._booted || !this._config || !this._hass) return;
      this._booted = true;
      this._startPolling();
      await this._refreshSummary();
      if (this._tab === "history") this._loadHistory(true);
      if (this._tab === "live") this._startLive();
    }

    _startPolling() {
      this._stopPolling();
      this._pollTimer = setInterval(() => {
        if (this._connected && this._hass) this._refreshSummary();
      }, POLL_MS);
    }

    _stopPolling() {
      if (this._pollTimer) clearInterval(this._pollTimer);
      this._pollTimer = null;
    }

    /* ---------------------------- data access ---------------------------- */

    async _callWS(payload) {
      if (!this._hass || typeof this._hass.callWS !== "function") {
        throw new Error(this._t("No Home Assistant connection", "没有 Home Assistant 连接"));
      }
      return this._hass.callWS(payload);
    }

    async _refreshSummary() {
      if (!this._config || !this._hass) return;
      if (this._loading) return;
      this._loading = true;
      try {
        const summary = await this._callWS({
          type: "hoymiles/diagnostics/summary",
          dev_id: this._dev(),
        });
        if (!this._connected) return;
        this._summary = summary;
        this._err = "";
      } catch (err) {
        this._err = String((err && err.message) || err || "Summary unavailable");
      } finally {
        this._loading = false;
        this.requestUpdate();
      }
    }

    /* ------------------------------ history ------------------------------ */

    _onHistDir(e) {
      this._histDir = e.target.value;
      this._loadHistory(true);
    }

    _onHistQuery(e) {
      this._histQuery = e.target.value;
      if (this._histTimer) clearTimeout(this._histTimer);
      this._histTimer = setTimeout(() => {
        this._histTimer = null;
        this._loadHistory(true);
      }, 350);
    }

    async _loadHistory(reset) {
      if (this._histLoading) {
        if (reset) this._histQueued = true;
        return;
      }
      this._histLoading = true;
      this._histError = "";
      this.requestUpdate();
      const before = !reset && this._histEntries.length
        ? this._histEntries[0].epoch
        : undefined;
      try {
        const res = await this._callWS({
          type: "hoymiles/diagnostics/log",
          dev_id: this._dev(),
          limit: HISTORY_PAGE,
          before,
          direction: this._histDir !== "all" ? this._histDir : undefined,
          search: this._histQuery.trim() || undefined,
        });
        if (!this._connected) return;
        const entries = Array.isArray(res && res.entries) ? res.entries : [];
        if (reset) {
          this._histEntries = entries;
          this._histAutoBottom = true;
        } else {
          this._histEntries = entries.concat(this._histEntries);
        }
        this._histHasMore = !!(res && res.has_more);
      } catch (err) {
        this._histError = String((err && err.message) || err);
      } finally {
        this._histLoading = false;
        this.requestUpdate();
        if (this._histQueued) {
          this._histQueued = false;
          this._loadHistory(true);
        }
      }
    }

    /* -------------------------------- live ------------------------------- */

    _setTab(tab) {
      if (this._tab === tab) return;
      const previous = this._tab;
      this._tab = tab;
      this._clearArmed = false;
      if (previous === "live") this._stopLive();
      if (tab === "history") {
        this._loadHistory(true);
      } else if (tab === "live") {
        this._liveEntries = [];
        this._liveSkipped = 0;
        this._liveAutoScroll = true;
        this._startLive();
      }
    }

    async _startLive(resume = false) {
      this._stopLive();
      if (!this._hass || !this._hass.connection || typeof this._hass.connection.subscribeMessage !== "function") {
        this._liveErr = this._t("No Home Assistant connection", "没有 Home Assistant 连接");
        return;
      }
      this._liveErr = "";
      const gen = ++this._liveGen;
      const request = { type: "hoymiles/diagnostics/subscribe", dev_id: this._dev() };
      if (resume && !this._livePaused && this._liveEntries.length) {
        let last = 0;
        for (const entry of this._liveEntries) {
          const epoch = Number(entry && entry.epoch);
          if (Number.isFinite(epoch) && epoch > last) last = epoch;
        }
        if (last > 0) request.since = Math.max(0, last - 0.001);
      }
      try {
        const unsub = await this._hass.connection.subscribeMessage(
          (entry) => this._onLiveEntry(entry),
          request,
        );
        if (gen !== this._liveGen || !this._connected || this._tab !== "live") {
          if (typeof unsub === "function") unsub();
          return;
        }
        this._liveUnsub = typeof unsub === "function" ? unsub : null;
        this._liveSubscribed = true;
      } catch (err) {
        if (gen !== this._liveGen) return;
        this._liveErr = String((err && err.message) || err);
        this._liveSubscribed = false;
      }
      this.requestUpdate();
    }

    _stopLive() {
      this._liveGen += 1;
      const unsub = this._liveUnsub;
      this._liveUnsub = null;
      this._liveSubscribed = false;
      if (typeof unsub === "function") {
        try {
          const result = unsub();
          if (result && typeof result.catch === "function") result.catch(() => {});
        } catch (err) {
          /* already gone */
        }
      }
      if (this._liveRenderTimer) {
        clearTimeout(this._liveRenderTimer);
        this._liveRenderTimer = null;
      }
    }

    _onLiveEntry(entry) {
      if (!entry || !this._connected || this._tab !== "live") return;
      /* A resumed subscription replays entries after the last timestamp;
         overlap with the final entry (rounded epoch) is ignored here. */
      if (this._liveEntries.some((old) => old
        && old.epoch === entry.epoch && old.dir === entry.dir && old.topic === entry.topic)) {
        return;
      }
      if (this._livePaused) {
        this._liveSkipped += 1;
        this._scheduleLiveRender();
        return;
      }
      const next = this._liveEntries.concat([entry]);
      if (next.length > LIVE_MAX) next.splice(0, next.length - LIVE_MAX);
      this._liveEntries = next;
      this._scheduleLiveRender();
    }

    _scheduleLiveRender() {
      if (this._liveRenderTimer) return;
      this._liveRenderTimer = setTimeout(() => {
        this._liveRenderTimer = null;
        if (this._connected) this.requestUpdate();
      }, 160);
    }

    _togglePause() {
      this._livePaused = !this._livePaused;
      if (!this._livePaused) this._liveSkipped = 0;
      this._liveAutoScroll = true;
      this.requestUpdate();
    }

    _clearLive() {
      this._liveEntries = [];
      this._liveSkipped = 0;
      this._liveAutoScroll = true;
      this.requestUpdate();
    }

    _onLiveScroll(e) {
      const el = e.target;
      if (!el) return;
      this._liveAutoScroll = el.scrollTop + el.clientHeight >= el.scrollHeight - 24;
    }

    _onLiveDir(e) {
      this._liveDir = e.target.value;
      this._liveAutoScroll = true;
      this.requestUpdate();
    }

    _onLiveQuery(e) {
      this._liveQuery = e.target.value;
      this._liveAutoScroll = true;
      this.requestUpdate();
    }

    _visibleLive() {
      const dir = this._liveDir;
      const query = this._liveQuery.trim().toLowerCase();
      return this._liveEntries.filter((entry) => {
        if (dir !== "all" && entry.dir !== dir) return false;
        if (!query) return true;
        const hay = `${entry.topic || ""} ${this._dataText(entry.data)}`.toLowerCase();
        return hay.includes(query);
      });
    }

    /* ------------------------------ actions ------------------------------ */

    async _clearHistory() {
      if (!this._clearArmed) {
        this._clearArmed = true;
        if (this._clearTimer) clearTimeout(this._clearTimer);
        this._clearTimer = setTimeout(() => {
          this._clearArmed = false;
          this.requestUpdate();
        }, 4000);
        return;
      }
      if (this._clearTimer) clearTimeout(this._clearTimer);
      this._clearArmed = false;
      try {
        await this._callWS({ type: "hoymiles/diagnostics/clear", dev_id: this._dev() });
        this._histEntries = [];
        this._histHasMore = false;
        this._liveEntries = [];
        this._toastMessage(this._t("History cleared.", "历史日志已清空。"));
        await this._refreshSummary();
      } catch (err) {
        this._toastMessage(String((err && err.message) || err), true);
      }
      this.requestUpdate();
    }

    async _exportHistory() {
      if (this._busyExport || !this._isAdmin()) return;
      this._busyExport = true;
      this.requestUpdate();
      try {
        const direction = this._histDir !== "all" ? this._histDir : undefined;
        const search = this._histQuery.trim() || undefined;
        const res = await this._callWS({
          type: "hoymiles/diagnostics/export",
          dev_id: this._dev(),
          limit: 20000,
          direction,
          search,
        });
        const entries = Array.isArray(res && res.entries) ? res.entries : [];
        const stamp = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
        this._downloadJson(`hoymiles-history-${this._dev()}-${stamp}.json`, {
          kind: "history",
          dev_id: this._dev(),
          exported_at: new Date().toISOString(),
          filter: { direction: this._histDir, search: this._histQuery.trim() },
          entries_count: entries.length,
          entries_limited: !!(res && res.entries_limited),
          entries,
        });
        this._toastMessage(
          res && res.entries_limited
            ? this._t(
              `Exported the newest ${entries.length} history entries (older ones exceed the export limit).`,
              `已导出最近 ${entries.length} 条历史日志（更早的超出导出上限，未包含）。`,
            )
            : this._t(`History exported (${entries.length} entries).`, `历史日志已导出（共 ${entries.length} 条）。`),
        );
      } catch (err) {
        this._toastMessage(String((err && err.message) || err), true);
      } finally {
        this._busyExport = false;
        this.requestUpdate();
      }
    }

    _exportLive() {
      const entries = this._visibleLive();
      if (!entries.length) return;
      const stamp = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
      this._downloadJson(`hoymiles-live-${this._dev()}-${stamp}.json`, {
        kind: "live",
        dev_id: this._dev(),
        exported_at: new Date().toISOString(),
        filter: { direction: this._liveDir, search: this._liveQuery.trim() },
        entries_count: entries.length,
        entries,
      });
      this._toastMessage(this._t(`Live log exported (${entries.length} entries).`, `实时日志已导出（共 ${entries.length} 条）。`));
    }

    _downloadJson(filename, payload) {
      const text = JSON.stringify(payload, null, 2);
      const blob = new Blob([text], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 2000);
    }

    _toastMessage(text, isError = false) {
      this._toast = String(text || "");
      this._toastErr = !!isError;
      if (this._toastTimer) clearTimeout(this._toastTimer);
      this._toastTimer = setTimeout(() => {
        this._toast = "";
        this.requestUpdate();
      }, 3200);
      this.requestUpdate();
    }

    /* ----------------------------- formatting ---------------------------- */

    _fmtBytes(value) {
      const n = Number(value) || 0;
      if (n < 1024) return `${n} B`;
      if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
      return `${(n / 1024 / 1024).toFixed(2)} MB`;
    }

    _fmtStamp(ts) {
      const date = ts ? new Date(ts) : null;
      if (!date || Number.isNaN(date.getTime())) return String(ts || "");
      const p = (n, w = 2) => String(n).padStart(w, "0");
      return `${p(date.getMonth() + 1)}-${p(date.getDate())} ${p(date.getHours())}:${p(date.getMinutes())}:${p(date.getSeconds())}.${p(date.getMilliseconds(), 3)}`;
    }

    _fmtClock(ts) {
      const date = ts ? new Date(ts) : null;
      if (!date || Number.isNaN(date.getTime())) return String(ts || "");
      const p = (n) => String(n).padStart(2, "0");
      return `${p(date.getHours())}:${p(date.getMinutes())}:${p(date.getSeconds())}`;
    }

    _fmtDate(epoch) {
      const date = epoch ? new Date(epoch * 1000) : null;
      if (!date || Number.isNaN(date.getTime())) return "";
      const p = (n) => String(n).padStart(2, "0");
      return `${date.getFullYear()}-${p(date.getMonth() + 1)}-${p(date.getDate())} ${p(date.getHours())}:${p(date.getMinutes())}`;
    }

    _ago(seconds) {
      if (seconds == null || Number.isNaN(Number(seconds))) return this._t("—", "—");
      const s = Math.max(0, Number(seconds));
      if (s < 1.5) return this._t("just now", "刚刚");
      if (s < 60) return this._t(`${Math.round(s)} s ago`, `${Math.round(s)} 秒前`);
      if (s < 3600) return this._t(`${Math.floor(s / 60)} min ago`, `${Math.floor(s / 60)} 分钟前`);
      if (s < 86400) return this._t(`${(s / 3600).toFixed(1)} h ago`, `${(s / 3600).toFixed(1)} 小时前`);
      return this._t(`${(s / 86400).toFixed(1)} d ago`, `${(s / 86400).toFixed(1)} 天前`);
    }

    _dataText(data) {
      if (data == null) return "";
      if (typeof data === "string") return data;
      try {
        return JSON.stringify(data);
      } catch (err) {
        return String(data);
      }
    }

    _jsonText(data) {
      return this._dataText(data);
    }

    _payloadShort(data) {
      const text = this._dataText(data).replace(/\s+/g, " ");
      if (!text) return this._t("(empty)", "（空）");
      if (text.length > PREVIEW_MAX) return `${text.slice(0, PREVIEW_MAX)}…`;
      return text;
    }

    _payloadPretty(data) {
      if (typeof data === "string") return data || this._t("(empty)", "（空）");
      try {
        return JSON.stringify(data, null, 2);
      } catch (err) {
        return String(data);
      }
    }

    _roleLabel(role) {
      if (role === "master") return this._t("Master", "主机");
      if (role === "single") return this._t("Stand-alone", "单机");
      if (role === "slave") return this._t("Slave", "从机");
      return this._t("Unknown", "未知");
    }

    _heartbeatLabel(value) {
      if (value === "ok") return this._t("Healthy", "正常");
      if (value === "slow") return this._t("Delayed", "延迟");
      if (value === "lost") return this._t("Lost", "中断");
      return this._t("Unknown", "未知");
    }

    _statusLabel(status) {
      if (status === "confirmed") return this._t("Confirmed", "已确认");
      if (status === "failed") return this._t("Failed", "发送失败");
      return this._t("Sent", "已发送");
    }

    _spanText(storage) {
      if (!storage || storage.oldest_epoch == null || storage.newest_epoch == null) {
        return this._t("No history yet", "暂无历史");
      }
      const diff = Math.max(0, Number(storage.newest_epoch) - Number(storage.oldest_epoch));
      if (diff < 60) return this._t("< 1 min of history", "不足 1 分钟");
      if (diff < 3600) return this._t(`${Math.round(diff / 60)} min of history`, `可回看约 ${Math.round(diff / 60)} 分钟`);
      if (diff < 86400) return this._t(`${(diff / 3600).toFixed(1)} h of history`, `可回看约 ${(diff / 3600).toFixed(1)} 小时`);
      return this._t(`${(diff / 86400).toFixed(1)} days of history`, `可回看约 ${(diff / 86400).toFixed(1)} 天`);
    }

    /* ------------------------------ rendering ---------------------------- */

    updated() {
      if (this._tab === "live" && this._liveAutoScroll) {
        const list = this.renderRoot && this.renderRoot.querySelector
          ? this.renderRoot.querySelector(".live-list")
          : null;
        if (list) list.scrollTop = list.scrollHeight;
      }
      if (this._histAutoBottom) {
        this._histAutoBottom = false;
        const list = this.renderRoot && this.renderRoot.querySelector
          ? this.renderRoot.querySelector(".hist-list")
          : null;
        if (list) list.scrollTop = list.scrollHeight;
      }
    }

    render() {
      if (!this._config) return html``;
      const s = this._summary;
      return html`
        <div class="page">
          ${this._header(s)}
          ${this._err ? html`<div class="banner err">${this._err}</div>` : ""}
          ${!s ? html`<ha-card><div class="placeholder">${this._t("Loading diagnostics…", "正在加载诊断信息…")}</div></ha-card>` : html`
            <div class="cards">
              <ha-card class="card card-status">${this._statusSection(s)}</ha-card>
              <ha-card class="card card-features">${this._featuresSection(s)}</ha-card>
              <ha-card class="card card-health">${this._healthSection(s)}</ha-card>
              <ha-card class="card card-logs">${this._logsSection(s)}</ha-card>
            </div>
          `}
          ${this._toast ? html`<div class="toast ${this._toastErr ? "err" : ""}">${this._toast}</div>` : ""}
        </div>`;
    }

    _header(s) {
      // The dashboard view already shows the page title and the status card shows
      // connectivity; only an explicitly configured custom title is rendered.
      if (!this._config || !this._config.title) return html``;
      const sub = this._config.subtitle !== false ? this._dev() : "";
      return html`
        <div class="hero">
          <div class="hero-main">
            <div class="hero-title">${this._title()}</div>
            ${sub ? html`<div class="hero-sub">${sub}</div>` : ""}
          </div>
        </div>`;
    }

    _statusSection(s) {
      const st = s.status || {};
      const hb = st.heartbeat || "unknown";
      const device = s.device || {};
      return html`
        <div class="card-head">
          <div class="card-headings">
            <h3 class="card-title"><span class="mark"></span>${this._t("Device status", "设备状态")}</h3>
            <div class="card-sub">${this._t("Connection and heartbeat at a glance", "快速查看通信与心跳状态")}</div>
          </div>
        </div>
        <div class="tiles">
          <div class="tile">
            <div class="tile-k">${this._t("Connection", "连接状态")}</div>
            <div class="tile-v"><span class="dot ${st.online ? "on" : "off"}"></span>${st.online
              ? this._t("Online", "在线") : this._t("Offline", "离线")}</div>
            <div class="tile-s">${st.last_message_ts
              ? this._t(`Last message ${this._ago(st.last_message_age_s)}`, `最近通信：${this._ago(st.last_message_age_s)}`)
              : this._t("No message received yet", "尚未收到设备消息")}</div>
          </div>
          <div class="tile">
            <div class="tile-k">${this._t("Heartbeat", "秒级心跳")}</div>
            <div class="tile-v hb-${hb}"><span class="dot ${hb === "ok" ? "on" : (hb === "unknown" ? "idle" : "warn")}"></span>${this._heartbeatLabel(hb)}</div>
            <div class="tile-s">${st.last_quick_ts
              ? `${this._fmtClock(st.last_quick_ts)} · ${this._ago(st.last_quick_age_s)}`
              : this._t("Waiting for the first quick/state", "尚未收到 quick/state")}</div>
          </div>
        </div>
        <div class="meta-row">
          <span class="meta-chip">${this._t("Model", "型号")}: ${device.model || "—"}</span>
          <span class="meta-chip" title=${this._t("Reported by the device in its MQTT discovery payload (device.sw_version)", "来自设备 MQTT 发现报文中的 device.sw_version")}>${this._t("Firmware", "固件版本")}: ${device.firmware || "—"}</span>
          <span class="meta-chip">${this._t("Role", "角色")}: ${this._roleLabel(device.role)}</span>
        </div>`;
    }

    _featuresSection(s) {
      const f = s.features || {};
      const detected = f.detected || [];
      const missing = f.missing || [];
      return html`
        <div class="card-head">
          <div class="card-headings">
            <h3 class="card-title"><span class="mark"></span>${this._t("Feature check", "功能上报检查")}</h3>
            <div class="card-sub">${this._t("What the unit announced after its last reconnect", "依据设备本次上线后实际上报的主题")}</div>
          </div>
        </div>
        <div class="chips">
          ${detected.map((item) => html`
            <span class="chip ok" title=${(item.caps || []).join(", ")}>✓ ${this._txt(item.label)}</span>`)}
          ${missing.map((item) => html`
            <span class="chip miss" title=${(item.caps || []).join(", ")}>– ${this._txt(item.label)}</span>`)}
        </div>
        ${missing.length ? html`
          <div class="hint">${this._t(
            "Grey items were not announced in the current session. The firmware may not support them, or the unit may not publish their topic right now.",
            "灰色项表示设备本次上线后没有上报对应的主题，可能是固件不支持、当前角色不具备，或设备暂时没有发布该主题。",
          )}</div>` : ""}`;
    }

    _fmtGap(seconds) {
      const n = Number(seconds);
      if (!Number.isFinite(n) || n <= 0) return "—";
      if (n < 1) return `${Math.round(n * 1000)} ms`;
      if (n < 60) return `${n.toFixed(1)} s`;
      const mins = Math.floor(n / 60);
      const secs = Math.round(n % 60);
      return `${mins}m ${secs}s`;
    }

    _healthSection(s) {
      const internal = s.internal || {};
      const stats = Array.isArray(internal.topic_stats) ? internal.topic_stats : [];
      const quick = Number(internal.quick_received || 0);
      const quickPersisted = Number(internal.quick_persisted || 0);
      const maxGap = Number(internal.max_quick_gap_s || 0);
      const totalMessages = stats.reduce((sum, row) => sum + (Number(row.count) || 0), 0);
      const totalBytes = stats.reduce((sum, row) => sum + (Number(row.bytes) || 0), 0);
      const controls = s.controls || [];
      const confirmed = controls.filter((c) => c.status === "confirmed").length;
      const failed = controls.filter((c) => c.status === "failed").length;
      const pendingSent = Math.max(0, controls.length - confirmed - failed);
      const repeats = s.repeats || [];
      const shown = stats;
      return html`
        <div class="card-head">
          <div class="card-headings">
            <h3 class="card-title"><span class="mark"></span>${this._t("Communication & records", "通信与记录")}</h3>
            <div class="card-sub">${this._t("Heartbeat continuity, per-topic traffic, recent controls and auto-repeat jobs", "查看心跳连续性、各主题流量、最近控制和自动重发任务")}</div>
          </div>
        </div>
        <div class="tiles">
          <div class="tile">
            <div class="tile-k">${this._t("Heartbeats received", "心跳接收")}</div>
            <div class="tile-v">${quick.toLocaleString()}</div>
            <div class="tile-s">${quick > 0
              ? this._t(`Max gap ${this._fmtGap(maxGap)} · ${quickPersisted} stored in history`, `最大间隔 ${this._fmtGap(maxGap)} · 历史已存 ${quickPersisted} 条`)
              : this._t("No quick/state received yet", "尚未收到 quick/state")}</div>
          </div>
          <div class="tile">
            <div class="tile-k">${this._t("Active topics", "已见主题")}</div>
            <div class="tile-v">${stats.length}</div>
            <div class="tile-s">${this._t(
              `${totalMessages.toLocaleString()} messages · ${this._fmtBytes(totalBytes)}`,
              `累计 ${totalMessages} 条报文 · ${this._fmtBytes(totalBytes)}`,
            )}</div>
          </div>
          <div class="tile">
            <div class="tile-k">${this._t("Control activity", "控制活动")}</div>
            <div class="tile-v">${controls.length}</div>
            <div class="tile-s">${controls.length
              ? this._t(
                `Confirmed ${confirmed} · Sent ${pendingSent} · Failed ${failed}`,
                `已确认 ${confirmed} · 已发送 ${pendingSent} · 失败 ${failed}`,
              )
              : this._t("No control actions recorded yet", "暂无控制记录")}</div>
          </div>
          <div class="tile ${repeats.length ? "repeat-on" : ""}">
            <div class="tile-k">${this._t("Auto-repeat", "自动重发")}</div>
            <div class="tile-v">${repeats.length}</div>
            <div class="tile-s ${repeats.length ? "repeat-live" : ""}">${repeats.length ? html`
              <span class="pulse"></span>
              <span>${this._txt(repeats[0].label)} <b>${this._payloadShort(repeats[0].value)}</b>
                · ${this._t("every", "每")} ${repeats[0].interval} ${this._t("s", "秒")}
                ${repeats[0].next_in != null ? ` · ${this._t("next in", "下次")} ${repeats[0].next_in} ${this._t("s", "秒")}` : ""}
              </span>` : this._t("No active auto-repeat job", "当前没有自动重发任务")}</div>
          </div>
        </div>
        ${shown.length ? html`
          <details class="topic-details">
            <summary>${this._t(
              `Topic statistics (${stats.length} topics, most recent first)`,
              `主题统计（共 ${stats.length} 个主题，按最近活动排序）`,
            )}</summary>
            <div class="topic-scroll">
              <table class="topic-table">
                <colgroup>
                  <col style="width:44%" />
                  <col style="width:8%" />
                  <col style="width:10%" />
                  <col style="width:12%" />
                  <col style="width:12%" />
                  <col style="width:14%" />
                </colgroup>
                <thead>
                  <tr>
                    <th>${this._t("Topic", "主题")}</th>
                    <th>${this._t("Dir", "方向")}</th>
                    <th>${this._t("Count", "次数")}</th>
                    <th>${this._t("Avg gap", "平均间隔")}</th>
                    <th>${this._t("Max gap", "最大间隔")}</th>
                    <th>${this._t("Last seen", "最近")}</th>
                  </tr>
                </thead>
                <tbody>
                  ${shown.map((row) => html`
                    <tr>
                      <td class="topic-cell" title=${row.example || row.topic || ""}>${row.topic || ""}</td>
                      <td>${row.dir === "tx" ? this._t("TX", "下发") : this._t("RX", "上报")}</td>
                      <td class="num">${Number(row.count || 0).toLocaleString()}</td>
                      <td class="num">${this._fmtGap(row.avg_gap_s)}</td>
                      <td class="num">${this._fmtGap(row.max_gap_s)}</td>
                      <td class="num">${row.last_ts ? this._fmtClock(row.last_ts) : "—"}</td>
                    </tr>`)}
                </tbody>
              </table>
            </div>
          </details>` : ""}
        ${this._controlsDetails(s)}`;
    }

    _logsSection(s) {
      const history = this._tab === "history";
      const log = s.storage || {};
      const pct = log.quota_bytes > 0
        ? Math.min(100, Math.max(0, (Number(log.used_bytes || 0) / Number(log.quota_bytes)) * 100))
        : 0;
      return html`
        <div class="card-head logs-head">
          <div class="card-headings">
            <h3 class="card-title"><span class="mark"></span>${this._t("MQTT logs", "MQTT 日志")}</h3>
            <div class="card-sub">${history
              ? this._t("Stored on this Home Assistant", "保存在本机，重启后仍可查看")
              : this._t("Every message while this page is open", "页面打开期间显示全部报文")}</div>
          </div>
          <div class="tabs">
            <button class="tab ${history ? "on" : ""}" @click=${() => this._setTab("history")}>
              ${this._t("History", "历史日志")}
            </button>
            <button class="tab ${!history ? "on" : ""}" @click=${() => this._setTab("live")}>
              ${this._t("Live", "实时日志")}
            </button>
          </div>
        </div>
        <div class="storage-strip">
          <div class="storage-top">
            <span class="storage-label">${this._t("Log storage", "日志存储")}</span>
            <span class="storage-val">${this._fmtBytes(log.used_bytes || 0)}
              <span class="muted">/ ${this._fmtBytes(log.quota_bytes || 0)}</span></span>
          </div>
          <div class="bar"><span style=${`width:${pct.toFixed(1)}%`}></span></div>
          <div class="storage-foot">
            <span>${this._spanText(log)}${log.oldest_epoch != null
              ? ` · ${this._fmtDate(log.oldest_epoch)}` : ""}</span>
          </div>
        </div>
        ${history ? this._historyBody() : this._liveBody()}`;
    }

    _historyBody() {
      return html`
        <div class="filters">
          <select class="sel" .value=${this._histDir} @change=${(e) => this._onHistDir(e)}>
            <option value="all">${this._t("All", "全部")}</option>
            <option value="rx">${this._t("Reported", "设备上报")}</option>
            <option value="tx">${this._t("Sent", "HA 下发")}</option>
          </select>
          <input class="inp" type="search"
            placeholder=${this._t("Search topic or payload…", "搜索主题或内容…")}
            .value=${this._histQuery}
            @input=${(e) => this._onHistQuery(e)} />
          <button class="btn small info" @click=${() => this._loadHistory(true)}>
            ${this._t("Refresh", "刷新")}
          </button>
          ${this._isAdmin() ? html`
            <button class="btn small primary" ?disabled=${this._busyExport} @click=${() => this._exportHistory()}>
              ${this._busyExport ? this._t("Exporting…", "导出中…") : this._t("Export history", "导出历史")}
            </button>
            <button class="btn small danger ${this._clearArmed ? "armed" : ""}"
              @click=${() => this._clearHistory()}>
              ${this._clearArmed ? this._t("Confirm clear?", "确认清空？") : this._t("Clear history", "清空历史日志")}
            </button>` : ""}
        </div>
        <div class="log-list hist-list">
          ${this._histHasMore ? html`
            <div class="load-more">
              <button class="btn small info" ?disabled=${this._histLoading}
                @click=${() => this._loadHistory(false)}>
                ${this._histLoading ? this._t("Loading…", "加载中…") : this._t("Load older", "加载更早")}
              </button>
            </div>` : ""}
          ${this._histEntries.length
            ? this._histEntries.map((entry) => this._logRow(entry))
            : html`<div class="empty">${this._histLoading
                ? this._t("Loading…", "加载中…")
                : this._t("No log entries match", "暂无匹配的日志")}</div>`}
        </div>
        <div class="log-foot ${this._histError ? "err" : ""}">
          ${this._histError || this._t(
            `${this._histEntries.length} entries shown · heartbeats are stored once every ${this._summary && this._summary.storage ? this._summary.storage.sample_interval_s : 30} s`,
            `显示 ${this._histEntries.length} 条 · 心跳每 ${this._summary && this._summary.storage ? this._summary.storage.sample_interval_s : 30} 秒存 1 条`,
          )}
        </div>`;
    }

    _liveBody() {
      const entries = this._visibleLive();
      return html`
        <div class="filters">
          <select class="sel" .value=${this._liveDir} @change=${(e) => this._onLiveDir(e)}>
            <option value="all">${this._t("All", "全部")}</option>
            <option value="rx">${this._t("Reported", "设备上报")}</option>
            <option value="tx">${this._t("Sent", "HA 下发")}</option>
          </select>
          <input class="inp" type="search"
            placeholder=${this._t("Search topic or payload…", "搜索主题或内容…")}
            .value=${this._liveQuery}
            @input=${(e) => this._onLiveQuery(e)} />
          <button class="btn small ${this._livePaused ? "success" : "warn"}" @click=${() => this._togglePause()}>
            ${this._livePaused ? this._t("Resume", "继续") : this._t("Pause", "暂停")}
          </button>
          <button class="btn small danger" @click=${() => this._clearLive()}>
            ${this._t("Clear", "清空")}
          </button>
          <button class="btn small primary" ?disabled=${!entries.length} @click=${() => this._exportLive()}>
            ${this._t("Export live", "导出实时")}
          </button>
        </div>
        <div class="log-list live-list" @scroll=${(e) => this._onLiveScroll(e)}>
          ${entries.length
            ? entries.map((entry) => this._logRow(entry))
            : html`<div class="empty">${this._livePaused
                ? this._t("Paused", "已暂停")
                : this._t("Waiting for live traffic…", "等待实时数据…")}</div>`}
        </div>
        <div class="log-foot ${this._liveErr ? "err" : ""}">
          ${this._liveErr || (this._livePaused
            ? this._t(
              `Paused · ${this._liveSkipped} new message(s) skipped`,
              `已暂停 · 跳过 ${this._liveSkipped} 条新消息`,
            )
            : this._t(
              `${entries.length} shown · every message, including each heartbeat`,
              `显示 ${entries.length} 条 · 包含每一条心跳原始报文`,
            ))}
        </div>`;
    }

    _logRow(entry) {
      if (!entry) return html``;
      const dir = entry.dir === "tx" ? "tx" : "rx";
      return html`
        <details class="log-row ${dir}">
          <summary class="log-line">
            <span class="t">${this._fmtStamp(entry.ts)}</span>
            <span class="badge ${dir}">${dir === "tx" ? this._t("TX", "下发") : this._t("RX", "上报")}</span>
            <span class="tp">${entry.topic || ""}</span>
            <span class="pv">${this._payloadShort(entry.data)}</span>
          </summary>
          <pre class="pretty">${this._payloadPretty(entry.data)}</pre>
        </details>`;
    }

    _controlsDetails(s) {
      /* Show every action currently kept in the recorder's in-memory ring
         (newest first, bounded by CONTROL_MAX in diag_log.py). Active
         auto-repeat jobs live in the health tile above this fold. */
      const controls = s.controls || [];
      return html`
        <details class="topic-details controls-details">
          <summary>${this._t(
            `Recent controls (${controls.length} in memory, newest first)`,
            `最近控制记录（内存中 ${controls.length} 条，最新在前）`,
          )}</summary>
          <div class="controls-body">
            ${controls.length ? html`
              <div class="ctl-list">
                ${controls.map((c) => html`
                  <div class="ctl-row ${c.status || "sent"}">
                    <span class="ctl-time">${this._fmtClock(c.ts)}</span>
                    <span class="ctl-main">
                      <span class="ctl-label">${this._txt(c.label)}</span>
                      <span class="ctl-payload">${this._payloadShort(c.payload_text)}</span>
                    </span>
                    ${c.repeats ? html`<span class="ctl-rep">×${c.repeats}</span>` : ""}
                    <span class="ctl-status ${c.status || "sent"}">${this._statusLabel(c.status)}</span>
                  </div>`)}
              </div>` : html`<div class="empty small">${this._t("No control commands yet", "暂无控制记录")}</div>`}
          </div>
        </details>`;
    }

    static get styles() {
      return css`
        :host { display: block; }
        .page { position: relative; display: flex; flex-direction: column; gap: 14px; }
        ha-card { position: relative; overflow: hidden; border-radius: 16px; }
        .card { padding: 15px 16px 16px; display: flex; flex-direction: column; gap: 10px; min-width: 0; box-sizing: border-box; height: 100%; }

        /* page header */
        .hero { display: flex; align-items: center; gap: 12px; padding: 1px 3px 0; }
        .hero-main { flex: 1 1 auto; min-width: 0; }
        .hero-title { font-size: 18px; font-weight: 650; letter-spacing: .01em; color: var(--primary-text-color); }
        .hero-sub { margin-top: 3px; font-size: 12.5px; color: var(--secondary-text-color); font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
        .dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px; background: var(--disabled-text-color, #9aa0a6); flex: 0 0 auto; }
        .dot.on { background: var(--success-color, #2e9a43); box-shadow: 0 0 0 3px rgba(46, 160, 67, .16); }
        .dot.off { background: var(--disabled-text-color, #9aa0a6); }
        .dot.warn { background: var(--warning-color, #e6a23c); box-shadow: 0 0 0 3px rgba(230, 162, 60, .16); }
        .dot.idle { background: var(--disabled-text-color, #9aa0a6); }

        .banner { padding: 9px 12px; border-radius: 10px; font-size: 13px; }
        .banner.err { background: rgba(244, 67, 54, .10); color: var(--error-color, #d93025); }
        .placeholder { padding: 28px 8px; text-align: center; color: var(--secondary-text-color); font-size: 13.5px; }

        /* functional cards */
        .cards { display: grid; grid-template-columns: repeat(12, minmax(0, 1fr)); gap: 14px; align-items: stretch; }
        .card-status { grid-column: span 5; }
        .card-features { grid-column: span 7; }
        .card-health { grid-column: 1 / -1; }
        .card-logs { grid-column: 1 / -1; }
        .card-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
        .card-headings { min-width: 0; }
        .card-title { margin: 0; display: flex; align-items: center; gap: 8px; font-size: 14px; font-weight: 650; line-height: 1.3; letter-spacing: .02em; color: var(--primary-text-color); }
        .card-sub { margin-top: 3px; font-size: 12px; line-height: 1.45; color: var(--secondary-text-color); }
        .mark { width: 4px; height: 15px; border-radius: 999px; background: var(--primary-color, #03a9f4); flex: 0 0 auto; }
        .card-status .mark { background: var(--success-color, #2e9a43); }
        .card-features .mark { background: #8e6cd8; }
        .card-health .mark { background: var(--warning-color, #c58a1a); }
        .muted { color: var(--secondary-text-color); font-weight: 400; font-size: 13px; }

        /* status tiles */
        .tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 10px; }
        .tile { padding: 11px 12px 10px; border-radius: 12px; background: var(--secondary-background-color, rgba(127,127,127,.08)); min-width: 0; }
        .tile-k { font-size: 11.5px; font-weight: 600; letter-spacing: .04em; text-transform: uppercase; color: var(--secondary-text-color); }
        .tile-v { margin-top: 5px; font-size: 17px; font-weight: 650; color: var(--primary-text-color); font-variant-numeric: tabular-nums; display: flex; align-items: center; }
        .tile-v.hb-ok { color: var(--success-color, #2e9a43); }
        .tile-v.hb-slow { color: var(--warning-color, #d98b16); }
        .tile-v.hb-lost { color: var(--error-color, #d93025); }
        .tile-s { margin-top: 5px; font-size: 11.5px; line-height: 1.4; color: var(--secondary-text-color); overflow-wrap: anywhere; }
        .bar { height: 5px; border-radius: 999px; background: rgba(127,127,127,.18); overflow: hidden; }
        .bar span { display: block; height: 100%; border-radius: 999px; background: var(--primary-color, #03a9f4); transition: width .3s ease; }
        .meta-row { display: flex; flex-wrap: wrap; gap: 6px; }
        .meta-chip { font-size: 12px; padding: 4px 9px; border-radius: 8px; background: var(--secondary-background-color, rgba(127,127,127,.08)); color: var(--secondary-text-color); }

        /* feature chips */
        .chips { display: flex; flex-wrap: wrap; gap: 6px; }
        .chip { display: inline-flex; align-items: center; gap: 4px; padding: 4px 9px; border-radius: 8px; font-size: 12px; line-height: 1.35; border: 1px solid transparent; }
        .chip.ok { background: rgba(46, 160, 67, .11); color: var(--success-color, #1f7a35); border-color: rgba(46, 160, 67, .18); }
        .chip.miss { background: rgba(127,127,127,.08); color: var(--secondary-text-color); border-color: rgba(127,127,127,.14); }
        .hint { font-size: 12px; line-height: 1.5; color: var(--secondary-text-color); }

        /* health / topic statistics */
        .card-health .tiles { grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 10px; }
        .card-health .tile-v { font-size: 16px; }
        .topic-details { border-radius: 10px; border: 1px solid var(--divider-color, rgba(127,127,127,.18)); background: var(--secondary-background-color, rgba(127,127,127,.05)); padding: 7px 10px; }
        .topic-details summary { cursor: pointer; font-size: 12px; font-weight: 600; color: var(--secondary-text-color); user-select: none; }
        .topic-scroll { max-height: 380px; overflow-y: auto; overflow-x: hidden; margin-top: 8px; border-radius: 8px; }
        .topic-table { width: 100%; border-collapse: collapse; table-layout: fixed; font-size: 11.5px; }
        .topic-table th { position: sticky; top: 0; z-index: 1; text-align: left; padding: 5px 7px; background: var(--card-background-color, #fff); color: var(--secondary-text-color); font-weight: 600; border-bottom: 1px solid var(--divider-color, rgba(127,127,127,.22)); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .topic-table td { padding: 5px 7px; border-bottom: 1px solid var(--divider-color, rgba(127,127,127,.12)); vertical-align: top; overflow: hidden; }
        .topic-table tr:last-child td { border-bottom: 0; }
        .topic-table .num { white-space: nowrap; font-variant-numeric: tabular-nums; color: var(--secondary-text-color); }
        .topic-table .topic-cell { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; overflow-wrap: anywhere; word-break: break-all; color: var(--primary-text-color); }
        .controls-details { margin-top: 2px; }
        .controls-body { margin-top: 8px; display: flex; flex-direction: column; gap: 8px; }

        /* logs card */
        .logs-head { justify-content: space-between; }
        .tabs { display: inline-flex; padding: 3px; border-radius: 10px; background: var(--secondary-background-color, rgba(127,127,127,.10)); gap: 2px; flex: 0 0 auto; }
        .storage-strip { padding: 9px 12px 10px; border-radius: 11px; background: var(--secondary-background-color, rgba(127,127,127,.07)); display: flex; flex-direction: column; gap: 5px; }
        .storage-top { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
        .storage-label { font-size: 11.5px; font-weight: 600; letter-spacing: .03em; color: var(--secondary-text-color); }
        .storage-val { font-size: 13px; font-weight: 650; font-variant-numeric: tabular-nums; color: var(--primary-text-color); }
        .storage-foot { display: flex; align-items: center; justify-content: space-between; gap: 6px 10px; flex-wrap: wrap; font-size: 11.5px; line-height: 1.4; color: var(--secondary-text-color); }
        .tab { border: 0; background: transparent; color: var(--secondary-text-color); font: inherit; font-size: 12.5px; font-weight: 600; padding: 5px 12px; border-radius: 8px; cursor: pointer; }
        .tab.on { background: var(--card-background-color, #fff); color: var(--primary-color, #03a9f4); box-shadow: 0 1px 3px rgba(0,0,0,.12); }
        .filters { display: flex; flex-wrap: wrap; gap: 7px; align-items: center; }
        .sel, .inp { font: inherit; font-size: 12.5px; padding: 6px 9px; border-radius: 9px; border: 1px solid var(--divider-color, rgba(127,127,127,.28)); background: var(--card-background-color, #fff); color: var(--primary-text-color); min-width: 0; }
        .inp { flex: 1 1 180px; }
        .sel { flex: 0 0 auto; }

        .btn { font: inherit; font-size: 12.5px; font-weight: 600; padding: 6px 12px; border-radius: 9px; cursor: pointer; border: 1px solid var(--divider-color, rgba(127,127,127,.28)); background: var(--card-background-color, #fff); color: var(--primary-text-color); white-space: nowrap; }
        .btn:hover { border-color: var(--primary-color, #03a9f4); }
        .btn:disabled { opacity: .55; cursor: default; }
        .btn.small { padding: 5px 10px; font-size: 12px; }
        .btn.primary { background: var(--primary-color, #03a9f4); border-color: var(--primary-color, #03a9f4); color: #fff; }
        .btn.primary:hover { filter: brightness(.95); }
        .btn.info { color: #0277bd; background: rgba(3, 169, 244, .10); border-color: rgba(3, 169, 244, .30); }
        .btn.warn { color: #a26700; background: rgba(230, 162, 60, .16); border-color: rgba(230, 162, 60, .34); }
        .btn.success { color: var(--success-color, #1f7a35); background: rgba(46, 160, 67, .12); border-color: rgba(46, 160, 67, .32); }
        .btn.danger { color: var(--error-color, #d93025); background: rgba(244, 67, 54, .10); border-color: rgba(244, 67, 54, .30); }
        .btn.danger.armed { background: var(--error-color, #d93025); border-color: var(--error-color, #d93025); color: #fff; }

        /* log list */
        .log-list { max-height: 460px; overflow: auto; border-radius: 10px; border: 1px solid var(--divider-color, rgba(127,127,127,.18)); background: var(--secondary-background-color, rgba(127,127,127,.05)); padding: 4px; display: flex; flex-direction: column; gap: 2px; }
        .load-more { display: flex; justify-content: center; padding: 4px 0 6px; }
        .log-row { border-radius: 7px; }
        .log-row[open] { background: var(--card-background-color, #fff); box-shadow: 0 1px 4px rgba(0,0,0,.10); }
        .log-line { list-style: none; cursor: pointer; display: flex; align-items: baseline; gap: 6px; padding: 4px 6px; font-size: 11.5px; line-height: 1.45; min-width: 0; }
        .log-line::-webkit-details-marker { display: none; }
        .log-row .t { color: var(--secondary-text-color); white-space: nowrap; font-variant-numeric: tabular-nums; font-size: 11px; }
        .log-row .badge { font-size: 10.5px; font-weight: 700; padding: 1px 5px; border-radius: 5px; white-space: nowrap; letter-spacing: .02em; }
        .log-row .badge.rx { color: var(--primary-color, #0288d1); background: rgba(3, 169, 244, .13); }
        .log-row .badge.tx { color: #8e5a00; background: rgba(230, 162, 60, .20); }
        .log-row .tp { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; color: var(--primary-text-color); overflow-wrap: anywhere; flex: 0 1 auto; }
        .log-row .pv { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; color: var(--secondary-text-color); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1 1 80px; min-width: 0; }
        .log-row .pretty { margin: 0; padding: 6px 8px 8px 10px; border-top: 1px dashed var(--divider-color, rgba(127,127,127,.20)); white-space: pre-wrap; overflow-wrap: anywhere; font-size: 11.5px; line-height: 1.5; color: var(--primary-text-color); font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
        .log-foot { font-size: 11.5px; color: var(--secondary-text-color); }
        .log-foot.err { color: var(--error-color, #d93025); }
        .empty { padding: 20px 8px; text-align: center; color: var(--secondary-text-color); font-size: 12.5px; }
        .empty.small { padding: 8px; text-align: left; }

        /* controls */
        .tile.repeat-on { background: rgba(3, 169, 244, .10); box-shadow: inset 0 0 0 1px rgba(3, 169, 244, .22); }
        .tile-s.repeat-live { display: flex; align-items: center; gap: 6px; }
        .tile-s.repeat-live .pulse { flex: 0 0 auto; }
        .tile-s.repeat-live b { font-weight: 650; color: var(--primary-text-color); }
        .pulse { width: 7px; height: 7px; border-radius: 50%; background: var(--primary-color, #03a9f4); animation: hm-pulse 1.6s ease-in-out infinite; flex: 0 0 auto; }
        @keyframes hm-pulse { 0%, 100% { opacity: .35; transform: scale(.85); } 50% { opacity: 1; transform: scale(1); } }
        .ctl-list { display: flex; flex-direction: column; border-radius: 10px; border: 1px solid var(--divider-color, rgba(127,127,127,.18)); overflow-y: auto; overflow-x: hidden; max-height: 380px; }
        .ctl-row { display: flex; align-items: center; gap: 8px; padding: 7px 10px; font-size: 12.5px; background: var(--card-background-color, #fff); }
        .ctl-row + .ctl-row { border-top: 1px solid var(--divider-color, rgba(127,127,127,.14)); }
        .ctl-time { color: var(--secondary-text-color); font-variant-numeric: tabular-nums; font-size: 11.5px; white-space: nowrap; }
        .ctl-main { flex: 1 1 auto; min-width: 0; display: flex; flex-wrap: wrap; gap: 4px 8px; align-items: baseline; }
        .ctl-label { font-weight: 600; color: var(--primary-text-color); }
        .ctl-payload { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.5px; color: var(--secondary-text-color); overflow-wrap: anywhere; }
        .ctl-rep { font-size: 11px; padding: 1px 6px; border-radius: 999px; background: rgba(127,127,127,.14); color: var(--secondary-text-color); white-space: nowrap; }
        .ctl-status { font-size: 11.5px; font-weight: 600; padding: 2px 8px; border-radius: 999px; white-space: nowrap; }
        .ctl-status.confirmed { background: rgba(46, 160, 67, .14); color: var(--success-color, #1f7a35); }
        .ctl-status.sent { background: rgba(127,127,127,.13); color: var(--secondary-text-color); }
        .ctl-status.failed { background: rgba(244, 67, 54, .12); color: var(--error-color, #d93025); }

        .toast { position: absolute; left: 50%; bottom: 14px; transform: translateX(-50%); max-width: calc(100% - 32px); padding: 8px 14px; border-radius: 10px; background: rgba(40, 44, 52, .94); color: #fff; font-size: 12.5px; box-shadow: 0 4px 14px rgba(0,0,0,.25); z-index: 5; }
        .toast.err { background: var(--error-color, #d93025); }

        @media (max-width: 960px) {
          .card-status, .card-features { grid-column: 1 / -1; }
        }
        @media (max-width: 640px) {
          .page { gap: 12px; }
          .cards { gap: 12px; }
          .card { padding: 13px 13px 14px; }
          .tile-v { font-size: 16px; }
          .log-list { max-height: 380px; }
        }
      `;
    }
  }

  /* ------------------------------------------------------------------ *
   * Visual editor
   * ------------------------------------------------------------------ */
  class HoymilesDiagnosticsEditor extends LitElement {
    static get properties() {
      return { _config: { type: Object } };
    }

    setConfig(config) {
      this._config = { ...config };
    }

    _field(key) {
      return (e) => {
        this._config = { ...this._config, [key]: e.target.value };
        this.dispatchEvent(new CustomEvent("config-changed", {
          detail: { config: this._config },
          bubbles: true,
          composed: true,
        }));
      };
    }

    render() {
      if (!this._config) return html``;
      return html`
        <div class="form">
          <label>dev_id</label>
          <input .value=${this._config.dev_id || ""}
            @change=${this._field("dev_id")} />
          <label>title</label>
          <input .value=${typeof this._config.title === "string" ? this._config.title : ""}
            placeholder="Diagnostics"
            @change=${this._field("title")} />
        </div>`;
    }

    static get styles() {
      return css`
        .form { display: flex; flex-direction: column; gap: 6px; padding: 4px 0; }
        label { font-size: 12px; color: var(--secondary-text-color); }
        input { font: inherit; font-size: 13px; padding: 8px 10px; border-radius: 9px;
                border: 1px solid var(--divider-color);
                background: var(--card-background-color, #fff);
                color: var(--primary-text-color); }
      `;
    }
  }

  if (!customElements.get("hoymiles-diagnostics-editor")) {
    customElements.define("hoymiles-diagnostics-editor", HoymilesDiagnosticsEditor);
  }
  if (!customElements.get("hoymiles-diagnostics")) {
    customElements.define("hoymiles-diagnostics", HoymilesDiagnostics);
  }

  window.customCards = window.customCards || [];
  if (!window.customCards.some((c) => c.type === "hoymiles-diagnostics")) {
    window.customCards.push({
      type: "hoymiles-diagnostics",
      name: "Hoymiles Diagnostics",
      description: "Diagnostics page for a Hoymiles micro storage device: bounded MQTT log, status, feature check and recent controls.",
      preview: false,
    });
  }
}

/* `ha-panel-lovelace` only exists on Lovelace routes, and `panel_custom` pages
 * may load this module too - wait for it instead of dereferencing undefined. */
function _hmDiagnosticsBoot() {
  if (customElements.get("ha-panel-lovelace")) return _hmDiagnosticsRegister();
  customElements.whenDefined("ha-panel-lovelace")
    .then(() => _hmDiagnosticsRegister())
    .catch(() => {});
}

_hmDiagnosticsBoot();
