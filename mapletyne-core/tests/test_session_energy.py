"""Regression tests for session_energy when meterStart is 0 Wh (Phase 6.2)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from ocpp16.meter import session_energy  # noqa: E402


def test_session_energy_with_zero_meter_start():
    assert session_energy(3.0, 0.0) == 3.0


def test_session_energy_with_nonzero_meter_start():
    assert abs(session_energy(10.5, 2500.0) - 8.0) < 1e-9


def test_session_energy_never_negative():
    assert session_energy(1.0, 5000.0) == 0.0
    assert session_energy(0.0, 0.0) == 0.0
    assert session_energy(3.0, -100.0) == 0.0
