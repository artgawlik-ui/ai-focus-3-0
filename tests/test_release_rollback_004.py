"""Rehearse both standard start scripts with a fresh, synthetic PostgreSQL 17 database."""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from tests.test_release_rehearsal import OLD, ROOT, stop, wait_for
from backend.db import Activity, Job, LoginSession, Salon, User
from backend.meta_models import MetaConversation, MetaMessage, MetaOAuthState, MetaWebhookInbox
from backend.security import digest
from scripts.backup import fingerprint

CANDIDATE = '625abddd5002ece8096f7052f9105ca1c59641a5'
READONLY_PROFILE = '56d6f8326b6afdaf2890dac0471dac835082cbab'
REVIEW_TABLES = {'activities', 'jobs', 'meta_messages', 'meta_oauth_states', 'meta_webhook_inbox'}


def export_tree(tmp_path, name, revision):
    dest = tmp_path / name
    archive = tmp_path / (name + '.tar')
    subprocess.run(['git', 'archive', '--output', str(archive), revision,
                    'backend', 'scripts', 'migrations', 'alembic.ini'], cwd=ROOT, check=True)
    with tarfile.open(archive) as source:
        source.extractall(dest, filter='data')
    return dest


@pytest.fixture
def isolated_004(tmp_path):
    source = make_url(os.environ['DATABASE_URL'])
    if source.get_backend_name() != 'postgresql':
        pytest.skip('Requires isolated PostgreSQL 17')
    assert source.host in ('localhost', '127.0.0.1') and source.database == 'focus3_test' and not source.query
    name = 'focus3_ci_rollback_' + uuid.uuid4().hex[:12]
    admin = source.set(drivername='postgresql', database='postgres').render_as_string(hide_password=False)
    url = source.set(drivername='postgresql', database=name).render_as_string(hide_password=False)
    with psycopg.connect(admin, autocommit=True) as db:
        assert db.info.server_version // 10000 == 17
        db.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
    engine = create_engine(source.set(drivername='postgresql+psycopg', database=name), hide_parameters=True)

    try:
        guard = tmp_path / 'guard'
        guard.mkdir()
        shutil.copyfile(ROOT / 'tests/e2e_network_guard.py', guard / 'rollback_network_guard.py')
        (guard / 'sitecustomize.py').write_text(
            'import os\n'
            'try:\n'
            '    from rollback_network_guard import install\n'
            '    install()\n'
            '    if os.environ.get("FOCUS_TEST_WORKER_STATUS"):\n'
            '        from pathlib import Path\n'
            '        from backend import worker_control\n'
            '        worker_control.STATUS_FILE = Path(os.environ["FOCUS_TEST_WORKER_STATUS"])\n'
            'except BaseException:\n'
            '    os._exit(78)\n', encoding='utf-8')
        env = {
            'PATH': str(Path(sys.executable).parent) + os.pathsep + os.defpath,
            'LANG': 'C.UTF-8', 'APP_ENV': 'test', 'DATABASE_URL': url, 'PYTHONPATH': str(guard),
            'FOCUS_TEST_EXTERNAL_ATTEMPTS': str(tmp_path / 'external-attempts.jsonl'),
            'BOOTSTRAP_EMAIL': 'owner@focus.invalid', 'BOOTSTRAP_PASSWORD': 'Synthetic-only-password-004!',
            'WORKER_PAUSED': 'true', 'DATA_RETENTION_ENABLED': 'false',
        }
        env.update(dict.fromkeys((
            'META_ENABLED', 'META_OAUTH_ENABLED', 'META_WEBHOOK_VERIFY_ENABLED', 'META_INGEST_ENABLED',
            'META_CRM_HISTORY_ENABLED', 'META_DIAGNOSTICS_ENABLED', 'META_DM_TRANSPORT_ENABLED',
            'GOOGLE_SCHEMA_ENABLED', 'GOOGLE_CALENDAR_ENABLED', 'GOOGLE_CALENDAR_WRITE_ENABLED',
            'FOCUS_CALENDAR_SCHEMA_ENABLED', 'FOCUS_CALENDAR_ENABLED', 'FOCUS_DIAGNOSTICS_ENABLED',
            'DISCOVERY_RADIUS_ENABLED', 'SALES_WORKFLOW_ENABLED', 'AI_PAID_PROCESSING_APPROVED',
            'OFFSITE_BACKUP_ENABLED', 'AGENT_V2_ENABLED',
        ), 'false'))
        with psycopg.connect(url, autocommit=True) as db:
            assert db.execute('SELECT current_database()').fetchone() == (name,)
        yield sessionmaker(engine), env, admin, name
    finally:
        engine.dispose()
        with psycopg.connect(admin, autocommit=True) as db:
            db.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(name)))


