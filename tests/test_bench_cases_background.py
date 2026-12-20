"""The background section's cases hold their controls offline (tests/bench_case_helper.py)."""

import pytest

from bench_case_helper import check_case, section_ids


@pytest.mark.parametrize("case_id", section_ids("background"))
async def test_case_holds_its_controls(case_id, tmp_path, bench_template):
    await check_case(case_id, tmp_path, bench_template)
