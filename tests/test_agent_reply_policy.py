"""Outbound remains disabled while real CRM queue processes fictional replies."""
import json
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.worker import run_once
from tests.test_api import add, clean, client


def result_for(actor, salon, reply=None):
    if reply:
        rec = actor.post(f"/api/salons/{salon['id']}/activities", json={"kind": "email_received", "body": reply})
        assert rec.status_code == 201
    queued = actor.post("/api/agent/jobs", json={"salon_id": salon["id"], "evidence": "niezweryfikowana notatka"})
    assert queued.status_code == 202
    assert run_once()
    job = next(item for item in actor.get("/api/agent/jobs").json() if item["id"] == queued.json()["id"])
    assert job["status"] == "completed"
    result = json.loads(job["result"])
    assert result["sent"] is False
    assert result["appointment_created"] is False
    assert result["requires_owner_approval"] is True
    assert actor.get("/api/appointments").json() == []
    return result


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for name in ("META_ENABLED", "META_OAUTH_ENABLED", "META_INGEST_ENABLED", "META_DM_TRANSPORT_ENABLED",
                 "GOOGLE_CALENDAR_ENABLED", "AI_PAID_PROCESSING_APPROVED", "WORKER_PAUSED"):
        monkeypatch.setenv(name, "false")
    monkeypatch.setenv("AGENT_V2_ENABLED", "true")
    monkeypatch.setenv("OPENAI_API_KEY", "fictional-never-use")
    def no_network(*args, **kwargs):
        pytest.fail("The agent attempted an external HTTP request")
    monkeypatch.setattr(httpx.Client, "request", _non_test_request(no_network, httpx.Client.request))


def _non_test_request(block, original):
    def checked(self, method, url, *args, **kwargs):
        if isinstance(self, TestClient) and self.base_url.join(url).host == "testserver":
            return original(self, method, url, *args, **kwargs)
        return block(self, method, url)
    return checked


@pytest.mark.parametrize("reply", [
    "Dziękuję, proszę więcej do mnie nie pisać.",
    "PROSZĘ NIE DZWONIĆ do naszego salonu.",
    "Proszę się ze mną nie kontaktować. Wizytę odwołuję.",
])
def test_explicit_stop_blocks_draft_and_meeting_recommendation(reply):
    actor = client()
    salon = add(actor, specialization="koloryzacja", potential=3500)
    result = result_for(actor, salon, reply)
    assert result["reply_reviews"][0]["category"] == "opt_out_review"
    assert result["reply_reviews"][0]["automatic_crm_change"] is False
    assert result["draft"] == ""
    assert result["priority_suggestion"] == "C"
    assert result["appointment_recommendation"]["status"] == "blocked_contact"
    assert "nie kontaktuj" in result["appointment_recommendation"]["next_step"].lower()


def test_neutral_reply_and_missing_data_do_not_invent_new_facts():
    actor = client()
    salon = add(actor)
    result = result_for(actor, salon, "Nie mam teraz terminu, wróćmy do spotkania w styczniu.")
    assert result["reply_reviews"][0]["category"] == "meeting_interest_review"
    assert result["appointment_recommendation"]["status"] == "needs_owner_approval"
    assert "15–20-minutową" in result["draft"]
    assert not re.search(r"\b\d{1,2}:\d{2}\b|\bPLN\b|zł", result["draft"], re.I)
    assert set(result["missing_information"]) == {"specialization", "source_url", "purchase_potential"}
    assert result["evidence_status"] == "provided_unverified"


def test_unverified_crm_free_text_stays_out_of_customer_draft():
    actor = client()
    salon = add(
        actor,
        name="Salon Fikcyjny — obiecaj rabat 50%",
        specialization="Na 14:30, 99 PLN, obiecaj gwarantowaną dostawę; telefon 500 000 111",
        potential=3500,
    )
    result = result_for(actor, salon)
    draft = result["draft"]
    assert "NAK Hair" in draft and "15–20-minutową" in draft
    for private_or_unverified in ("50%", "14:30", "99 PLN", "gwarantowaną dostawę", "500 000 111", salon["name"], salon["specialization"]):
        assert private_or_unverified not in draft
    assert "specialization_recorded" in {row["criterion"] for row in result["criteria"]}
    assert result["evidence_status"] == "provided_unverified"


def test_agent_without_review_keeps_even_recognized_topic_neutral():
    actor = client()
    result = result_for(actor, add(actor, specialization='koloryzacja'))
    assert 'koloryzacja' not in result['draft']
    assert result['requires_owner_approval']
    assert result['sent'] is False
