"""Dashboard reads approved fields; public shell never reads a private portfolio."""

import json
from pathlib import Path
import sqlite3
import pytest

from sequoia_x.reporting.dashboard import dataset, export_dashboard
from sequoia_x.reporting.paper import PaperBook


def test_empty_dashboard_does_not_initialize_or_modify_a_ledger(tmp_path):
    root = tmp_path / "empty"
    data = dataset(root)
    assert not root.exists()
    assert data["markets"]["A"]["currency"] == "CNY"
    assert data["markets"]["US"]["currency"] == "USD"
    assert data["markets"]["A"]["history"] == []


def fixture_report(root, name="微软"):
    path = root / "paper/daily/2026-10-23-US"
    path.mkdir(parents=True)
    obj = {"demo": False, "private_secret": "SHOULD_NOT_EXPORT", "markets": [{
        "market": "US", "as_of": "2026-10-23", "pool_size": 1, "items": [{
            "symbol": "MSFT", "name": name, "status": "待核验", "valuation": {"status": "待核验",
            "private_notes": "SHOULD_NOT_EXPORT"}, "raw_price": 100, "credential": "SHOULD_NOT_EXPORT"}],
        "candidate_count": 0, "complete": False}]}
    (path / "report.json").write_text(json.dumps(obj))
    return path


def test_whitelist_never_exports_secret_files_or_internal_fields(tmp_path):
    fixture_report(tmp_path)
    (tmp_path / ".env").write_text("FEISHU_REPORT_WEBHOOK_URL=SHOULD_NOT_EXPORT")
    data = dataset(tmp_path)
    raw = json.dumps(data)
    assert "SHOULD_NOT_EXPORT" not in raw
    assert "MSFT" in raw and data["markets"]["US"]["candidate_count"] == 0


def test_export_escapes_script_termination_and_is_self_contained(tmp_path):
    fixture_report(tmp_path, name="</script><script>alert('xss')</script>")
    result = export_dashboard(tmp_path, tmp_path / "dashboard")
    text = result.read_text()
    assert "<script>alert('xss')</script>" not in text
    assert "\\u003c/script\\u003e" in text
    assert "__CSS__" not in text and "__JS__" not in text and "__DATA__" not in text
    assert "connect-src 'none'" in text and 'script src=' not in text


def test_public_page_is_empty_and_never_reads_real_files(tmp_path):
    fixture_report(tmp_path)
    p = export_dashboard(tmp_path, tmp_path / "public", public=True)
    data = json.loads(p.with_name("dashboard.json").read_text())
    assert data["audience"] == "public" and "MSFT" not in json.dumps(data)
    assert "DEMO_" not in p.read_text() and "演示" not in p.read_text()
    assert all(not m[field] for m in data["markets"].values()
               for field in ("observations", "positions", "history", "orders", "fills", "weekly"))


def test_export_does_not_mutate_account_and_keeps_currencies_separate(tmp_path):
    path = tmp_path / "_state/paper.sqlite"
    book = PaperBook(path)
    with book.connect() as c:
        c.execute("INSERT INTO snapshots VALUES ('A','2026-10-23','1100','1000','0','[]',1)")
        c.execute("INSERT INTO snapshots VALUES ('US','2026-10-23',NULL,'2000','0','[]',0)")
    before = path.read_bytes()
    data = dataset(tmp_path)
    assert path.read_bytes() == before
    assert data["markets"]["A"]["history"][0]["pnl"] == 100
    assert data["markets"]["US"]["history"][0]["pnl"] is None
    assert data["markets"]["US"]["history"][0]["return"] is None


def test_public_data_export_keeps_simulation_values_and_excludes_secrets(tmp_path):
    fixture_report(tmp_path)
    book = PaperBook(tmp_path / "_state/paper.sqlite")
    with book.connect() as c:
        c.execute("INSERT INTO snapshots VALUES ('US','2026-10-23','1100','1000','0','[]',1)")
    (tmp_path / '.env').write_text('SEQUOIA_STATE_KEY=SHOULD_NOT_EXPORT')
    path = export_dashboard(tmp_path, tmp_path / 'published', public_data=True)
    data = json.loads(path.with_name('dashboard.json').read_text())
    assert data['audience'] == 'published'
    assert data['markets']['US']['history'][0]['pnl'] == 100
    assert data['markets']['US']['observations'][0]['symbol'] == 'MSFT'
    assert 'SHOULD_NOT_EXPORT' not in path.read_text()
    assert {p.name for p in path.parent.iterdir()} == {'index.html', 'dashboard.json', '.nojekyll'}


def test_public_data_export_rejects_missing_ledger_and_conflicting_modes(tmp_path):
    with pytest.raises(ValueError, match='缺少模拟账本快照'):
        export_dashboard(tmp_path, tmp_path / 'published', public_data=True)
    with pytest.raises(ValueError, match='不能同时启用'):
        export_dashboard(tmp_path, tmp_path / 'published', public=True, public_data=True)
    assert not (tmp_path / 'published').exists()


def test_public_deployment_requires_authorization_and_limits_uploaded_files():
    assert not Path('.github/workflows/dashboard-demo.yml').exists()
    text = Path('.github/workflows/dashboard-pages.yml').read_text()
    assert "vars.SEQUOIA_DASHBOARD_PUBLIC == 'true'" in text
    assert 'workflow_run:' in text and 'conclusion == \'success\'' in text
    assert 'state.restore()' in text and 'state.save(' not in text
    assert "export_dashboard(root, Path('_site'), public_data=True)" in text
    assert "{'index.html', 'dashboard.json', '.nojekyll'}" in text
    assert 'FEISHU' not in text and 'path: _site' in text
