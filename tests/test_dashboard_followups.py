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


def test_followup_midnight_warsaw_and_rolling_kpi_scope(monkeypatch):
    from datetime import date, datetime, timedelta, timezone
    from backend import main
    from backend.db import Activity

    instant = datetime(2027, 7, 14, 22, 5, tzinfo=timezone.utc)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.replace(tzinfo=None) if tz is None else instant.astimezone(tz)

    class UtcHostDate(date):
        @classmethod
        def today(cls):
            return instant.date()

    monkeypatch.setattr(main, 'datetime', FixedClock)
    monkeypatch.setattr(main, 'date', UtcHostDate)
    a, b, m = client('rep1'), client('rep2'), client()
    own = add(a, name='Syntetyczny A', next_contact='2027-07-15', potential=1000)
    other = add(b, name='Syntetyczny B', next_contact='2027-07-16', potential=2000)
    with Session() as db:
        cutoff = instant - timedelta(days=1)
        for index, (salon, user, created) in enumerate([
            (own, 'rep1', cutoff), (own, 'rep1', cutoff-timedelta(seconds=1)),
            (other, 'rep2', instant-timedelta(hours=1)),
        ]):
            db.add(Activity(id=f'clock-{index}', salon_id=salon['id'], user_id=user,
                            kind='note', body='Syntetyczny ślad', created_at=created.isoformat()))
        for event in db.query(Activity).filter(Activity.kind=='created').all():
            event.created_at = (instant-timedelta(days=40)).isoformat()
        db.commit()

    for actor, due, value, n1, n7 in [
        (a, [own['id']], 1000, 1, 2), (b, [], 2000, 1, 1),
        (m, [own['id']], 3000, 2, 3),
    ]:
        day = actor.get('/api/dashboard?days=1').json()
        week = actor.get('/api/dashboard?days=7').json()
        assert [row['id'] for row in day['follow_ups']] == due
        assert day['potential']==week['potential']==value
        assert (day['activities'], week['activities'])==(n1,n7)
