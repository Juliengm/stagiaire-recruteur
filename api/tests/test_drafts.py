import base64
import os
import re
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from db.models import Application, Offer, OfferScore, UserStatus
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from veille_api.drafts import get_gmail
from veille_api.main import app

SRC = Path(__file__).resolve().parents[1] / "src"
LETTER = ("<p>Julien</p><p style=\"text-align: right\">ONG A</p>"
          "<p>Candidature au poste de Chargé S&amp;E chez ONG A : 10 ans d'expérience, 33 pays.</p>")


class FakeGmail:
    def __init__(self) -> None:
        self.saved: list[tuple[str, str | None]] = []
        self.threads: dict[str, tuple[str, date | None]] = {}
        self.sent: dict[tuple[str, str], date] = {}  # (destinataire, objet) → envoi hors du fil connu

    def account(self) -> str:
        return "moi@example.org"

    def save_draft(self, raw: str, draft_id: str | None) -> tuple[str, str]:
        self.saved.append((raw, draft_id))
        return draft_id or f"r-{len(self.saved)}", "t-1"

    def thread_state(self, thread_id: str) -> tuple[str, date | None]:
        return self.threads.get(thread_id, ("pending", None))

    def sent_since(self, to: str, subject: str, since: date) -> date | None:
        found = self.sent.get((to, subject))
        return found if found and found >= since else None


@pytest.fixture
def gmail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGmail]:
    (tmp_path / "pdf").mkdir()
    import weasyprint
    weasyprint.HTML(string="<p>CV fictif : 10 ans, 33 pays.</p>").write_pdf(tmp_path / "pdf" / "CV_A.pdf")
    (tmp_path / "faits.md").write_text("10 ans d'expérience, 33 pays.", encoding="utf8")
    (tmp_path / "interdits.txt").write_text("# test\nmotinterdit\n", encoding="utf8")
    monkeypatch.setenv("CV_DIR", str(tmp_path))
    monkeypatch.setenv("CANDIDATURES_FROM", "moi@example.org")
    fake = FakeGmail()
    app.dependency_overrides[get_gmail] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_gmail, None)


def _draft(client: TestClient, session: Session, **kw: object) -> dict:
    offer = session.scalar(select(Offer)) or Offer(
        title="Chargé S&E", canonical_url="https://ex.org/1", organization="ONG A")
    session.add(offer)
    session.commit()
    body = {"offer_id": offer.id, "organization": "ONG A", "position": "Chargé S&E",
            "cv_file": "CV_A.pdf", "recipient": "rh@example.org", "subject": "Candidature — Chargé S&E",
            "email_html": "<p>Bonjour,</p><script>alert(1)</script>", "letter_html": LETTER,
            "letter_filename": "LM_Julien_Gasser_Morlay_ONG_A.pdf", **kw}
    resp = client.post("/drafts", json=body)
    assert resp.status_code == 201
    return resp.json()


def test_the_api_cannot_send_mail() -> None:
    code = "\n".join(p.read_text(encoding="utf8") for p in SRC.rglob("*.py"))
    assert not re.search(r"\.send\(|messages\(\)", code)  # brouillons et fils seulement


def test_html_is_sanitized_and_alignment_kept(client: TestClient, session: Session, gmail: FakeGmail) -> None:
    draft = _draft(client, session)
    assert "script" not in draft["email_html"]
    assert 'style="text-align:right"' in draft["letter_html"]


def test_cvs_listed_and_unknown_cv_refused(client: TestClient, session: Session, gmail: FakeGmail) -> None:
    assert client.get("/cvs").json() == ["CV_A.pdf"]
    assert client.get("/cvs/..%2Ffaits.md").status_code in {404, 422}
    draft = _draft(client, session)
    assert client.patch(f"/drafts/{draft['id']}", json={"cv_file": "autre.pdf"}).status_code == 422


