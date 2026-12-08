from backend.db import Session
from backend.meta_models import MetaConversation
from tests.test_api import add, clean, client


def test_followup_reminders_respect_recorded_optouts_and_salon_scope(monkeypatch):
    monkeypatch.setenv('META_ENABLED', 'false')
    sales = client('rep1')
    opted_out = add(sales, name='Syntetyczny sprzeciw Instagram', next_contact='2020-01-01')
    permitted = add(sales, name='Syntetyczny kontakt dozwolony', next_contact='2020-01-01')
    add(sales, name='Syntetyczna blokada CRM', status='do_not_contact', next_contact='2020-01-01')
    add(sales, name='Syntetyczny bez terminu')
    add(sales, name='Syntetyczny termin w przyszłości', next_contact='2099-01-01')
    other = add(client('rep2'), name='Syntetyczny salon drugiego handlowca', next_contact='2020-01-01')

    with Session() as db:
        for i, (salon_id, blocked) in enumerate([
            (opted_out['id'], 0),
            (opted_out['id'], 1),
            (permitted['id'], 0),
            (None, 1),
        ]):
            db.add(MetaConversation(id=f'fixture-{i}', account_id='synthetic-account',
                                    peer_id=f'peer-{i}', salon_id=salon_id, opted_out=blocked))
        db.commit()

    for actor, expected, total in [(sales, {permitted['id']}, 5),
                                    (client(), {permitted['id'], other['id']}, 6)]:
        response = actor.get('/api/dashboard')
        assert response.status_code == 200
        dashboard = response.json()
        assert {salon['id'] for salon in dashboard['follow_ups']} == expected
        assert dashboard['total'] == total
