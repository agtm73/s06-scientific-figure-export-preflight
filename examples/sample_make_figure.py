"""Minimal make_figure() example for the export/preflight skill."""
import numpy as np
import matplotlib.pyplot as plt


def make_figure():
    x = np.linspace(0.0, 2.0 * np.pi, 80)
    fig, ax = plt.subplots(figsize=(3.2, 2.2))
    ax.plot(x, np.sin(x), linewidth=1.0, label="sin(x)")
    ax.plot(x, np.cos(x), linewidth=1.0, linestyle="--", label="cos(x)")
    ax.set_xlabel("Time (s)")
    ax.set_ylabel("Amplitude (mV)")
    ax.legend(frameon=False, fontsize=7)
    return fig