def test_patch_updates_portal_and_notes(client: TestClient, session: Session, gmail: FakeGmail) -> None:
    draft = _draft(client, session)
    changes = {"apply_url": "https://exemple.org/postuler", "required_documents": "Trois questions",
               "weaknesses": "Pas de dbt", "segment": "tech", "language": "fr"}
    edited = client.patch(f"/drafts/{draft['id']}", json=changes)
    assert edited.status_code == 200, edited.text
    assert {k: edited.json()[k] for k in changes} == changes
    assert client.patch(f"/drafts/{draft['id']}", json={"segment": "autre"}).status_code == 422


def test_letter_preview_is_a_pdf(client: TestClient, session: Session, gmail: FakeGmail) -> None:
    draft = _draft(client, session)
    resp = client.get(f"/drafts/{draft['id']}/letter.pdf")
    assert resp.status_code == 200 and resp.content.startswith(b"%PDF")
    resp = client.get(f"/drafts/{draft['id']}/letter.pdf?download=true")
    assert resp.headers["content-disposition"] == 'attachment; filename="LM_Julien_Gasser_Morlay_ONG_A.pdf"'


def test_deposit_creates_gmail_draft_and_application(client: TestClient, session: Session,
                                                     gmail: FakeGmail) -> None:
    draft = _draft(client, session)
    resp = client.post(f"/drafts/{draft['id']}/deposit", json={})
    assert resp.status_code == 200, resp.text
    assert resp.json()["draft"]["status"] == "deposited" and resp.json()["warnings"] == []
    app_row = session.scalar(select(Application))
    assert app_row is not None and app_row.draft_id == draft["id"] and app_row.status == "new"
    # modification puis nouveau dépôt : même brouillon Gmail remplacé, pas de seconde candidature
    edited = client.patch(f"/drafts/{draft['id']}", json={"subject": "Candidature — Chargé S&E — Julien"})
    assert edited.json()["stale"] is True
    client.post(f"/drafts/{draft['id']}/deposit", json={})
    assert [d for _, d in gmail.saved] == [None, "r-1"]
    assert len(session.scalars(select(Application)).all()) == 1


def test_forbidden_term_blocks_and_warnings_need_force(client: TestClient, session: Session,
                                                       gmail: FakeGmail) -> None:
    bad = _draft(client, session, email_html="<p>Le MotInterdit vous salue</p>")
    resp = client.post(f"/drafts/{bad['id']}/deposit", json={"force": True})
    assert resp.status_code == 422 and resp.json()["detail"]["blocking"]
    doubtful = _draft(client, session, letter_html=LETTER + "<p>Et 45 000 ménages.</p>")
    resp = client.post(f"/drafts/{doubtful['id']}/deposit", json={})
    assert resp.status_code == 422 and "45000" in str(resp.json()["detail"]["warnings"])
    assert client.post(f"/drafts/{doubtful['id']}/deposit", json={"force": True}).status_code == 200
    assert len(gmail.saved) == 1


def test_contact_email_without_letter_nor_cv(client: TestClient, session: Session,
                                             gmail: FakeGmail) -> None:
    draft = _draft(client, session, letter_html="<p></p>", cv_file=None,
                   email_html="<p>Cher David, Chargé S&amp;E chez ONG A ?</p>")
    resp = client.post(f"/drafts/{draft['id']}/deposit", json={})
    assert resp.status_code == 200, resp.text
    raw = base64.urlsafe_b64decode(gmail.saved[0][0])
    assert b"application/pdf" not in raw
    empty_mail = client.patch(f"/drafts/{draft['id']}", json={"email_html": ""}).json()
    resp = client.post(f"/drafts/{empty_mail['id']}/deposit", json={"force": True})
    assert resp.status_code == 422 and "e-mail vide" in resp.json()["detail"]["blocking"]


def test_portal_draft_cannot_be_deposited(client: TestClient, session: Session, gmail: FakeGmail) -> None:
    draft = _draft(client, session, recipient=None, apply_url="https://portail.example.org")
    assert client.post(f"/drafts/{draft['id']}/deposit", json={}).status_code == 409


