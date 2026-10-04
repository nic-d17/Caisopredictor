"""The forecast band chart written next to each forecast, and for a replayed day on request.
matplotlib is imported inside `_plot_curve`, so importing the forecaster stays light and `predict`
writes its CSV before matplotlib is first loaded. The backtest draws its horizon curve inline."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd


def _plot_curve(table: pd.DataFrame, node: str, target: date, path: Path,
                actual: np.ndarray | None = None) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    x = table["he_pt"].to_numpy()
    fig, ax = plt.subplots(figsize=(9, 4.5))
    ax.fill_between(x, table["p10"], table["p90"], alpha=0.25, label="P10-P90")
    ax.plot(x, table["p50"], marker="o", lw=2, label="P50")
    if actual is not None:
        ax.plot(x, actual, marker="x", lw=1.5, ls="--", color="black", label="actual")
    ax.set_xlabel("Hour ending (Pacific)")
    ax.set_ylabel("$/MWh")
    ax.set_title(f"CAISO DAM {node} - {target} (weather-driven estimate)")
    ax.set_xticks(range(1, len(x) + 1, 2))
    ax.grid(alpha=0.3)
    ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)
