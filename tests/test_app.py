import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from shiftless import app as app_module
from shiftless import backfill
from shiftless.settings import Settings
from tests.conftest import URL, alembic


@pytest.fixture
def client_for(db, monkeypatch):
    def make(version: int) -> TestClient:
        monkeypatch.setattr(app_module, "get_settings", lambda: Settings(database_url=URL, app_version=version))
        return TestClient(app_module.app)

    return make


def test_v1_reads_and_writes_phone_and_survives_the_expand_phase(client_for):
    command.upgrade(alembic(), "0003")
    with client_for(1) as c:
        new = c.post("/patients", json={"mrn": "A1", "full_name": "A", "phone": "98765 43210", "email": "a@x.org"})
        assert new.status_code == 201
        pid = new.json()["id"]
        assert c.get(f"/patients/{pid}").json()["phone"] == "98765 43210"
        assert c.patch(f"/patients/{pid}", json={"email": "b@x.org"}).status_code == 200
        assert c.get("/patients", params={"email": "b@x.org"}).json()[0]["id"] == pid
        assert c.get("/patients/99999999").status_code == 404
        assert c.patch("/patients/99999999", json={"email": "c@x.org"}).status_code == 404
        assert c.patch(f"/patients/{pid}", json={}).status_code == 422
        assert c.post("/patients", json={"mrn": "A2"}).status_code == 422


def test_v2_uses_phone_e164_after_contract(client_for):
    command.upgrade(alembic(), "0002")
    engine = create_engine(URL)
    backfill.run(engine, backfill.BACKFILLS["phone_e164"], pause_ms=0)
    engine.dispose()
    command.upgrade(alembic(), "head")
    with client_for(2) as c:
        pid = c.post(
            "/patients", json={"mrn": "B1", "full_name": "B", "phone": "98765 43210", "email": "b1@x.org"}
        ).json()["id"]
        assert c.get(f"/patients/{pid}").json()["phone"] == "+919876543210"
        c.patch(f"/patients/{pid}", json={"phone": "+91 99999 00000"})
        assert c.get(f"/patients/{pid}").json()["phone"] == "+919999900000"
        assert c.get("/patients/2").json()["phone"].startswith("+91")
        assert c.get("/healthz").json() == {"status": "ok"}
