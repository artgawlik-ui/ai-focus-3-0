from io import BytesIO

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from tests.test_api import add, app, clean, client


def exported_records(actor):
    response = actor.get('/api/export.xlsx')
    assert response.status_code == 200
    assert response.headers['Content-Type'] == 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    assert response.headers['Content-Disposition'] == 'attachment; filename="focus3-salony.xlsx"'
    workbook = load_workbook(BytesIO(response.content), read_only=True, data_only=False)
    try:
        assert workbook.sheetnames == ['Salony']
        headers, *rows = workbook['Salony'].values
        assert 'name' in headers and 'contact' in headers
        records = [dict(zip(headers, row)) for row in rows]
        return {row['name']: row['contact'] for row in records}
    finally:
        workbook.close()


def test_crm_xlsx_respects_current_salon_assignment():
    manager, sales_a, sales_b = client(), client('rep1'), client('rep2')
    salon_a = add(sales_a, name='Syntetyczny Salon A', contact='Kontakt A')
    salon_b = add(sales_b, name='Syntetyczny Salon B', contact='Kontakt B')
    team = {salon_a['name']: 'Kontakt A', salon_b['name']: 'Kontakt B'}

    assert TestClient(app).get('/api/export.xlsx').status_code == 401
    assert exported_records(sales_a) == {salon_a['name']: 'Kontakt A'}
    assert exported_records(sales_b) == {salon_b['name']: 'Kontakt B'}
    assert exported_records(manager) == team

    transfer = manager.post(f"/api/salons/{salon_a['id']}/assign", json={'owner_id': 'rep2'})
    assert transfer.status_code == 200
    # Reuse the same authenticated sessions; the role cannot cache old ownership.
    assert exported_records(sales_a) == {}
    assert exported_records(sales_b) == team
    assert exported_records(manager) == team
    assert sales_b.post('/api/auth/logout').status_code == 200
    assert sales_b.get('/api/export.xlsx').status_code == 401
