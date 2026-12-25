"""
Regression tests for PRISM Financial Progress calculation, anomaly detection,
admin overrides/additions, API parity, and repository ingestion handling.
"""

import os
import pytest
import tempfile
from pathlib import Path
from fastapi.testclient import TestClient

from backend.main import app
import backend.config as config
from backend.models.project import PaimanaObservation
from backend.repositories.paimana_repository import (
    PaimanaRepository,
    calculate_financial_progress,
    build_financial_anomaly,
    paimana_repository,
)
from backend.services.admin_service import AdminService, close_db_connection

client = TestClient(app)


# ---------------------------------------------------------------------------
# 1–5: Pure calculation & anomaly helper tests
# ---------------------------------------------------------------------------
def test_normal_expenditure():
    assert calculate_financial_progress(500.0, 1000.0) == 50.0


def test_zero_expenditure():
    assert calculate_financial_progress(0.0, 1000.0) == 0.0


def test_missing_expenditure_returns_none():
    assert calculate_financial_progress(None, 1000.0) is None
    assert calculate_financial_progress(float("nan"), 1000.0) is None
    assert calculate_financial_progress(500.0, None) is None
    assert calculate_financial_progress(None, None) is None


def test_zero_and_invalid_revised_cost_safely_handled():
    assert calculate_financial_progress(500.0, 0.0) is None
    assert calculate_financial_progress(0.0, 0.0) is None
    assert calculate_financial_progress(500.0, -100.0) is None
    assert calculate_financial_progress(-50.0, 1000.0) is None
    assert calculate_financial_progress(float("inf"), 1000.0) is None


def test_expenditure_above_revised_cost_not_capped_and_flagged():
    fin_pct = calculate_financial_progress(3066.05, 1480.7)
    assert fin_pct == 207.07
    assert fin_pct > 100.0

    obs = [
        PaimanaObservation(
            report_month="2026-05",
            project_id="T-ANOM",
            project_name="Test Anomaly",
            agency="Test",
            state="Maharashtra",
            original_cost_cr=255.97,
            revised_cost_cr=1480.7,
            cumulative_expenditure_cr=1516.11,
            physical_progress_pct=65.0,
            expenditure_pct_of_revised_cost=102.39,
        ),
        PaimanaObservation(
            report_month="2026-06",
            project_id="T-ANOM",
            project_name="Test Anomaly",
            agency="Test",
            state="Maharashtra",
            original_cost_cr=255.97,
            revised_cost_cr=1480.7,
            cumulative_expenditure_cr=3066.05,
            physical_progress_pct=65.0,
            expenditure_pct_of_revised_cost=207.07,
        ),
    ]
    exceeds, msg = build_financial_anomaly(obs, 3066.05, 1480.7, fin_pct)
    assert exceeds is True
    assert msg is not None
    assert "207.07%" in msg
    assert "3,066.05" in msg
    assert "1,480.70" in msg
    assert "May 2026" in msg


