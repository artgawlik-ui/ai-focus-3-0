"""Contract checks for the legacy city search, with a synthetic OSM provider."""
import httpx
import pytest
from tests.test_api import clean, client


def mock_osm(monkeypatch, payload):
    def respond(url, **kwargs):
        assert url == 'https://overpass-api.de/api/interpreter'
        return httpx.Response(200, json=payload, request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx, 'post', respond)


def test_city_search_recovers_from_one_incomplete_provider_row(monkeypatch):
    good = {'type':'node', 'id':123, 'tags':{'name':'Syntetyczny Salon', 'addr:street':'Testowa', 'addr:housenumber':'5'}}
    mock_osm(monkeypatch, {'elements':[{}, good]})
    sales = client('rep1')
    response = sales.get('/api/discovery', params={'city':'Głogów'})
    assert response.status_code == 200
    assert response.json()['items'] == [{'name':'Syntetyczny Salon','city':'Głogów','address':'Testowa 5','phone':'','source_url':'https://www.openstreetmap.org/node/123'}]


@pytest.mark.parametrize('payload', [{'elements': {}, 'remark': 'upstream issue'}, {'elements': [], 'remark': 'upstream issue'}, {'status':'unknown'}])
def test_city_search_reports_provider_failure_instead_of_empty_results(monkeypatch, payload):
    mock_osm(monkeypatch, payload)
    response = client('rep1').get('/api/discovery', params={'city':'Głogów'})
    assert response.status_code == 503
    assert 'spróbuj później' in response.json()['detail']


def test_city_search_distinguishes_valid_empty_results(monkeypatch):
    mock_osm(monkeypatch, {'elements':[]})
    response = client('rep1').get('/api/discovery', params={'city':'Głogów'})
    assert response.status_code == 200
    assert response.json()['items'] == []
