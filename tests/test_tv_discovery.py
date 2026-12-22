"""The catalogues Nomad TV relies on are part of the server, and are not open to everyone."""
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import app
from app.routers import auth, tv_discovery as tv


@pytest.fixture
def client():
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.mark.parametrize("path", ["ready", "discover?tab=popular", "art/tt1234567", "space", "plex?tab=new"])
def test_needs_a_sign_in(client, path):
    assert client.get("/api/tv/" + path).status_code == 401


def test_a_restricted_profile_cannot_browse():
    with pytest.raises(HTTPException) as refused:
        tv.unrestricted(uid=1, policy={"enabled": True})
    assert refused.value.status_code == 403
    assert tv.unrestricted(uid=1, policy=None) == 1


def test_lists_films_that_are_out(client, monkeypatch):
    app.dependency_overrides[tv.unrestricted] = lambda: 1
    films = [{"imdb_id": "tt0000001", "title": "Out", "released": "2020-01-01", "trend": 1.0},
             {"imdb_id": "tt0000002", "title": "Not yet", "released": "2999-01-01", "trend": 2.0}]
    monkeypatch.setattr(tv, "public_page", lambda path, period: films)
    reply = client.get("/api/tv/discover?tab=trending")
    assert reply.status_code == 200
    assert [x["title"] for x in reply.json()["items"]] == ["Out"]


def test_names_match_whole_words_and_the_year():
    assert tv.matches("The.Kestrel.1998.1080p.mkv", "The Kestrel", "1998")
    assert not tv.matches("The.Kestrel.1998.1080p.mkv", "Kestrel", "2026")
    assert not tv.matches("Kestrels.1998.mkv", "Kestrel", "")