def test_sync_marks_sent_and_discarded(client: TestClient, session: Session, gmail: FakeGmail) -> None:
    draft = _draft(client, session)
    client.post(f"/drafts/{draft['id']}/deposit", json={})
    gmail.threads["t-1"] = ("sent", date(2026, 11, 2))
    assert client.post("/drafts/sync").json() == {"sent": 1, "discarded": 0}
    app_row = session.scalars(select(Application).execution_options(populate_existing=True)).one()
    assert app_row.status == "applied" and app_row.follow_up_at == date(2026, 11, 12)
    assert session.get_one(UserStatus, draft["offer_id"]).status == "applied"
    assert client.post(f"/drafts/{draft['id']}/deposit", json={}).status_code == 409
    other = _draft(client, session)
    client.post(f"/drafts/{other['id']}/deposit", json={})
    gmail.threads["t-1"] = ("missing", None)  # le fil du second brouillon a disparu
    assert client.post("/drafts/sync").json() == {"sent": 0, "discarded": 1}


def test_dossier_from_offer_is_empty_then_filled(client: TestClient, session: Session,
                                                gmail: FakeGmail) -> None:
    pdf = Path(os.environ["CV_DIR"]) / "pdf"
    (pdf / "CV_Julien_Gasser_Morlay_Expert_SocioEco_SuiviEval_FR.pdf").write_bytes(
        (pdf / "CV_A.pdf").read_bytes())
    offer = Offer(title="Chargé S&E", canonical_url="https://ex.org/2", organization="ONG Été",
                  language="fr", description="Écrire à rh@ong.example.org")
    session.add(offer)
    session.flush()
    session.add(OfferScore(offer_id=offer.id, final_score=0.8, recommended_cv="MEAL_FR"))
    session.commit()
    dossier = client.post(f"/offers/{offer.id}/draft").json()
    assert dossier["empty"] and dossier["status"] == "draft"
    assert dossier["cv_file"] == "CV_Julien_Gasser_Morlay_Expert_SocioEco_SuiviEval_FR.pdf"
    assert dossier["recipient"] == "rh@ong.example.org"
    assert dossier["letter_filename"] == "LM_Julien_Gasser_Morlay_ONG_Ete.pdf"
    assert session.get_one(UserStatus, offer.id).status == "interesting"
    assert client.post(f"/offers/{offer.id}/draft").json()["id"] == dossier["id"]  # pas de doublon
    assert client.get(f"/offers/{offer.id}").json()["draft_id"] == dossier["id"]
    # vide : le dépôt est refusé, même forcé
    resp = client.post(f"/drafts/{dossier['id']}/deposit", json={"force": True})
    assert resp.status_code == 422 and "e-mail vide" in resp.json()["detail"]["blocking"]
    # /candidatures remplit le dossier vide au lieu d'en créer un second
    filled = _draft(client, session, offer_id=offer.id, company_info="ONG locale, 40 salariés")
    assert filled["id"] == dossier["id"] and not filled["empty"]
    assert filled["company_info"] == "ONG locale, 40 salariés"
    # un dossier déjà rédigé n'est jamais écrasé
    assert _draft(client, session, offer_id=offer.id)["id"] != dossier["id"]


def test_unknown_recommended_cv_leaves_choice_open(client: TestClient, session: Session,
                                                   gmail: FakeGmail) -> None:
    offer = Offer(title="Data", canonical_url="https://ex.org/3", organization="Start-up")
    session.add(offer)
    session.flush()
    session.add(OfferScore(offer_id=offer.id, final_score=0.5, recommended_cv="INCONNU"))
    session.commit()
    assert client.post(f"/offers/{offer.id}/draft").json()["cv_file"] is None
    assert client.post("/offers/999999/draft").status_code == 404