def test_csv_ingestion_missing_expenditure_not_zero():
    csv_content = (
        "report_month,project_id,project_name,agency,state,"
        "original_cost_cr,revised_cost_cr,cumulative_expenditure_cr,physical_progress_pct\n"
        "2026-07,CSV-MISS,Missing Spend Project,NHAI,Bihar,1000,1200,,40.0\n"
        "2026-07,CSV-ZERO,Zero Spend Project,NHAI,Bihar,1000,1200,0,10.0\n"
        "2026-07,CSV-ZREV,Zero Rev Cost Project,NHAI,Bihar,0,0,100,20.0\n"
        "2026-07,CSV-NORM,Normal Project,NHAI,Bihar,800,1000,500,55.0\n"
        "2026-07,CSV-OVER,Over Spend Project,NHAI,Bihar,800,1000,1250,60.0\n"
    )
    with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False, encoding="utf-8") as tmp:
        tmp.write(csv_content)
        tmp_path = tmp.name

    old_db = config.ADMIN_DB_PATH
    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            config.ADMIN_DB_PATH = str(Path(tmpdir) / "test_admin.db")
            close_db_connection()
            AdminService.init_db()

            repo = PaimanaRepository(excel_path=str(Path(tmpdir) / "nonexistent.xlsx"), csv_path=tmp_path)
            repo.load(force=True)

            p_miss = repo.get_project_by_id("CSV-MISS")
            assert p_miss is not None
            assert p_miss.cumulativeExpenditureCr is None
            assert p_miss.financialProgressPercent is None
            assert p_miss.expenditurePctOfRevisedCost is None
            assert p_miss.monthlyTrend[0].expenditurePctOfRevisedCost is None
            assert p_miss.expenditureExceedsRevisedCost is False

            p_zero = repo.get_project_by_id("CSV-ZERO")
            assert p_zero.cumulativeExpenditureCr == 0.0
            assert p_zero.financialProgressPercent == 0.0
            assert p_zero.expenditurePctOfRevisedCost == 0.0

            p_zrev = repo.get_project_by_id("CSV-ZREV")
            assert p_zrev.financialProgressPercent is None
            assert p_zrev.expenditurePctOfRevisedCost is None

            p_norm = repo.get_project_by_id("CSV-NORM")
            assert p_norm.financialProgressPercent == 50.0
            assert p_norm.expenditurePctOfRevisedCost == 50.0
            assert p_norm.expenditureExceedsRevisedCost is False

            p_over = repo.get_project_by_id("CSV-OVER")
            assert p_over.financialProgressPercent == 125.0
            assert p_over.expenditurePctOfRevisedCost == 125.0
            assert p_over.expenditureExceedsRevisedCost is True
            assert p_over.financialProgressAnomaly is not None
        finally:
            config.ADMIN_DB_PATH = old_db
            close_db_connection()
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)


# ---------------------------------------------------------------------------
# 6–8: Admin-added projects, cost overrides, expenditure overrides
# ---------------------------------------------------------------------------
@pytest.fixture
def isolated_admin_env():
    old_db = config.ADMIN_DB_PATH
    with tempfile.TemporaryDirectory() as tmpdir:
        config.ADMIN_DB_PATH = str(Path(tmpdir) / "admin_fin_test.db")
        close_db_connection()
        AdminService.init_db()
        paimana_repository.ensure_loaded()
        paimana_repository.apply_admin_layer()
        yield
        config.ADMIN_DB_PATH = old_db
        close_db_connection()
        paimana_repository.apply_admin_layer()


def test_admin_added_project_financial_progress_parity(isolated_admin_env):
    pid = "PRISM_FIN_ADD_01"
    created = paimana_repository.add_admin_project(
        {
            "id": pid,
            "name": "Admin Fin Progress Test",
            "sector": "Road Transport & Highways",
            "state": "Maharashtra",
            "implementingAgency": "NHAI",
            "originalCostCr": 800.0,
            "revisedCostCr": 1000.0,
            "cumulativeExpenditureCr": 500.0,
            "physicalProgressPercent": 45.0,
        },
        user="test_admin",
    )
    assert created.financialProgressPercent == 50.0
    assert created.expenditurePctOfRevisedCost == 50.0
    assert created.expenditureExceedsRevisedCost is False
    assert created.monthlyTrend
    assert created.monthlyTrend[-1].expenditurePctOfRevisedCost == 50.0
    obs = paimana_repository.get_project_observations(pid)
    assert obs[-1].expenditure_pct_of_revised_cost == 50.0


