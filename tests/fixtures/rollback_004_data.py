"""Synthetic 004 rollback fixtures shared by the process and image rehearsals."""

from datetime import datetime, timedelta, timezone


def seed(factory):
    from backend.db import Job, LoginSession, Salon, User
    from backend.meta_models import MetaConversation, MetaMessage, MetaOAuthState, MetaWebhookInbox
    from backend.security import digest

    now = datetime.now(timezone.utc)
    with factory() as db:
        for name, role, active in [('owner', 'manager', 1), ('rep', 'sales', 1), ('disabled', 'sales', 0)]:
            db.add(User(id=name, email=name + '@focus.invalid', name=name, role=role, active=active,
                        password_hash='unused-existing-session-fixture'))
            db.flush()
            db.add(LoginSession(token_hash=digest('synthetic-' + name), user_id=name, csrf='synthetic-csrf',
                                expires=(now + timedelta(hours=1)).isoformat()))
        db.add(LoginSession(token_hash=digest('synthetic-expired'), user_id='owner', csrf='synthetic-csrf',
                            expires=(now - timedelta(hours=1)).isoformat()))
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
