class ChartCard extends HTMLElement {
  // Whenever the state changes, a new `hass` object is set. Use this to
  // update your content.
  set hass(hass) {
    // Initialize the content if it's not there yet.
    if (!this.content) {
      this.innerHTML = `
        <ha-card header="${this.config.title || 'Chart Card'}">
          <div class="card-content">
            <canvas></canvas>
          </div>
        </ha-card>
      `;
      this.content = this.querySelector("div");
      this.canvas = this.querySelector("canvas");
    }

    const datasets = hass.states[this.config.entity]?.attributes?.chart_datasets || [];

    if (typeof Chart === "undefined") {
      this._showChartMessage("Waiting for Chart.js to load...");
      if ((this.chartRetries = (this.chartRetries || 0) + 1) <= 20) {
        setTimeout(() => {
          this.hass = hass;
        }, 500);
      }
      return;
    }
    this.chartRetries = 0;

    if (datasets.length > 0) {
      this._restoreCanvas();
      this.chart?.destroy();
      try {
        this.chart = new Chart(this.canvas, {
          data: {
            datasets: datasets.map(dataset => ({
              type: 'line', // Default to line if type is not specified
              label: 'Dataset',
              data: [],
              ...dataset
            })),
          },
          options: {
            scales: {
              x: {
                type: 'time',
                time: {
                  unit: 'day', // Adjust the time unit as needed
                },
              },
            },
          }
        });
      } catch (error) {
        this.chart = null;
        const dangling = Chart.getChart(this.canvas);
        if (dangling) dangling.destroy();
        this._showChartMessage(`Chart error: ${error}`);
      }
    } else {
      this._showChartMessage(`No data available for entity ${this.config.entity}. Please ensure it has the correct attributes.`);
    }
  }

  _showChartMessage(message) {
    this.chart?.destroy();
    this.chart = null;
    let messageEl = this.querySelector(".chart-message");
    if (!messageEl) {
      messageEl = document.createElement("div");
      messageEl.className = "chart-message";
      messageEl.style.padding = "16px";
      this.content.appendChild(messageEl);
    }
    messageEl.textContent = message;
    this.canvas.style.display = "none";
  }

  _restoreCanvas() {
    const messageEl = this.querySelector(".chart-message");
    if (messageEl) messageEl.remove();
    this.canvas.style.display = "";
  }

  // The user supplied configuration. Throw an exception and Home Assistant
  // will render an error card.
  setConfig(config) {
    if (!config.entity) {
      throw new Error("You need to define an entity.");
    }

    this.config = config;
  }

  // The height of your card. Home Assistant uses this to automatically
  // distribute all cards over the available columns in masonry view
  getCardSize() {
    return 6;
  }

  // The rules for sizing your card in the grid in sections view
  getGridOptions() {
    return {
      rows: 6,
      columns: 6,
      min_rows: 6,
      max_rows: 6,
    };
  }
}

customElements.define("chart-card", ChartCard);