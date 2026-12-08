import pytest
from backend import worker, worker_control
from tests.test_api import add, clean, client


@pytest.mark.parametrize('pause_kind', ['environment', 'sentinel'])
def test_paused_agent_reports_status_and_never_queues(monkeypatch, tmp_path, pause_kind):
    monkeypatch.setattr(worker_control, 'PAUSE_FILE', tmp_path / 'pause')
    monkeypatch.setenv('WORKER_PAUSED', 'true' if pause_kind == 'environment' else 'false')
    if pause_kind == 'sentinel':
        worker_control.PAUSE_FILE.touch()
    manager = client()
    salon = add(manager)
    assert manager.get('/api/integrations').json()['agent']['processing_paused'] is True
    result = manager.post('/api/agent/jobs', json={'salon_id': salon['id']})
    assert result.status_code == 503
    assert 'wstrzymane' in result.json()['detail'].lower()
    assert manager.get('/api/agent/jobs').json() == []


def test_resume_preserves_already_queued_work_without_external_provider(monkeypatch, tmp_path):
    monkeypatch.setattr(worker_control, 'PAUSE_FILE', tmp_path / 'pause')
    monkeypatch.setenv('WORKER_PAUSED', 'false')
    monkeypatch.setenv('AI_PAID_PROCESSING_APPROVED', 'false')
    monkeypatch.setenv('META_ENABLED', 'false')
    manager = client()
    salon = add(manager)
    job = manager.post('/api/agent/jobs', json={'salon_id': salon['id']})
    assert job.status_code == 202
    worker_control.PAUSE_FILE.touch()
    assert not worker.run_once()
    assert manager.get('/api/agent/jobs').json()[0]['status'] == 'queued'
    worker_control.PAUSE_FILE.unlink()
    assert manager.get('/api/integrations').json()['agent']['processing_paused'] is False
    assert worker.run_once()
    assert manager.get('/api/agent/jobs').json()[0]['status'] == 'completed'