def test_admin_cost_and_expenditure_overrides(isolated_admin_env):
    # Pick real project 701396 (Lower Pedhi) and test overrides without mutating official base
    pid = "701396"
    base_proj = paimana_repository.get_project_by_id(pid)
    assert base_proj is not None
    assert base_proj.financialProgressPercent == 207.07

    # Override revised cost upward so ratio drops below 100%
    p_cost = paimana_repository.update_admin_project(
        pid, {"revisedCostCr": 6132.10}, user="test_admin", reason="Cost revision test"
    )
    assert p_cost.financialProgressPercent == 50.0
    assert p_cost.expenditurePctOfRevisedCost == 50.0
    assert p_cost.expenditureExceedsRevisedCost is False
    assert p_cost.monthlyTrend[-1].expenditurePctOfRevisedCost == 50.0
    assert paimana_repository.get_project_observations(pid)[-1].expenditure_pct_of_revised_cost == 50.0

    # Override cumulative expenditure upward above revised cost
    p_exp = paimana_repository.update_admin_project(
        pid, {"cumulativeExpenditureCr": 7358.52}, user="test_admin", reason="Spend override test"
    )
    assert p_exp.financialProgressPercent == 120.0
    assert p_exp.expenditurePctOfRevisedCost == 120.0
    assert p_exp.expenditureExceedsRevisedCost is True
    assert p_exp.financialProgressAnomaly is not None
    assert p_exp.monthlyTrend[-1].expenditurePctOfRevisedCost == 120.0

    # Override revised cost to 0 -> must clear stale percentage to None
    p_zero = paimana_repository.update_admin_project(
        pid, {"revisedCostCr": 0.0}, user="test_admin", reason="Zero denom test"
    )
    assert p_zero.financialProgressPercent is None
    assert p_zero.expenditurePctOfRevisedCost is None
    assert p_zero.expenditureExceedsRevisedCost is False
    assert p_zero.monthlyTrend[-1].expenditurePctOfRevisedCost is None

    # Removing overrides restores authoritative Lower Pedhi source figures
    p_restored = paimana_repository.remove_admin_override(pid, user="test_admin")
    assert p_restored.revisedCostCr == 1480.7
    assert p_restored.cumulativeExpenditureCr == 3066.05
    assert p_restored.financialProgressPercent == 207.07
    assert p_restored.expenditureExceedsRevisedCost is True


# ---------------------------------------------------------------------------
# 9: Real PAIMANA project dossier / list / observations API parity
# ---------------------------------------------------------------------------
def test_real_paimana_lower_pedhi_api_parity():
    # Ensure we are querying PAIMANA mode
    detail_res = client.get("/api/projects/701396")
    assert detail_res.status_code == 200
    d = detail_res.json()

    assert d["name"] == "Lower Pedhi Project"
    assert d["originalCostCr"] == 255.97
    assert d["revisedCostCr"] == 1480.7
    assert d["cumulativeExpenditureCr"] == 3066.05
    assert d["physicalProgressPercent"] == 65.0
    assert d["expenditurePctOfRevisedCost"] == 207.07
    assert d["financialProgressPercent"] == 207.07
    assert d["expenditureExceedsRevisedCost"] is True
    assert d["financialProgressAnomaly"] is not None

    # List API parity
    list_res = client.get("/api/projects?search=Lower+Pedhi")
    assert list_res.status_code == 200
    items = [p for p in list_res.json()["projects"] if p["id"] == "701396"]
    assert len(items) == 1
    assert items[0]["financialProgressPercent"] == d["financialProgressPercent"]
    assert items[0]["expenditurePctOfRevisedCost"] == d["expenditurePctOfRevisedCost"]
    assert items[0]["expenditureExceedsRevisedCost"] is True

    # History / Observations API parity
    hist_res = client.get("/api/projects/701396/history")
    assert hist_res.status_code == 200
    obs = hist_res.json()["observations"]
    assert len(obs) == 4
    assert obs[-1]["expenditure_pct_of_revised_cost"] == 207.07
    assert d["monthlyTrend"][-1]["expenditurePctOfRevisedCost"] == 207.07


def test_real_paimana_normal_project_api_has_financial_progress():
    # Pick a normal project with 0 < financialProgressPercent <= 100
    paimana_repository.ensure_loaded()
    sample = next(
        p for p in paimana_repository.projects_map.values()
        if p.financialProgressPercent is not None and 10.0 <= p.financialProgressPercent <= 95.0
    )
    res = client.get(f"/api/projects/{sample.id}")
    assert res.status_code == 200
    d = res.json()
    expected = calculate_financial_progress(sample.cumulativeExpenditureCr, sample.revisedCostCr)
    assert d["financialProgressPercent"] == sample.expenditurePctOfRevisedCost
    assert abs(d["financialProgressPercent"] - expected) <= 0.01
    assert d["expenditureExceedsRevisedCost"] is False
    assert d["financialProgressAnomaly"] is None
