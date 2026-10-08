const PALETTE = ["#2196f3", "#ff9800", "#4caf50", "#9c27b0"];

function formatClock(date) {
  return date.toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" });
}

function formatAge(seconds) {
  if (seconds < 90) return "just now";
  const minutes = Math.round(seconds / 60);
  if (minutes < 90) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  return `${hours} h ago`;
}

class HistoryChartCard extends HTMLElement {
  constructor() {
    super();
    this._history = null;
    this._fetchedAt = 0;
    this._fetching = false;
    this._error = null;
    this._chart = null;
    this._chartRetries = 0;
    this._lastDrawKey = null;
  }

  setConfig(config) {
    if (!config.entities || !config.entities.length) {
      throw new Error("You need to define entities.");
    }
    const entities = config.entities.map((item) =>
      typeof item === "string" ? { entity: item } : item
    );
    this.config = { hours_to_show: 72, ...config, entities };
    this._history = null;
    this._fetchedAt = 0;
    this._lastDrawKey = null;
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
    return 5;
  }

  getGridOptions() {
    return {
      rows: 5,
      columns: 12,
      min_rows: 3,
      min_columns: 6,
    };
  }

  _maybeFetch() {
    if (this._fetching || !this._hass) return;
    if (Date.now() - this._fetchedAt < 5 * 60 * 1000) return;
    this._fetching = true;
    const hours = this.config.hours_to_show || 72;
    const end = new Date();
    const start = new Date(end.getTime() - hours * 3600 * 1000);
    const ids = this.config.entities.map((item) => item.entity).join(",");
    const path =
      `history/period/${start.toISOString()}` +
      `?end_time=${encodeURIComponent(end.toISOString())}` +
      `&filter_entity_id=${ids}&no_attributes`;
    this._hass
      .callApi("GET", path)
      .then((result) => {
        this._history = this._parseHistory(result);
        this._error = null;
      })
      .catch((error) => {
        this._error = String(error);
      })
      .finally(() => {
        this._fetching = false;
        this._fetchedAt = Date.now();
        this._draw();
      });
  }

  _parseHistory(result) {
    const series = {};
    for (const entityHistory of result || []) {
      for (const state of entityHistory || []) {
        const id = state.entity_id;
        if (!id) continue;
        const value = Number.parseFloat(state.state);
        if (!Number.isFinite(value)) continue;
        const stamp = new Date(state.last_changed || state.last_updated).getTime();
        if (!Number.isFinite(stamp)) continue;
        if (!series[id]) series[id] = [];
        series[id].push({ x: stamp, y: value });
      }
    }
    for (const points of Object.values(series)) {
      points.sort((a, b) => a.x - b.x);
    }
    return series;
  }

  _ensureDom() {
    if (this._dom) return;
    this.innerHTML = `
      <ha-card>
        <div class="history-chart-card">
          <div class="history-chart-header"></div>
          <div class="history-chart-canvas"><canvas></canvas></div>
          <div class="history-chart-footer"></div>
        </div>
      </ha-card>
      <style>
        .history-chart-card { padding: 12px 16px 10px; }
        .history-chart-header { font-size: 1.05rem; font-weight: 500; margin-bottom: 8px; }
        .history-chart-canvas { position: relative; height: 260px; }
        .history-chart-footer { font-size: 0.8rem; color: var(--secondary-text-color); padding-top: 8px; }
        .history-chart-footer .warn { color: var(--error-color); }
      </style>`;
    this._dom = this.querySelector(".history-chart-card");
    this._header = this.querySelector(".history-chart-header");
    this._footer = this.querySelector(".history-chart-footer");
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

    this._header.textContent = this.config.title || "History";

    if (!this._history) {
      this._footer.textContent = this._error
        ? `History unavailable (${this._error})`
        : "Loading history...";
      return;
    }

    const drawKey = `${this._fetchedAt}|${this.config.hours_to_show}`;
    if (drawKey === this._lastDrawKey && this._chart) return;
    this._lastDrawKey = drawKey;

    const axisUnits = { left: "", right: "" };
    const datasets = this.config.entities.map((item, index) => {
      const stateObj = this._hass?.states?.[item.entity];
      const unit = stateObj?.attributes?.unit_of_measurement || "";
      let axis = item.y_axis;
      if (axis !== "left" && axis !== "right") axis = index === 0 ? "left" : "right";
      if (!axisUnits[axis]) axisUnits[axis] = unit;
      const axisId = axis === "right" ? "y2" : "y";
      const color = item.color || PALETTE[index % PALETTE.length];
      const name = item.name || stateObj?.attributes?.friendly_name || item.entity;
      return {
        type: "line",
        label: name,
        data: this._history[item.entity] || [],
        yAxisID: axisId,
        borderColor: color,
        backgroundColor: color,
        pointRadius: 0,
        borderWidth: 2,
        tension: 0.2,
        spanGaps: true,
      };
    });

    const options = {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: { mode: "nearest", axis: "x", intersect: false },
      scales: {
        x: {
          type: "time",
          time: {
            tooltipFormat: "dd/MM HH:mm",
            displayFormats: { hour: "HH:mm", day: "dd/MM" },
          },
          ticks: { maxRotation: 0, autoSkip: true, maxTicksLimit: 12 },
          grid: { display: false },
        },
        y: {
          position: "left",
          beginAtZero: false,
          title: { display: Boolean(axisUnits.left), text: axisUnits.left },
        },
        y2: {
          position: "right",
          beginAtZero: true,
          grid: { drawOnChartArea: false },
          title: { display: Boolean(axisUnits.right), text: axisUnits.right },
        },
      },
      plugins: {
        legend: { display: true, labels: { boxWidth: 12, usePointStyle: true } },
        tooltip: {
          callbacks: {
            label: (item) => {
              const unit = axisUnits[item.dataset.yAxisID === "y2" ? "right" : "left"] || "";
              return `${item.dataset.label}: ${Number(item.parsed.y).toFixed(2)} ${unit}`.trim();
            },
          },
        },
      },
    };

    this._renderChart(datasets, options);

    const age = Math.max(0, Math.floor(Date.now() / 1000 - this._fetchedAt / 1000));
    const note = `Updated ${formatClock(new Date(this._fetchedAt))} (${formatAge(age)})`;
    this._footer.innerHTML = this._error
      ? `<span class="warn">${this._error}</span> · ${note}`
      : note;
  }

  _renderChart(datasets, options) {
    this._destroyChart();
    try {
      this._chart = new Chart(this._canvas, {
        type: "line",
        data: { datasets },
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

customElements.define("history-chart-card", HistoryChartCard);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "history-chart-card",
  name: "History Chart Card",
  description: "History line chart with two y-axes (left/right) and one color per entity",
});
