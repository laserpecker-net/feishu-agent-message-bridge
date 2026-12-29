import pytest

from bridge.desk_inputs import parse_sheet, total

HEADER = "日期,产品,站点,口径,线索数\n"
ROWS = (
    "2026-05-01,P1,US,站点留资,12\n"
    "2026-05-02,P1,US,站点留资,0\n"
)

def test_parse_sheet_csv_and_tsv_keep_explicit_zero():
    expected = {
        "product": "P1", "site": "US", "metric": "站点留资",
        "days": {"2026-05-01": 12, "2026-05-02": 0},
    }
    assert parse_sheet(HEADER + ROWS) == expected
    assert parse_sheet((HEADER + ROWS).replace(",", "\t")) == expected

@pytest.mark.parametrize("rows", [
    "2026-05-01,P1,US,站点留资,1\n2026-05-02,P1,US,广告归因,2",
    "2026-05-01,P1,US,站点留资,1\n2026-05-02,P2,US,站点留资,2",
    "2026-05-01,P1,US,站点留资,1\n2026-05-02,P1,CN,站点留资,2",
    "2026-05-01,P1,US,站点留资,1\n2026-05-01,P1,US,站点留资,2",
    "2026-05-01,P1,US,站点留资,1.5",
    "2026-05-01,P1,US,站点留资,-1",
    "2026-05-01,P1,US,站点留资,",
    "2026-05-01,P1,US,站点留资,1,示例,10000",
    "2026-05-01,=1+1,US,站点留资,1",
    "2026/05/01,P1,US,站点留资,1",
    "2026-05-01,P1,US,点击,1",
])
def test_parse_sheet_rejects_invalid_rows(rows):
    with pytest.raises(ValueError):
        parse_sheet(HEADER + rows)

def _sheet():
    return parse_sheet(HEADER + ROWS + "2026-05-03,P1,US,站点留资,7\n")

def test_total_inclusive_and_explicit_zero():
    sheet = _sheet()
    assert total(sheet, "2026-05-01", "2026-05-03") == 19
    assert total(sheet, "2026-05-02", "2026-05-02") == 0

def test_total_rejects_missing_reversed_and_no_data():
    sheet = _sheet()
    empty = {"product": "P1", "site": "US", "metric": "站点留资", "days": {}}
    with pytest.raises(ValueError):
        total(sheet, "2026-05-01", "2026-05-04")
    with pytest.raises(ValueError):
        total(sheet, "2026-05-03", "2026-05-01")
    with pytest.raises(ValueError):
        total(empty, "2026-05-01", "2026-05-01")
