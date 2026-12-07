"""Synthetic retention data only; the same cases run against PostgreSQL in CI."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select

from tests.test_api import clean
from backend.db import Session, engine
from backend import worker, worker_control
from backend.meta import expire_content
from backend.meta_inbox import maintenance
from backend.meta_models import MetaConversation, MetaMessage, MetaOAuthState, MetaWebhookInbox


@pytest.fixture(autouse=True)
def isolated_controls(monkeypatch, tmp_path):
    monkeypatch.delenv('DATA_RETENTION_ENABLED', raising=False)
    monkeypatch.setenv('WORKER_PAUSED', 'false')
    monkeypatch.setattr(worker_control, 'PAUSE_FILE', tmp_path / 'pause')
    monkeypatch.setenv('META_ENABLED', 'false')
    for module in ('OAUTH', 'WEBHOOK_VERIFY', 'INGEST', 'CRM_HISTORY', 'DIAGNOSTICS'):
        monkeypatch.setenv('META_' + module + '_ENABLED', 'false')


def seed():
    at = datetime.now(timezone.utc)
    with Session() as db:
        db.add(MetaConversation(id='synthetic-conversation', account_id='synthetic', peer_id='synthetic-peer'))
        db.flush()
        for name, days in [('recent', 1), ('content', 31), ('row', 91)]:
            db.add(MetaMessage(id=name, conversation_id='synthetic-conversation', external_id=name,
                               status='received', direction='inbound', body_ciphertext='synthetic-ciphertext',
                               occurred_at=(at - timedelta(days=days)).isoformat()))
        for name, days, status in [('recent', 1, 'done'), ('payload', 8, 'done'),
                                   ('row', 91, 'done'), ('failed', 91, 'failed'), ('pending', 91, 'pending')]:
            db.add(MetaWebhookInbox(id=name, dedup_key=name, account_id='synthetic',
                                    payload_ciphertext='synthetic-payload', status=status,
                                    processed_at=(at - timedelta(days=days)).isoformat(),
                                    created_at=(at - timedelta(days=days)).isoformat()))
        for name, hours in [('expired', -1), ('current', 1)]:
            db.add(MetaOAuthState(state_hash=name, nonce_hash=name, session_hash=name, user_id='manager',
                                  expires_at=(at + timedelta(hours=hours)).isoformat()))
        db.commit()
    return at


def snapshot():
    with Session() as db:
        return {model.__tablename__: [dict(row) for row in db.execute(
            select(model.__table__).order_by(*model.__table__.primary_key.columns)).mappings()]
                for model in (MetaConversation, MetaMessage, MetaOAuthState, MetaWebhookInbox)}


@pytest.mark.parametrize('value', [None, '', 'false', '1', 'yes', 'invalid'])
@pytest.mark.parametrize('meta_enabled', ['false', 'true'])
def test_unapproved_retention_keeps_all_rows_and_content(monkeypatch, value, meta_enabled):
    at = seed()
    before = snapshot()
    monkeypatch.setenv('META_ENABLED', meta_enabled)
    if value is not None:
        monkeypatch.setenv('DATA_RETENTION_ENABLED', value)
    writes = []
    def observe(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().split()[0].upper() in ('UPDATE', 'DELETE', 'INSERT'):
            writes.append(statement.split()[0])
    event.listen(engine, 'before_cursor_execute', observe)
    try:
        with Session() as db:
            expire_content(db, at)
            result = maintenance(db, at)
        assert result['failed']['count'] == 1  # Read-only diagnostics remain available.
        assert snapshot() == before
        assert writes == []
    finally:
        event.remove(engine, 'before_cursor_execute', observe)


@pytest.mark.parametrize('meta_enabled', ['false', 'true'])
def test_explicit_retention_works_independently_of_meta(monkeypatch, meta_enabled):
    at = seed()
    monkeypatch.setenv('META_ENABLED', meta_enabled)
    monkeypatch.setenv('DATA_RETENTION_ENABLED', 'true')
    with Session() as db:
        expire_content(db, at)
        maintenance(db, at)
        db.expire_all()
        assert db.get(MetaMessage, 'recent').body_ciphertext == 'synthetic-ciphertext'
        assert db.get(MetaMessage, 'content').body_ciphertext == ''
        assert db.get(MetaMessage, 'row') is None
        assert db.get(MetaOAuthState, 'expired') is None
        assert db.get(MetaOAuthState, 'current') is not None
        assert db.get(MetaWebhookInbox, 'recent').payload_ciphertext == 'synthetic-payload'
        assert db.get(MetaWebhookInbox, 'payload').payload_ciphertext == ''
        assert db.get(MetaWebhookInbox, 'row') is None
        for name in ('failed', 'pending'):
            assert db.get(MetaWebhookInbox, name).payload_ciphertext == 'synthetic-payload'


@pytest.mark.parametrize('pause', ['env', 'file', 'invalid'])
def test_pause_blocks_direct_retention_even_with_approval(monkeypatch, pause):
    at = seed()
    before = snapshot()
    monkeypatch.setenv('DATA_RETENTION_ENABLED', 'true')
    if pause == 'file':
        worker_control.PAUSE_FILE.touch()
    else:
        monkeypatch.setenv('WORKER_PAUSED', 'true' if pause == 'env' else 'invalid')
    with Session() as db:
        expire_content(db, at)
        maintenance(db, at)
    assert snapshot() == before


@pytest.mark.parametrize('cycle', ['maintain_meta_once', 'process_meta_once'])
@pytest.mark.parametrize('approved', [False, True])
def test_both_worker_paths_obey_retention_gate(monkeypatch, cycle, approved):
    seed()
    before = snapshot()
    if approved:
        monkeypatch.setenv('DATA_RETENTION_ENABLED', 'true')
    monkeypatch.setattr(worker, '_last_meta_monitor', -1e9)
    assert getattr(worker, cycle)() is True
    after = snapshot()
    if not approved:
        assert after == before
    else:
        with Session() as db:
            assert db.get(MetaWebhookInbox, 'row') is None
            assert db.get(MetaWebhookInbox, 'payload').payload_ciphertext == ''
            assert (db.get(MetaMessage, 'row') is None) == (cycle == 'maintain_meta_once')


@pytest.mark.parametrize('cycle', ['maintain_meta_once', 'process_meta_once'])
@pytest.mark.parametrize('pause', ['env', 'file'])
def test_paused_worker_path_does_not_open_database(monkeypatch, cycle, pause):
    monkeypatch.setenv('DATA_RETENTION_ENABLED', 'true')
    if pause == 'file':
        worker_control.PAUSE_FILE.touch()
    else:
        monkeypatch.setenv('WORKER_PAUSED', 'true')
    def forbidden_session():
        pytest.fail('A paused worker must not open a database session')
    monkeypatch.setattr(worker, 'Session', forbidden_session)
    assert getattr(worker, cycle)() is False