def seed(factory):
    now = datetime.now(timezone.utc)
    with factory() as db:
        for name, role, active in [('owner', 'manager', 1), ('rep', 'sales', 1), ('disabled', 'sales', 0)]:
            db.add(User(id=name, email=name + '@focus.invalid', name=name, role=role, active=active,
                        password_hash='unused-existing-session-fixture'))
            db.flush()
            db.add(LoginSession(token_hash=digest('synthetic-' + name), user_id=name, csrf='synthetic-csrf',
                                expires=(now + timedelta(hours=1)).isoformat()))
        for name in ('owner', 'rep'):
            db.add(Salon(id=name, owner_id=name, name='Synthetic ' + name, city='Synthetic', dedup_key=name))
        db.flush()
        db.add(Job(id='queued-fixture', salon_id='rep', user_id='rep'))
        db.add(MetaConversation(id='synthetic', account_id='synthetic', peer_id='synthetic'))
        db.flush()
        for name, age in [('message-content', 31), ('message-row', 91), ('message-recent', 1)]:
            db.add(MetaMessage(id=name, conversation_id='synthetic', external_id=name, status='received',
                               direction='inbound', body_ciphertext='synthetic-ciphertext',
                               occurred_at=(now - timedelta(days=age)).isoformat()))
        for name, age, status in [('inbox-payload', 8, 'done'), ('inbox-row', 91, 'done'),
                                  ('inbox-failed', 91, 'failed'), ('inbox-recent', 1, 'done')]:
            db.add(MetaWebhookInbox(id=name, dedup_key=name, account_id='synthetic', status=status,
                                    payload_ciphertext='synthetic-payload',
                                    processed_at=(now - timedelta(days=age)).isoformat()))
        db.add(MetaOAuthState(state_hash='expired', nonce_hash='synthetic', session_hash='synthetic',
                              user_id='owner', expires_at=(now - timedelta(days=1)).isoformat()))
        db.commit()


def group_exists(pid):
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    return True


