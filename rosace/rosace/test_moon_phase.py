"""Tests of moon_phase.py."""

from datetime import datetime, timezone

import pytest
from matplotlib.figure import Figure

from rosace.moon_phase import draw_moon_phase


@pytest.mark.parametrize("day, arrow", [(14, "↗"), (28, "↘")])   # new Moon on 2026-12-09, full on 12-24
def test_moon_phase(day, arrow):
    figure = Figure()
    draw_moon_phase(figure, datetime(2026, 12, day, 22, tzinfo=timezone.utc), 0.9, 0.9)
    texts = [t.get_text() for t in figure.texts]
    assert texts[0] == arrow and texts[1].startswith("Moon ") and texts[1].endswith(" %")