def test_rejecting_offer_discards_only_empty_dossier(client: TestClient, session: Session,
                                                     gmail: FakeGmail) -> None:
    written = _draft(client, session)
    empty = client.post(f"/offers/{written['offer_id']}/draft").json()
    assert empty["id"] == written["id"]  # dossier déjà rédigé : rendu tel quel
    other = Offer(title="Autre", canonical_url="https://ex.org/4", organization="ONG B")
    session.add(other)
    session.commit()
    empty = client.post(f"/offers/{other.id}/draft").json()
    for offer_id in (written["offer_id"], other.id):
        client.patch(f"/offers/{offer_id}/status", json={"status": "ignored"})
    assert client.get(f"/drafts/{empty['id']}").json()["status"] == "discarded"
    assert client.get(f"/drafts/{written['id']}").json()["status"] == "draft"


def test_prospect_offer_discards_empty_dossier(client: TestClient, session: Session,
                                               gmail: FakeGmail) -> None:
    offer = Offer(title="Data engineer", canonical_url="https://ex.org/5", organization="ESN C")
    session.add(offer)
    session.commit()
    empty = client.post(f"/offers/{offer.id}/draft").json()
    r = client.patch(f"/offers/{offer.id}/status", json={"status": "prospect"})
    assert r.status_code == 200 and r.json()["status"] == "prospect"
    assert client.get(f"/drafts/{empty['id']}").json()["status"] == "discarded"


def test_sent_after_edit_in_gmail_is_not_discarded(client: TestClient, session: Session,
                                                   gmail: FakeGmail) -> None:
    draft = _draft(client, session)
    client.post(f"/drafts/{draft['id']}/deposit", json={})
    gmail.threads["t-1"] = ("missing", None)  # modifié dans Gmail puis envoyé : nouveau fil
    gmail.sent[("rh@example.org", draft["subject"])] = date.today()
    assert client.post("/drafts/sync").json() == {"sent": 1, "discarded": 0}
    assert client.get(f"/drafts/{draft['id']}").json()["status"] == "sent"


def test_delete_dossier_at_any_stage(client: TestClient, session: Session, gmail: FakeGmail) -> None:
    draft = _draft(client, session)
    client.post(f"/drafts/{draft['id']}/deposit", json={})
    gmail.threads["t-1"] = ("sent", date(2026, 11, 2))
    client.post("/drafts/sync")  # envoyée, avec sa candidature
    assert client.delete(f"/drafts/{draft['id']}").status_code == 204
    assert client.get(f"/drafts/{draft['id']}").status_code == 404
    assert session.scalars(select(Application).execution_options(populate_existing=True)).all() == []
    status = session.get_one(UserStatus, draft["offer_id"], populate_existing=True)
    assert status.status == "ignored"  # /candidatures ne la reprendra pas
    assert client.delete(f"/drafts/{draft['id']}").status_code == 404


def test_delete_application_removes_its_dossier(client: TestClient, session: Session,
                                                gmail: FakeGmail) -> None:
    draft = _draft(client, session)
    client.post(f"/drafts/{draft['id']}/deposit", json={})
    app_id = client.get("/applications").json()[0]["id"]
    assert client.delete(f"/applications/{app_id}").status_code == 204
    assert client.get("/applications").json() == []
    assert client.get(f"/drafts/{draft['id']}").status_code == 404
    manual = client.post("/applications", json={"organization": "Sans dossier"}).json()
    assert client.delete(f"/applications/{manual['id']}").status_code == 204


def test_portal_application_marked_sent_by_hand(client: TestClient, session: Session,
                                                gmail: FakeGmail) -> None:
    draft = _draft(client, session, recipient=None, apply_url="https://portail.example.org")
    out = client.post(f"/drafts/{draft['id']}/sent", json={"sent_at": "2026-10-27"}).json()
    assert out["status"] == "sent" and out["sent_at"] == "2026-10-27"
    app_row = session.scalars(select(Application)).one()
    assert app_row.status == "applied" and app_row.follow_up_at == date(2026, 11, 6)
    assert app_row.contact == "https://portail.example.org" and app_row.draft_id == draft["id"]
    assert session.get_one(UserStatus, draft["offer_id"]).status == "applied"
    assert client.post(f"/drafts/{draft['id']}/sent", json={}).status_code == 409