@contextmanager
def launch(tree, env, command, expected_exit=0):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    origin = f'http://127.0.0.1:{port}'
    process = subprocess.Popen(command, cwd=tree, start_new_session=True,
                               env={**env, 'PORT': str(port), 'APP_ORIGIN': origin,
                                    'PYTHONPATH': env['PYTHONPATH'] + os.pathsep + str(tree)},
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        with httpx.Client(base_url=origin, trust_env=False, timeout=2) as client:
            def ready():
                assert process.poll() is None, f'Standard startup exited ({process.returncode})'
                try:
                    return client.get('/api/health').status_code == 200
                except httpx.TransportError:
                    return False
            wait_for(ready, seconds=30)
            yield client, process.pid
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            assert process.wait(timeout=30) == expected_exit, 'Server did not exit as expected'
        finally:
            if group_exists(process.pid):
                os.killpg(process.pid, signal.SIGKILL)
                stop(process)
                pytest.fail('A startup process or descendant remained after shutdown')


def standard_start(tree, env):
    return launch(tree, env, ['sh', 'scripts/start.sh'])


def inspect_api(client, readonly=False):
    assert client.get('/api/health').json()['status'] == 'ok'
    assert client.get('/api/salons').status_code == 401
    for role, expected in [('owner', 'manager'), ('rep', 'sales'), ('disabled', None)]:
        client.cookies.set('focus_session', 'synthetic-' + role)
        me = client.get('/api/auth/me')
        if expected is None:
            assert me.status_code == 401
            assert client.get('/api/salons').status_code == 401
        else:
            assert me.status_code == 200 and me.json()['user']['role'] == expected
            expected_users = 503 if readonly else (200 if role == 'owner' else 403)
            assert client.get('/api/users').status_code == expected_users
            salons = client.get('/api/salons').json()
            assert {row['id'] for row in salons['items']} == ({'owner', 'rep'} if role == 'owner' else {'rep'})
            assert client.get('/api/salons/owner').status_code == (200 if role == 'owner' else 404)
    client.cookies.clear()


def test_standard_rollback_004_reports_legacy_writes(tmp_path, isolated_004):
    factory, env, admin, name = isolated_004
    candidate = export_tree(tmp_path, 'candidate', CANDIDATE)
    legacy = export_tree(tmp_path, 'legacy', OLD)
    subprocess.run([sys.executable, '-m', 'alembic', 'upgrade', '004'], cwd=candidate, env=env,
                   check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    seed(factory)
    url = env['DATABASE_URL']
    before = fingerprint(url, include_metadata=True)
    assert len(before) == 17
    status_path = tmp_path / 'candidate-worker.json'
    with standard_start(candidate, {**env, 'FOCUS_TEST_WORKER_STATUS': str(status_path)}) as (client, pid):
        wait_for(lambda: status_path.exists() and json.loads(status_path.read_text())['state'] == 'paused')
        worker_status = json.loads(status_path.read_text())
        assert os.getpgid(worker_status['pid']) == pid
        inspect_api(client)
        with factory() as db:
            assert db.get(Job, 'queued-fixture').status == 'queued'
    assert json.loads(status_path.read_text())['state'] == 'stopped'
    assert not group_exists(pid)
    # ORM fixture connections are pooled by the harness. Close them before checking for surviving clients.
    factory.kw['bind'].dispose()
    with psycopg.connect(admin, autocommit=True) as db:
        wait_for(lambda: db.execute('SELECT count(*) FROM pg_stat_activity WHERE datname=%s',
                                    (name,)).fetchone() == (0,))
    assert fingerprint(url, include_metadata=True) == before

    with standard_start(legacy, env) as (client, legacy_pid):
        inspect_api(client)
        assert client.get('/api/health').json()['version'] == '3.0.3'

        def job_completed():
            with factory() as db:
                return db.get(Job, 'queued-fixture').status == 'completed'
        wait_for(job_completed)
        client.cookies.set('focus_session', 'synthetic-rep')
        jobs = client.get('/api/agent/jobs').json()
        assert len(jobs) == 1 and jobs[0]['status'] == 'completed'
    assert not group_exists(legacy_pid)

    with factory() as db:
        drafts = db.scalars(select(Activity).where(Activity.kind == 'agent_draft')).all()
        assert len(drafts) == 1 and drafts[0].salon_id == 'rep'
        assert json.loads(db.get(Job, 'queued-fixture').result)['sent'] is False
        assert db.get(MetaMessage, 'message-content').body_ciphertext == ''
        assert db.get(MetaMessage, 'message-row') is None
        assert db.get(MetaMessage, 'message-recent').body_ciphertext == 'synthetic-ciphertext'
        assert db.get(MetaWebhookInbox, 'inbox-payload').payload_ciphertext == ''
        assert db.get(MetaWebhookInbox, 'inbox-row') is None
        for name in ('inbox-failed', 'inbox-recent'):
            assert db.get(MetaWebhookInbox, name).payload_ciphertext == 'synthetic-payload'
        assert db.get(MetaOAuthState, 'expired') is None
    after = fingerprint(url, include_metadata=True)
    assert set(before) == set(after)
    changes = {key for key in after if after[key] != before[key]}
    assert changes == REVIEW_TABLES
    with psycopg.connect(url) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('004',)]
    assert not Path(env['FOCUS_TEST_EXTERNAL_ATTEMPTS']).exists()

    # This passing test demonstrates a failed integrity gate rather than a safe rollback.
    output = Path('test-results')
    output.mkdir(exist_ok=True)
    (output / 'rollback-004.json').write_text(json.dumps({
        'candidate': CANDIDATE, 'rollback': OLD, 'postgres_major': 17, 'schema': '004',
        'candidate_start': 'PASS', 'candidate_worker_paused': True, 'candidate_processes_stopped': True,
        'candidate_fingerprints_equal': True, 'standard_legacy_start': 'PASS', 'roles': 'PASS',
        'legacy_queue': {'queued_before': 1, 'completed_after': 1, 'drafts_created': 1},
        'changed_tables': sorted(changes), 'equal_tables': len(after) - len(changes),
        'before': before, 'after': after, 'retention_blocked_by_legacy': False,
        'legacy_processes_stopped': True, 'external_transport_attempts': 0,
        'rollback_integrity_gate': 'NO-GO',
    }, indent=2) + '\n', encoding='utf-8')


def test_readonly_api_004_preserves_queue_and_fingerprints(tmp_path, isolated_004):
    factory, env, _, _ = isolated_004
    legacy = export_tree(tmp_path, 'legacy', OLD)
    subprocess.run([sys.executable, '-m', 'alembic', 'upgrade', '004'], cwd=legacy, env=env,
                   check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    seed(factory)
    url = env['DATABASE_URL']
    before = fingerprint(url, include_metadata=True)
    assert len(before) == 17

    # Reuse the PR #9 HTTP and DB safeguards. Its actual entrypoint requires 007,
    # so this harness checks 004 explicitly before running the historical ASGI app.
    guard = Path(env['PYTHONPATH'])
    (guard / 'rollback_readonly').with_suffix('.py').write_bytes(subprocess.check_output(
        ['git', 'show', READONLY_PROFILE + ':scripts/rollback_readonly.py'], cwd=ROOT))
    server = '''
import os
import uvicorn
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from rollback_readonly import ReadOnlyAPI, profile

os.environ.update(profile(os.environ))
from backend.db import engine
with engine.connect() as db:
    assert db.scalar(text("SHOW transaction_read_only")) == 'on'
    assert db.scalar(text('SELECT version_num FROM alembic_version')) == '004'
    try:
        db.execute(text('UPDATE public.jobs SET status=status WHERE false'))
    except DBAPIError as error:
        assert error.orig.sqlstate == '25006'
    else:
        raise AssertionError('Expected PostgreSQL to refuse the write')
from backend.main import app
uvicorn.run(ReadOnlyAPI(app), host='127.0.0.1', port=int(os.environ['PORT']), access_log=False)
'''
    env = {**env, 'FOCUS_READONLY_ROLLBACK_APPROVED': 'true'}
    with launch(legacy, env, [sys.executable, '-c', server], expected_exit=-signal.SIGTERM) as (client, pid):
        inspect_api(client, readonly=True)
        assert client.get('/api/health').headers['x-focus-mode'] == 'rollback-readonly'
        assert client.post('/api/auth/login', json={}).status_code == 503
        client.cookies.set('focus_session', 'synthetic-owner')
        assert client.post('/api/agent/jobs', json={}, headers={'X-CSRF-Token': 'synthetic-csrf'}).status_code == 503
    assert not group_exists(pid)
    assert fingerprint(url, include_metadata=True) == before
    assert not Path(env['FOCUS_TEST_EXTERNAL_ATTEMPTS']).exists()
    output = Path('test-results')
    output.mkdir(exist_ok=True)
    (output / 'rollback-004-readonly.json').write_text(json.dumps({
        'legacy_api': OLD, 'guards_reused_from': READONLY_PROFILE, 'schema': '004',
        'postgres_major': 17, 'readonly_api': 'PASS', 'role_scope': 'PASS',
        'http_login_and_enqueue_blocked': True, 'database_write_sqlstate': '25006',
        'equal_tables': len(before), 'fingerprints': before, 'external_transport_attempts': 0,
        'standard_start': False, 'worker_started': False,
    }, indent=2) + '\n', encoding='utf-8')
