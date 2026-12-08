"""Dump and recover synthetic schema 004 in two separate PostgreSQL 17 containers."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import uuid

from tests.rollback_container_004 import Docker, LEGACY, PROXIES, ROOT, SmokeError, synthetic_environment

DATABASE = 'focus3_rollback_smoke'
PG_CONNECTION = ('--host', '127.0.0.1', '--username', 'postgres', '--dbname', DATABASE)
QUEUE_SQL = 'SELECT json_object_agg(status, total) FROM (SELECT status, count(*) AS total FROM jobs GROUP BY status) q'
CLIENTS_SQL = """
    SELECT count(*) FROM pg_stat_activity
    WHERE datname=current_database() AND backend_type='client backend' AND pid<>pg_backend_pid()
"""
HARDEN = ('--read-only', '--tmpfs', '/tmp:rw,nosuid,size=16m', '--cap-drop=ALL',
          '--security-opt=no-new-privileges', '--memory=512m', '--cpus=1', '--pids-limit=64')
READ_CRM = '''
import time
import httpx
deadline = time.monotonic() + 15
with httpx.Client(base_url='http://127.0.0.1:8000', timeout=2, trust_env=False) as client:
    while time.monotonic() < deadline:
        try:
            response = client.get('/api/salons', headers={'Cookie': 'focus_session=synthetic-owner'})
            if response.status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(.1)
    else:
        raise SystemExit(1)
'''


def wait_for(check, reason):
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except SmokeError:
            pass
        time.sleep(.1)
    raise SmokeError(reason)


def postgres(docker, alias):
    pg = docker.container('postgres:17', '--network-alias', alias, '--memory=512m', '--cpus=1',
        '--pids-limit=100', '--tmpfs', '/var/lib/postgresql/data:rw,nosuid,size=192m',
        '--env', 'POSTGRES_HOST_AUTH_METHOD=trust', '--env', f'POSTGRES_DB={DATABASE}',
        *(arg for name in PROXIES for arg in ('--env', name + '=')))
    wait_for(lambda: docker.sql(pg, 'SELECT 1') == '1', 'postgres_readiness')
    assert docker.sql(pg, "SELECT current_setting('server_version_num')::integer/10000") == '17'
    return pg


def write_env(path, host):
    env = synthetic_environment()
    env['DATABASE_URL'] = f'postgresql://postgres@{host}/{DATABASE}'
    path.touch(mode=0o600)
    path.write_text(''.join(f'{name}={value}\n' for name, value in env.items()))


def prepare_source(docker, image, legacy_dir, env_file):
    common = ('--rm', '--pull=never', '--network', docker.network, '--label', docker.label,
              '--env-file', str(env_file), *HARDEN)
    python = ('--entrypoint', 'python', image)
    docker.run('run', *common,
        '--mount', f'type=bind,src={legacy_dir / "migrations"},dst=/app/migrations,readonly',
        '--mount', f'type=bind,src={legacy_dir / "alembic.ini"},dst=/app/alembic.ini,readonly',
        *python, '-m', 'alembic', 'upgrade', '004', timeout=45)
    seed = (ROOT / 'tests/fixtures/rollback_004_data.py').read_text()
    docker.run('run', '-i', *common, *python, '-', stdin=seed + '\nfrom backend.db import Session\nseed(Session)\n')


def stop_writer(docker, source):
    # The first command commits a synthetic update. The second keeps the same session observable.
    writer = docker.run('run', '--detach', '--pull=never', '--label', docker.label,
        '--network', docker.network, '--restart=no', '--entrypoint', 'psql', 'postgres:17',
        '--host=db-source', '--username=postgres', '--dbname=' + DATABASE,
        '--set=ON_ERROR_STOP=1', '-c', "UPDATE jobs SET status=status WHERE id='queued-fixture'",
        '-c', 'SELECT pg_sleep(120)')
    docker.containers.append(writer)
    wait_for(lambda: docker.sql(source,
        "SELECT count(*) FROM pg_stat_activity WHERE application_name='psql' AND wait_event='PgSleep'") == '1',
        'synthetic_writer_not_observed')
    docker.run('stop', '--time', '5', writer)
    assert docker.run('inspect', '--format', '{{.State.Status}}', writer) == 'exited'
    assert docker.run('inspect', '--format', '{{.HostConfig.RestartPolicy.Name}}', writer) == 'no'
    assert 'UPDATE 1' in docker.run('logs', writer)
    wait_for(lambda: docker.sql(source, CLIENTS_SQL) == '0', 'source_clients_still_connected')
    docker.sql(source, f'ALTER DATABASE {DATABASE} SET default_transaction_read_only TO on')
    assert docker.sql(source, 'SHOW transaction_read_only') == 'on'
    assert docker.sql(source, CLIENTS_SQL) == '0'


def measure(start):
    return round(time.monotonic() - start, 3)


def rehearse(docker, legacy_dir, work, report):
    image_id = os.environ['IMAGE_ID']
    image = docker.image(image_id)
    labels = image['Config']['Labels']
    assert image['Id'] == image_id
    assert labels['org.opencontainers.image.revision'] == os.environ['SOURCE_COMMIT']
    assert labels['focus.rollback.source'] == LEGACY
    assert image['Config']['Cmd'] == ['python', '-m', 'scripts.rollback_readonly_004']
    assert not image['Config'].get('Entrypoint') and image['Config']['User'] == 'focus'
    report.update(image_id=image_id, archive_sha256=os.environ['ARCHIVE_SHA256'],
                  source_image_commit=labels['org.opencontainers.image.revision'],
                  legacy_api_commit=LEGACY, postgres_image_id=docker.image('postgres:17')['Id'])
    docker.network = docker.run('network', 'create', '--internal', '--label', docker.label,
                                'focus-recovery004-' + uuid.uuid4().hex)
    assert json.loads(docker.run('network', 'inspect', docker.network))[0]['Internal'] is True
    report['stage'] = 'prepare_two_postgres_17_instances'
    source, target = postgres(docker, 'db-source'), postgres(docker, 'db')
    assert source != target
    assert docker.sql(target, "SELECT count(*) FROM pg_class WHERE relnamespace='public'::regnamespace") == '0'
    source_env, target_env = work / 'source.env', work / 'target.env'
    write_env(source_env, 'db-source')
    write_env(target_env, 'db')
    prepare_source(docker, image_id, legacy_dir, source_env)
    assert docker.sql(source, 'SELECT version_num FROM alembic_version') == '004'

    report['stage'] = 'stop_writer_and_record_checkpoint'
    stop_writer(docker, source)
    outage_start = time.monotonic()
    queue = json.loads(docker.sql(source, QUEUE_SQL))
    assert queue == {'queued': 1}
    before = docker.snapshot(source)
    assert len(before) == 17
    report.update(schema='004', postgres_major=17, source_writer_stopped=True,
                  source_remaining_clients=0, source_running_jobs=0,
                  queue_before=queue, fingerprints_before=before)

    report['stage'] = 'dump_readonly_source'
    dump_start = time.monotonic()
    dump_path = '/tmp/focus-recovery-004.dump'
    dump = work / 'focus-recovery-004.dump'
    docker.run('exec', source, 'pg_dump', *PG_CONNECTION, '--format=custom',
               '--no-owner', '--no-acl', '--file', dump_path)
    docker.run('cp', f'{source}:{dump_path}', str(dump))
    contents = dump.read_bytes()
    assert contents.startswith(b'PGDMP')
    report.update(dump_seconds=measure(dump_start), dump_bytes=len(contents),
                  dump_sha256=hashlib.sha256(contents).hexdigest())
    assert docker.snapshot(source) == before and json.loads(docker.sql(source, QUEUE_SQL)) == queue

    report['stage'] = 'restore_into_empty_target'
    restore_start = time.monotonic()
    docker.run('cp', str(dump), f'{target}:{dump_path}')
    docker.run('exec', target, 'pg_restore', *PG_CONNECTION, '--no-owner', '--no-acl',
               '--exit-on-error', '--single-transaction', dump_path)
    report['restore_seconds'] = measure(restore_start)
    assert docker.sql(target, 'SELECT version_num FROM alembic_version') == '004'
    assert docker.sql(target, 'SHOW transaction_read_only') == 'off'
    restored = docker.snapshot(target)
    assert restored == before
    assert json.loads(docker.sql(target, QUEUE_SQL)) == queue
    report['fingerprints_restored'] = restored

    report['stage'] = 'boot_exact_image_and_verify_readonly_crm'
    api_start = time.monotonic()
    api = docker.container(image_id, '--env-file', str(target_env),
                           '--env', 'FOCUS_READONLY_ROLLBACK_APPROVED=true', *HARDEN)
    docker.run('exec', '-i', api, 'python', '-', stdin=READ_CRM)
    report.update(api_readonly_access_seconds=measure(api_start),
                  writer_stopped_to_readonly_access_seconds=measure(outage_start))
    config = json.loads(docker.run('container', 'inspect', api))[0]
    assert config['Image'] == image_id and not config['HostConfig']['PortBindings']
    assert all(mount['Type'] == 'tmpfs' for mount in (config['Mounts'] or []))
    assert [network['NetworkID'] for network in config['NetworkSettings']['Networks'].values()] == [docker.network]
    probe = (ROOT / 'tests/fixtures/rollback_container_004_probe.py').read_text()
    report['checks'] = json.loads(docker.run('exec', '-i', api, 'python', '-', 'probe', stdin=probe))['checks']
    docker.run('stop', '--time', '5', api)
    report['stage'] = 'compare_target_after_runtime'
    after = docker.snapshot(target)
    queue_after = json.loads(docker.sql(target, QUEUE_SQL))
    assert after == restored == before and queue_after == queue
    report.update(fingerprints_after=after, queue_after=queue_after, tables_matching=17)


def execute(legacy_dir, results):
    docker = Docker()
    report = {'status': 'BLOCKED', 'stage': 'inspect_archived_image',
              'tested_checkout_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'],
                                                                cwd=ROOT, text=True).strip()}
    try:
        with tempfile.TemporaryDirectory(prefix='focus-recovery004-') as temporary:
            rehearse(docker, legacy_dir.resolve(), Path(temporary), report)
        report.update(status='PASS', stage='complete')
    except Exception as error:
        # Keep raw stderr, connection details, SQL rows and session values out of the report.
        report['failure_type'] = type(error).__name__
    finally:
        try:
            docker.cleanup()
            report['cleanup'] = 'PASS'
        except Exception:
            report.update(cleanup='BLOCKED', status='BLOCKED')
        results.parent.mkdir(parents=True, exist_ok=True)
        results.write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({key: value for key, value in report.items() if not key.startswith('fingerprints_')}))
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--legacy-dir', type=Path, required=True)
    parser.add_argument('--results', type=Path, required=True)
    args = parser.parse_args()
    raise SystemExit(execute(args.legacy_dir, args.results))
