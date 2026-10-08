const REFRESH_MS = 5 * 60 * 1000;

const MODEL_COLORS = {
  wrf: "rgba(76, 175, 80, 0.9)",
  arome: "rgba(255, 152, 0, 0.9)",
  arpege: "rgba(156, 39, 176, 0.9)",
  iconeu: "rgba(33, 150, 243, 0.9)",
  icond2: "rgba(233, 30, 99, 0.9)",
};

const MODEL_ORDER = ["wrf", "arome", "arpege", "iconeu", "icond2"];

function rainColor(mm) {
  if (mm >= 8) return "rgba(200, 30, 30, 0.9)";
  if (mm >= 3) return "rgba(120, 60, 220, 0.85)";
  if (mm >= 1) return "rgba(40, 110, 240, 0.85)";
  if (mm > 0) return "rgba(90, 160, 255, 0.7)";
  return "rgba(150, 180, 220, 0.25)";
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[char]));
}

function formatHour(timestamp) {
  return new Date(timestamp * 1000).toLocaleTimeString("fr-FR", {
    hour: "2-digit",
    minute: "2-digit",
  });
}

function formatFullDate(timestamp) {
  return new Date(timestamp * 1000).toLocaleString("fr-FR", {
    weekday: "short",
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function formatAge(seconds) {
  if (seconds < 90) return "just now";
  const minutes = Math.round(seconds / 60);
  if (minutes < 90) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  return `${hours} h ago`;
}

class MeteocielRainCard extends HTMLElement {
  constructor() {
    super();
    this._data = null;
    this._fetchedAt = 0;
    this._error = null;
    this._fetching = false;
    this._chart = null;
    this._chartRetries = 0;
  }

  setConfig(config) {
    const view = config.view || "ensemble";
    if (!["ensemble", "model", "tabs"].includes(view)) {
      throw new Error("Meteociel rain card: view must be 'ensemble', 'model' or 'tabs'");
    }
    if (view === "model" && !config.model) {
      throw new Error("Meteociel rain card: model view requires a 'model' option");
    }
    this.config = { hours: 48, cumulative: true, ...config, view };
    this._data = null;
    this._fetchedAt = 0;
    this._lastDrawKey = null;
    if (!this._activeTab) this._activeTab = "ensemble";
  }

  set hass(hass) {
    this._hass = hass;
    this._maybeFetch();
    this._draw();
  }

  connectedCallback() {
    this._draw();
  }

  getCardSize() {
    return 6;
  }

  getGridOptions() {
    const tabs = this.config?.view === "tabs";
    return {
      rows: 6,
      columns: tabs ? 12 : 6,
      min_rows: 4,
      min_columns: tabs ? 6 : 3,
    };
  }

  _maybeFetch() {
    if (this._fetching || Date.now() - this._fetchedAt < REFRESH_MS) return;
    this._fetching = true;
    fetch(`/local/meteociel/forecast.json?_=${Date.now()}`, { cache: "no-store" })
      .then((response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
      })
      .then((data) => {
        this._data = data;
        this._error = null;
      })
      .catch((error) => {
        if (!this._data) this._error = String(error);
      })
      .finally(() => {
        this._fetching = false;
        this._fetchedAt = Date.now();
        this._draw();
      });
  }

  _ensureDom() {
    if (this._dom) return;
    this.innerHTML = `
      <ha-card>
        <div class="meteociel-card">
          <div class="meteociel-header"></div>
          <div class="meteociel-tabs"></div>
          <div class="meteociel-chart"><canvas></canvas></div>
          <div class="meteociel-footer"></div>
        </div>
      </ha-card>
      <style>
        .meteociel-card { padding: 12px 16px 10px; }
        .meteociel-header { font-size: 1.05rem; font-weight: 500; margin-bottom: 8px; }
        .meteociel-tabs { display: none; gap: 2px; overflow-x: auto; border-bottom: 1px solid var(--divider-color, #e0e0e0); margin-bottom: 10px; }
        .meteociel-tab { border: none; background: none; color: var(--secondary-text-color); font: inherit; font-size: 0.85rem; padding: 6px 10px; cursor: pointer; border-bottom: 2px solid transparent; white-space: nowrap; }
        .meteociel-tab.active { color: var(--primary-color); border-bottom-color: var(--primary-color); font-weight: 500; }
        .meteociel-chart { position: relative; height: 280px; }
        .meteociel-footer { font-size: 0.8rem; color: var(--secondary-text-color); padding-top: 8px; line-height: 1.6; }
        .meteociel-footer .value { color: var(--primary-text-color); font-weight: 500; }
        .meteociel-footer .warn { color: var(--error-color); }
        .meteociel-footer .model { white-space: nowrap; }
      </style>`;
    this._dom = this.querySelector(".meteociel-card");
    this._header = this.querySelector(".meteociel-header");
    this._tabsEl = this.querySelector(".meteociel-tabs");
    this._footer = this.querySelector(".meteociel-footer");
    this._canvas = this.querySelector("canvas");
  }

  _draw() {
    if (!this.config) return;
    this._ensureDom();

    if (typeof Chart === "undefined") {
      this._footer.textContent = "Waiting for Chart.js to load...";
      if (this._chartRetries < 20) {
        this._chartRetries += 1;
        setTimeout(() => this._draw(), 500);
      }
      return;
    }
    this._chartRetries = 0;

    if (!this._data) {
      this._header.textContent = this.config.title || "Rain forecast";
      this._tabsEl.style.display = "none";
      this._footer.textContent = this._error
        ? `Meteociel data unavailable (${this._error})`
        : "Loading Meteociel forecast...";
      return;
    }

    const hourStart = Math.floor(Date.now() / 3600000) * 3600000;
    const hours = this.config.hours || 48;
    const windowEnd = hourStart + hours * 3600000;
    const inWindow = (point) => {
      const stamp = point.t * 1000;
      return stamp >= hourStart && stamp < windowEnd;
    };

    const updated = this._data.updated_ts || 0;
    const ageMinutes = Math.floor(Math.max(0, Date.now() / 1000 - updated) / 60);
    const drawKey = [
      updated,
      ageMinutes,
      hourStart,
      this.config.view,
      this._activeTab,
      hours,
    ].join("|");
    if (drawKey === this._lastDrawKey && this._chart) return;
    this._lastDrawKey = drawKey;

    if (this.config.view === "tabs") {
      this._drawTabs(inWindow);
    } else if (this.config.view === "model") {
      this._drawModel(inWindow);
    } else {
      this._drawEnsemble(inWindow);
    }
  }

  _drawModel(inWindow) {
    const model = this._data.models?.[this.config.model];
    const label = model?.label || this.config.model.toUpperCase();
    this._header.textContent = this.config.title || label;
    this._tabsEl.style.display = "none";
    this._renderContent(this._modelContent(this.config.model, inWindow));
  }

  _modelContent(modelKey, inWindow) {
    const model = this._data.models?.[modelKey];
    if (!model || !model.points?.length) return null;

    const points = model.points.filter(inWindow).slice(0, this.config.hours || 48);
    const labels = points.map((point) => formatHour(point.t));
    const datasets = [
      {
        type: "bar",
        label: "Pluie 1h",
        data: points.map((point) => point.mm),
        backgroundColor: points.map((point) => rainColor(point.mm)),
        borderWidth: 0,
        borderRadius: 2,
        order: 2,
      },
    ];

    if (this.config.cumulative) {
      let total = 0;
      const cumulative = points.map((point) => {
        total += point.mm;
        return Math.round(total * 10) / 10;
      });
      datasets.push({
        type: "line",
        label: "Cumul",
        data: cumulative,
        yAxisID: "y2",
        borderColor: "rgba(255, 111, 0, 1)",
        backgroundColor: "rgba(255, 111, 0, 0.2)",
        pointRadius: 0,
        borderWidth: 2,
        stepped: true,
        order: 1,
      });
    }

    const updated = this._data.updated_ts;
    const age = Math.max(0, Math.floor(Date.now() / 1000) - updated);
    const stale = age > 2 * 3600;
    const parts = [
      `Total 24h <span class="value">${model.total_24h.toFixed(1)} mm</span>`,
      `48h <span class="value">${model.total_48h.toFixed(1)} mm</span>`,
      `Peak <span class="value">${model.peak_1h.toFixed(1)} mm/h</span>`,
    ];
    let note = `Updated ${formatHour(updated)} (${formatAge(age)})`;
    if (model.error) {
      note = `<span class="warn">${escapeHtml(model.error)}</span> · ${note}`;
    } else if (stale) {
      note = `<span class="warn">stale data</span> · ${note}`;
    }

    return {
      labels,
      datasets,
      options: this._options(true, points),
      footer: `${parts.join(" · ")}<br>${note}`,
    };
  }

  _drawEnsemble(inWindow) {
    this._header.textContent = this.config.title || "Rain forecast - all models";
    this._tabsEl.style.display = "none";
    this._renderContent(this._ensembleContent(inWindow));
  }

  _ensembleContent(inWindow) {
    const ensemble = this._data.ensemble;
    if (!ensemble?.points?.length) return null;

    const points = ensemble.points
      .filter((point) => point.max !== null && inWindow(point))
      .slice(0, this.config.hours || 48);
    const labels = points.map((point) => formatHour(point.t));

    const datasets = [
      {
        type: "bar",
        label: "Model range",
        data: points.map((point) => [point.min, point.max]),
        backgroundColor: "rgba(40, 110, 240, 0.35)",
        borderColor: "rgba(40, 110, 240, 0.9)",
        borderWidth: 1,
        borderSkipped: false,
        order: 2,
      },
      {
        type: "line",
        label: "Mean",
        data: points.map((point) => point.mean),
        borderColor: "rgba(20, 60, 160, 1)",
        backgroundColor: "rgba(20, 60, 160, 1)",
        pointRadius: 0,
        borderWidth: 1.5,
        tension: 0.2,
        order: 1,
      },
    ];

    const updated = this._data.updated_ts;
    const age = Math.max(0, Math.floor(Date.now() / 1000) - updated);
    const stale = age > 2 * 3600;
    const modelBits = Object.entries(this._data.models || {})
      .map(([key, model]) => {
        const name = escapeHtml(model.label || key);
        const color = MODEL_COLORS[key] || "var(--primary-text-color)";
        const value = model.points?.length
          ? `${model.total_48h.toFixed(1)} mm (max ${model.peak_1h.toFixed(1)}/h)`
          : "n/a";
        return `<span class="model" style="color:${color}">${name}</span> <span class="value">${value}</span>`;
      })
      .join(" · ");

    const summary = [
      `48h optimistic <span class="value">${ensemble.total_48h_optimistic.toFixed(1)} mm</span>`,
      `pessimistic <span class="value">${ensemble.total_48h_pessimistic.toFixed(1)} mm</span>`,
      `24h pessimistic <span class="value">${ensemble.total_24h_pessimistic.toFixed(1)} mm</span>`,
    ].join(" · ");
    const note = stale
      ? `<span class="warn">stale data</span> · updated ${formatHour(updated)} (${formatAge(age)})`
      : `Updated ${formatHour(updated)} (${formatAge(age)})`;

    return {
      labels,
      datasets,
      options: this._options(false, points),
      footer: `${summary}<br>${modelBits}<br>${note}`,
    };
  }

  _drawTabs(inWindow) {
    const tabs = this._tabDefs();
    this._ensureTabs(tabs);
    this._tabsEl.style.display = "flex";
    this._header.textContent = this.config.title || "Rain forecast - all models";
    const content =
      this._activeTab === "ensemble"
        ? this._ensembleContent(inWindow)
        : this._modelContent(this._activeTab, inWindow);
    this._renderContent(content);
  }

  _tabDefs() {
    if (Array.isArray(this.config.tabs) && this.config.tabs.length) {
      return this.config.tabs.map((tab) =>
        typeof tab === "string" ? { key: tab, label: tab } : tab
      );
    }
    const defs = [{ key: "ensemble", label: "All models" }];
    for (const key of MODEL_ORDER) {
      defs.push({
        key,
        label: this._data?.models?.[key]?.label || key.toUpperCase(),
      });
    }
    return defs;
  }

  _ensureTabs(defs) {
    const signature = defs.map((tab) => `${tab.key}:${tab.label}`).join("|");
    if (this._tabSignature !== signature) {
      this._tabsEl.innerHTML = "";
      for (const tab of defs) {
        const button = document.createElement("button");
        button.className = "meteociel-tab";
        button.dataset.key = tab.key;
        button.textContent = tab.label;
        button.addEventListener("click", () => {
          this._activeTab = tab.key;
          this._updateActiveTab();
          this._draw();
        });
        this._tabsEl.appendChild(button);
      }
      this._tabSignature = signature;
    }
    if (!defs.some((tab) => tab.key === this._activeTab)) {
      this._activeTab = defs[0]?.key || "ensemble";
    }
    this._updateActiveTab();
  }

  _updateActiveTab() {
    for (const button of this._tabsEl.querySelectorAll(".meteociel-tab")) {
      button.classList.toggle("active", button.dataset.key === this._activeTab);
    }
  }

  _renderContent(content) {
    if (!content) {
      this._footer.textContent = "No Meteociel data available.";
      this._destroyChart();
      return;
    }
    this._footer.innerHTML = content.footer;
    this._renderChart(content.labels, content.datasets, content.options);
  }

  _options(withCumulative, points) {
    const options = {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: { mode: "index", intersect: false },
      scales: {
        x: {
          type: "category",
          ticks: { maxRotation: 0, autoSkip: true, maxTicksLimit: 12 },
          grid: { display: false },
        },
        y: {
          beginAtZero: true,
          title: { display: true, text: "mm/h" },
          ticks: { precision: 0 },
        },
      },
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            title: (items) => {
              if (!items.length) return "";
              const point = points[items[0].dataIndex];
              return point ? formatFullDate(point.t) : "";
            },
            label: (item) => {
              const raw = item.raw;
              if (Array.isArray(raw)) {
                return `Optimistic ${Number(raw[0]).toFixed(1)} -> pessimistic ${Number(raw[1]).toFixed(1)} mm/h`;
              }
              if (item.dataset.yAxisID === "y2") {
                return `Cumulative ${Number(item.parsed.y).toFixed(1)} mm`;
              }
              return `${Number(item.parsed.y).toFixed(1)} mm/h`;
            },
          },
        },
      },
    };

    if (withCumulative) {
      options.scales.y2 = {
        position: "right",
        beginAtZero: true,
        grid: { drawOnChartArea: false },
        title: { display: true, text: "mm cumulative" },
        ticks: { precision: 0 },
      };
    }
    return options;
  }

  _renderChart(labels, datasets, options) {
    this._destroyChart();
    try {
      this._chart = new Chart(this._canvas, {
        type: "bar",
        data: { labels, datasets },
        options,
      });
    } catch (error) {
      this._chart = null;
      const dangling = Chart.getChart(this._canvas);
      if (dangling) dangling.destroy();
      this._footer.textContent = `Chart rendering failed: ${error}`;
    }
  }

  _destroyChart() {
    if (this._chart) {
      this._chart.destroy();
      this._chart = null;
    }
    if (typeof Chart !== "undefined" && this._canvas) {
      const dangling = Chart.getChart(this._canvas);
      if (dangling) dangling.destroy();
    }
  }
}

customElements.define("meteociel-rain-card", MeteocielRainCard);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "meteociel-rain-card",
  name: "Meteociel Rain Card",
  description: "Hourly Meteociel rain forecast (48h): tabs per model or all models combined",
});
