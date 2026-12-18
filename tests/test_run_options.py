"""Tests for dia.pipeline.run_options."""

import pytest

from dia.pipeline.run_options import RunOptions


def test_the_defaults_do_everything():
    assert RunOptions() == RunOptions(limit=None, retry_failed=False, departments=None)


def test_a_limit_below_one_is_refused():
    with pytest.raises(ValueError, match="limit"):
        RunOptions(limit=0)


def test_an_empty_list_of_departments_is_refused():
    with pytest.raises(ValueError, match="departments"):
        RunOptions(departments=())
