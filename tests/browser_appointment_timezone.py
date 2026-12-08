"""Verify the upcoming visits UI in a browser set to a different time zone."""

from playwright.sync_api import expect


def check_upcoming_visit_timezone(browser, origin, credentials):
    # The login and dashboard are real; replace only the list of visits so
    # these boundary dates need neither a fixture in the database nor writes.
    with browser.new_context(timezone_id='America/Los_Angeles', service_workers='block') as context:
        page = context.new_page()
        page.clock.set_fixed_time('2030-01-01T00:00:00Z')
        visits = [
            ('winter', 'Wizyta zimowa', '2030-01-14T23:15:00Z'),
            ('summer', 'Wizyta letnia', '2030-07-01T22:30:00Z'),
        ]
        page.route(origin + '/api/appointments', lambda route: route.fulfill(json=[
            {'id': id_, 'salon_name': name, 'city': 'Głogów', 'status': 'confirmed', 'starts_at': start}
            for id_, name, start in visits
        ]))
        page.goto(origin)
        page.get_by_label('Adres e-mail').fill(credentials['email'])
        page.get_by_label('Hasło', exact=True).fill(credentials['password'])
        page.get_by_role('button', name='Wejdź do swojej przestrzeni').click()
        expect(page.get_by_text('Godziny według czasu polskiego', exact=True)).to_be_visible()

        for name, time, date in [('Wizyta zimowa', '00:15', '15 sty'), ('Wizyta letnia', '00:30', '2 lip')]:
            visit = page.locator('.agenda-item').filter(has_text=name)
            expect(visit.locator('.time')).to_contain_text(time)
            expect(visit.locator('.time small')).to_have_text(date)
