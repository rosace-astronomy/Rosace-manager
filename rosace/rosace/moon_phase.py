# SPDX-License-Identifier: GPL-3.0-or-later
"""The Moon's phase drawn on a page: shared by the night report and the
observation summary."""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
from matplotlib.figure import Figure
from matplotlib.offsetbox import AnnotationBbox, DrawingArea
from matplotlib.patches import Circle, Polygon

from .astro_math import moon_illuminated_fraction

MOON_LIT, MOON_DARK, INK = "#f6e7b0", "#4a4a48", "#191919"


def draw_moon_phase(figure: Figure, at: datetime, x: float, y: float, radius: float = 17) -> None:
    """The Moon's disc centred on (x, y) (fractions of the page), `radius` in
    points, with its lit part as seen from the northern hemisphere (right side
    when waxing; the disc's tilt in the sky is not shown). On its left, its
    illuminated fraction and an arrow, up when it is waxing and down when it
    is waning."""
    lit = moon_illuminated_fraction(at)
    waxing = moon_illuminated_fraction(at + timedelta(hours=1)) > lit
    angles = np.linspace(-np.pi / 2, np.pi / 2, 60)
    side = 1 if waxing else -1
    limb_and_terminator = np.column_stack([
        side * np.concatenate([np.cos(angles), (1 - 2 * lit) * np.cos(angles[::-1])]),
        np.concatenate([np.sin(angles), np.sin(angles[::-1])])])
    area = DrawingArea(2 * radius, 2 * radius)
    area.add_artist(Circle((radius, radius), radius, facecolor=MOON_DARK, edgecolor="none"))
    area.add_artist(Polygon(radius + radius * limb_and_terminator, facecolor=MOON_LIT, edgecolor="none"))
    area.add_artist(Circle((radius, radius), radius, facecolor="none", edgecolor=MOON_DARK, lw=0.8))
    figure.add_artist(AnnotationBbox(area, (x, y), xycoords="figure fraction", frameon=False))
    point = 1 / (72 * figure.get_figwidth())   # one point, as a fraction of the page's width
    figure.text(x - (radius + 14) * point, y, "↗" if waxing else "↘", ha="center", va="center", fontsize=19,
                fontweight="bold", color=INK)
    figure.text(x - (radius + 25) * point, y, f"Moon {100 * lit:.0f} %", ha="right", va="center", fontsize=10, color=INK)
