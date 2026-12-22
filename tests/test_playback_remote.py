"""Playing on another device: who may, what is found, and that nothing starts late or twice."""
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import database
from app.main import app
from app.routers import auth, playback_remote as remote
from app.services.playback.devices import PlaybackDeviceStore

FULL = {"remote_play": True, "remote_plex": True, "remote_control": True}
ALL = "/api/playback/remote"


@pytest.fixture
def store(tmp_path, monkeypatch):
    store = PlaybackDeviceStore(db_path=str(tmp_path / "devices.db"))
    monkeypatch.setattr(remote, "device_store", store)
    from app.routers import playback_devices
    monkeypatch.setattr(playback_devices, "device_store", store)
    users = {1: {"id": 1, "username": "admin", "is_admin": 1}, 2: {"id": 2, "username": "sam", "is_admin": 0}, 3: {"id": 3, "username": "alex", "is_admin": 0}}
    monkeypatch.setattr(database, "get_user_by_id", users.get)
    monkeypatch.setattr(database, "get_all_users", lambda: list(users.values()))
    monkeypatch.setattr(remote.plex, "config", lambda: (_ for _ in ()).throw(HTTPException(503, "no Plex")))
    store.register(user_id=1, device_id="tv", name="Living room TV", kind="android", capabilities=FULL)
    store.register(user_id=2, device_id="phone", name="Sam's phone", kind="android", capabilities=FULL)
    return store


@pytest.fixture
def client():
    yield TestClient(app)
    app.dependency_overrides.pop(auth.get_current_user_id, None)


def sign_in(user_id):
    app.dependency_overrides[auth.get_current_user_id] = lambda: user_id


@pytest.fixture
def library():
    """Rows in the real (test) database, removed afterwards."""
    paths = []

    def add(category, path, *, name=None, year=None, size=1, title=None, imdb=None):
        paths.append(path)
        conn = database.get_db()
        try:
            conn.execute("INSERT OR REPLACE INTO library_index (path, category, name, folder, size, year) VALUES (?,?,?,?,?,?)",
                         (path, category, name or path.rsplit("/", 1)[-1], "", size, year))
            if title or imdb:
                conn.execute("INSERT OR REPLACE INTO file_metadata (path, title, imdb_id, year) VALUES (?,?,?,?)", (path, title, imdb, year))
            conn.commit()
        finally:
            database.return_db(conn)

    yield add
    conn = database.get_db()
    try:
        for path in paths:
            conn.execute("DELETE FROM library_index WHERE path=?", (path,))
            conn.execute("DELETE FROM file_metadata WHERE path=?", (path,))
            conn.execute("DELETE FROM progress WHERE path=?", (path,))
        conn.commit()
    finally:
        database.return_db(conn)


def find(**what):
    found = remote.find_local(remote.PlayRequest(**what))
    return found and found["path"]


def test_finds_a_film_by_id_then_by_name_and_year(library):
    library("movies", "/data/movies/Zz Kestrel (1998)/kestrel.mkv", size=5)
    library("movies", "/data/movies/Zz Kestrel (2026)/kestrel.mkv", size=5)
    library("movies", "/data/movies/Zz Kestrel (2026)/kestrel 4k.mkv", size=9)
    library("movies", "/data/movies/other/whatever.mkv", title="Something else", imdb="tt7654321")
    library("movies", "/data/movies/Zz Kestrel Returns (2026)/a.mkv")
    assert find(title="Zz Kestrel", year=2026) == "/data/movies/Zz Kestrel (2026)/kestrel 4k.mkv"
    assert find(title="Zz Kestrel", year=1998) == "/data/movies/Zz Kestrel (1998)/kestrel.mkv"
    assert find(title="Zz Kestrel", imdb_id="tt7654321") == "/data/movies/other/whatever.mkv"
    assert find(title="Zz Kestr") is None
    assert find(title="Zz Kestrel", year=2010) is None


def test_scene_names_accents_and_punctuation(library):
    library("movies", "/data/movies/Zz.Amelie.2001.1080p.BluRay.mkv")
    library("movies", "/data/movies/Zz Kings and Queens (2004).mkv")
    library("movies", "/data/movies/Zz Kings and Queens (2004).srt")
    assert find(title="Zz Amélie", year=2001)
    assert find(title="Zz King's & Queens", year=2004).endswith(".mkv")


def test_finds_the_right_episode(library):
    library("shows", "/data/shows/Zz Marrow Lane (2024)/Season 02/Zz Marrow Lane S02E03.mkv")
    library("shows", "/data/shows/Zz Marrow Lane (2024)/Season 02/Zz Marrow Lane S02E13.mkv")
    want = dict(kind="series", title="Zz Marrow Lane", year=2024, season=2)
    assert find(**want, episode=3).endswith("S02E03.mkv")
    assert find(**want, episode=1) is None


def test_play_reaches_the_device_once(store, client, library):
    path = "/data/movies/Zz Kestrel (2026)/k.mkv"
    library("movies", path)
    sign_in(1)
    sent = client.post(f"{ALL}/devices/tv/play", json={"title": "Zz Kestrel", "year": 2026})
    assert sent.status_code == 202 and sent.json()["source"] == "nomad"
    claimed = client.get("/api/playback/devices/tv/commands").json()["commands"]
    assert [c["command"] for c in claimed] == ["play"] and claimed[0]["payload"]["path"] == path
    assert store.claim(user_id=1, target_device_id="tv", retry_after_seconds=0) == []
    client.post(f"/api/playback/devices/tv/commands/{claimed[0]['id']}/ack", json={"status": "completed"})
    assert client.get(f"{ALL}/commands/{sent.json()['id']}").json()["status"] == "completed"


def test_a_late_play_is_failed_not_delivered(store):
    late = store.enqueue(user_id=1, target_device_id="tv", command="play", payload={"path": "x"})
    handoff = store.enqueue(user_id=1, target_device_id="tv", command="handoff", payload={"path": "x"})
    conn = store._connect()
    conn.execute("UPDATE playback_device_commands SET created_at=?", ((datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),))
    conn.commit()
    conn.close()
    assert [c.id for c in store.claim(user_id=1, target_device_id="tv")] == [handoff.id]
    assert store.get_command(user_id=1, command_id=late.id).status == "failed"


def test_an_unanswered_command_reads_as_failed(store, client):
    command = store.enqueue(user_id=1, target_device_id="tv", command="play", payload={"path": "x"})
    conn = store._connect()
    conn.execute("UPDATE playback_device_commands SET created_at=?", ((datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),))
    conn.commit()
    conn.close()
    sign_in(1)
    assert client.get(f"{ALL}/commands/{command.id}").json()["status"] == "failed"


def test_only_an_admin_reaches_other_accounts(store, client, library):
    library("movies", "/data/movies/Zz Kestrel (2026)/k.mkv")
    want = {"title": "Zz Kestrel", "user_id": 2}
    sign_in(3)
    assert client.post(f"{ALL}/devices/phone/play", json=want).status_code == 403
    assert client.post(f"{ALL}/devices/phone/control", json={"action": "stop", "user_id": 2}).status_code == 403
    assert client.get(f"{ALL}/devices").json()["devices"] == []
    sign_in(1)
    sent = client.post(f"{ALL}/devices/phone/play", json=want)
    assert sent.status_code == 202
    assert client.get(f"{ALL}/commands/{sent.json()['id']}?owner=2").status_code == 200
    assert [c.command for c in store.claim(user_id=2, target_device_id="phone")] == ["play"]
    sign_in(3)
    assert client.get(f"{ALL}/commands/{sent.json()['id']}?owner=2").status_code == 403


def test_who_is_playing_what(store, client):
    sign_in(2)
    now = {"title": "Kestrel", "who": "Sam", "state": "paused", "position": 60, "duration": 7200}
    assert client.post("/api/playback/devices/phone/heartbeat", json={"now_playing": now}).status_code == 200
    assert client.post("/api/playback/devices/phone/heartbeat", json={}).status_code == 200  # an older app: says nothing about it
    sign_in(1)
    listed = client.get(f"{ALL}/devices").json()
    assert listed["all_accounts"] is True
    phone = next(d for d in listed["devices"] if d["id"] == "phone")
    assert phone["user"] == "sam" and phone["now_playing"]["who"] == "Sam" and phone["can"] == ["play", "plex", "control"]
    assert datetime.now(timezone.utc) - datetime.fromisoformat(phone["last_seen"]) < timedelta(minutes=1)
    sign_in(2)
    assert [d["id"] for d in client.get(f"{ALL}/devices").json()["devices"]] == ["phone"]
    client.post("/api/playback/devices/phone/heartbeat", json={"now_playing": None})
    assert client.get(f"{ALL}/devices").json()["devices"][0]["now_playing"] is None


def test_closed_and_old_apps_are_refused_with_a_reason(store, client):
    sign_in(1)
    store.register(user_id=1, device_id="old", name="Old phone")
    assert "Update the Nomad app" in client.post(f"{ALL}/devices/old/play", json={"title": "Zz"}).json()["detail"]
    conn = store._connect()
    conn.execute("UPDATE playback_devices SET last_seen=?", ((datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),))
    conn.commit()
    conn.close()
    closed = client.post(f"{ALL}/devices/tv/play", json={"title": "Zz"})
    assert closed.status_code == 409 and "not open" in closed.json()["detail"] and closed.headers["X-Nomad-Reason"] == "closed"


def test_plex_is_only_asked_for_an_admin_device(store, client, monkeypatch):
    def catalog(path, params=None):
        if path == "/library/sections":
            return {"Directory": [{"key": "1", "type": "movie"}, {"key": "2", "type": "show"}]}
        if path == "/library/sections/1/all":
            return {"Metadata": [
                {"ratingKey": "10", "title": "Zz Kestrel Returns", "year": 2026, "Media": [{"width": 1}]},
                {"ratingKey": "11", "title": "Zz Kestrel", "year": 2026, "viewOffset": 90000, "Media": [{"width": 1920}, {"width": 3840}]}]}
        if path == "/library/sections/2/all":
            return {"Metadata": [{"ratingKey": "20", "title": "Zz Lane", "Guid": [{"id": "imdb://tt1234567"}]}]}
        assert path == "/library/metadata/20/allLeaves"
        return {"Metadata": [{"ratingKey": "21", "parentIndex": 1, "index": 1, "Media": [{}]}, {"ratingKey": "22", "parentIndex": 1, "index": 2, "Media": [{}]}]}

    monkeypatch.setattr(remote.plex, "config", lambda: ("http://plex.invalid:32400", "private"))
    monkeypatch.setattr(remote.plex, "catalog", catalog)
    sign_in(1)
    assert client.post(f"{ALL}/devices/tv/play", json={"title": "Zz Kestrel", "year": 2026}).json()["source"] == "plex"
    payload = store.claim(user_id=1, target_device_id="tv")[0].payload
    assert payload["url"] == "/api/plex/stream/11/1" and payload["position"] == 90 and "private" not in str(payload)
    episode = remote.find_plex(remote.PlayRequest(kind="series", title="Zz Other name", imdb_id="tt1234567", season=1, episode=2))
    assert episode["url"] == "/api/plex/stream/22/0"
    assert client.post(f"{ALL}/devices/phone/play", json={"title": "Zz Kestrel", "user_id": 2}).headers["X-Nomad-Reason"] == "not_found"


def test_resumes_where_the_account_left_off(store, client, library):
    path = "/data/movies/Zz Kestrel (2026)/k.mkv"
    library("movies", path)
    conn = database.get_db()
    conn.execute('INSERT OR REPLACE INTO progress (user_id, path, "current_time", duration) VALUES (1, ?, 600, 7200)', (path,))
    conn.commit()
    database.return_db(conn)
    sign_in(1)
    client.post(f"{ALL}/devices/tv/play", json={"title": "Zz Kestrel"})
    client.post(f"{ALL}/devices/tv/play", json={"title": "Zz Kestrel", "resume": False})
    assert [c.payload["position"] for c in store.claim(user_id=1, target_device_id="tv")] == [600, 0]


# ------------------------------------------------------------------ what exactly is playing

@pytest.fixture
def fresh():
    remote._known.clear()
    remote._asking.clear()


def told(client, device="tv"):
    return next(d for d in client.get(ALL + "/devices").json()["devices"] if d["id"] == device)["now_playing"]


def playing(client, path, title, **more):
    assert client.post("/api/playback/devices/tv/heartbeat", json={"now_playing": {"title": title, "path": path, **more}}).status_code == 200


def test_a_local_file_is_named_by_the_library(store, client, library, fresh):
    sign_in(1)
    library("shows", "/data/shows/Zz Kestrel (2022)/Season 01/zz.kestrel.s01e02.mkv", imdb="tt1234567", title="Zz Kestrel")
    playing(client, "/data/shows/Zz Kestrel (2022)/Season 01/zz.kestrel.s01e02.mkv", "zz.kestrel.s01e02.mkv")
    now = told(client)
    assert (now["title"], now["imdb_id"], now["year"]) == ("Zz Kestrel S01E02", "tt1234567", 2022)
    library("movies", "/data/movies/Zz.Film.2024.1080p.mkv", name="Zz.Film.2024.1080p.mkv")
    playing(client, "/data/movies/Zz.Film.2024.1080p.mkv", "Zz.Film.2024.1080p.mkv")
    now = told(client)
    assert (now["title"], now["year"]) == ("Zz Film", 2024) and "imdb_id" not in now


def test_what_nomad_does_not_know_stays_as_the_device_said(store, client, fresh):
    sign_in(1)
    playing(client, "/data/movies/nobody indexed this.mkv", "As told", imdb_id="tt7654321")
    assert (told(client)["title"], told(client)["imdb_id"]) == ("As told", "tt7654321")


def test_a_plex_episode_names_its_series(store, client, fresh, monkeypatch):
    sign_in(1)
    items = {"/library/metadata/22": {"type": "episode", "title": "Half Loop", "grandparentTitle": "Zz Kestrel", "grandparentRatingKey": "20",
                                      "parentIndex": 1, "index": 2, "year": 2023, "Guid": [{"id": "imdb://tt9999999"}]},
             "/library/metadata/20": {"type": "show", "title": "Zz Kestrel", "year": 2022, "Guid": [{"id": "imdb://tt1234567"}]}}
    leaves = [{"ratingKey": str(key), "parentIndex": season, "index": episode, "Media": [{"width": 1920}]}
              for key, season, episode in ((9, 0, 1), (21, 1, 1), (22, 1, 2), (31, 2, 1))]
    items.update({f"/library/metadata/{e['ratingKey']}": e for e in leaves if e["ratingKey"] != "22"})
    asked = []

    def catalog(path, params=None):
        asked.append(path)
        return {"Metadata": leaves if path.endswith("/allLeaves") else [items[path]]}

    monkeypatch.setattr(remote.plex, "catalog", catalog)
    playing(client, "plex:22", "Half Loop")
    for _ in range(100):
        now = told(client)
        if "imdb_id" in now:
            break
        time.sleep(0.02)
    assert (now["title"], now["episode_title"], now["imdb_id"], now["year"]) == ("Zz Kestrel S01E02", "Half Loop", "tt1234567", 2022)
    assert len(asked) == 3  # and not again for every look
    assert "next" in now["can"] and "previous" in now["can"] and "next" not in now

    # The next one after the season's last is the next season's first, never a special.
    assert client.post(ALL + "/devices/tv/control", json={"action": "next"}).status_code == 202
    sent = store.claim(user_id=1, target_device_id="tv")[0]
    assert sent.command == "play" and sent.payload["position"] == 0
    assert (sent.payload["path"], sent.payload["title"], sent.payload["imdb_id"]) == ("plex:31", "Zz Kestrel S02E01", "tt1234567")
    assert sent.payload["url"] == "/api/plex/stream/31/0"

    # An ordinary account cannot read titles out of Plex by claiming to play them.
    assert remote._known_about("plex:22", False) == {}


def test_a_slow_or_broken_plex_keeps_nobody_waiting(store, client, fresh, monkeypatch):
    sign_in(1)
    asked = []

    def catalog(path, params=None):
        asked.append(path)
        time.sleep(0.5)
        raise HTTPException(502, "off")

    monkeypatch.setattr(remote.plex, "catalog", catalog)
    playing(client, "plex:23", "Half Loop")
    started = time.monotonic()
    assert told(client)["title"] == "Half Loop" and time.monotonic() - started < 0.4
    time.sleep(0.7)
    assert told(client)["title"] == "Half Loop" and len(asked) == 1


def test_the_position_moves_on_while_it_plays(store, client, fresh):
    sign_in(1)
    device = store.get(user_id=1, device_id="tv")
    now = {"title": "Dune", "position": 60.0, "duration": 100.0, "state": "playing", "told_at": time.time() - 8}
    from dataclasses import replace
    assert replace(device, now_playing=now).to_dict()["now_playing"]["position"] == pytest.approx(68, abs=0.5)
    assert replace(device, now_playing={**now, "position": 98.0}).to_dict()["now_playing"]["position"] == 100
    assert replace(device, now_playing={**now, "state": "paused"}).to_dict()["now_playing"] == {k: v for k, v in {**now, "state": "paused"}.items() if k != "told_at"}


# ------------------------------------------------------------------ the rest of a remote control

NEW = {**FULL, "remote_actions": ["seek", "skip", "audio", "subtitles", "dance"]}


def control(client, device="tv", **what):
    return client.post(f"{ALL}/devices/{device}/control", json=what)


def test_seek_skip_and_tracks_reach_an_app_that_knows_them(store, client, fresh):
    sign_in(1)
    playing(client, "/data/movies/x.mkv", "X")
    assert told(client)["can"] == ["pause", "resume", "stop"]
    old = control(client, action="seek", position=60)
    assert old.status_code == 409 and old.headers["X-Nomad-Reason"] == "outdated"

    store.register(user_id=1, device_id="tv", name="Living room TV", kind="tv", capabilities=NEW)
    tracks = [{"id": "a1.0", "name": "English 5.1", "on": True}, {"id": "a2.0", "name": "French"}]
    playing(client, "/data/movies/x.mkv", "X", audio=tracks, subtitles=[])
    now = told(client)
    assert now["can"] == ["pause", "resume", "stop", "seek", "skip", "audio", "subtitles"]
    assert now["audio"][0] == tracks[0] and now["subtitles"] == []
    for what in ({"action": "seek", "position": 61.5}, {"action": "skip", "seconds": -30}, {"action": "audio", "track": "a2.0"}, {"action": "subtitles", "track": "off"}):
        assert control(client, **what).status_code == 202
        assert store.claim(user_id=1, target_device_id="tv")[0].payload == what
    for bad in ({"action": "seek"}, {"action": "skip"}, {"action": "audio"}, {"action": "audio", "track": "off"}):
        assert control(client, **bad).status_code == 400
    for bad in ({"action": "dance"}, {"action": "seek", "position": -1}, {"action": "audio", "track": "a b"}):
        assert control(client, **bad).status_code == 422
    assert store.claim(user_id=1, target_device_id="tv") == []


def test_next_among_local_files(store, client, library, fresh):
    sign_in(1)
    at = "/data/shows/Zz Kestrel (2022)/Season 01/zz.kestrel.s01e0%d.mkv"
    for n in (1, 2):
        library("shows", at % n)
    library("shows", "/data/shows/Zz Kestrel (2022) Extra/Season 01/other.s01e03.mkv")
    playing(client, at % 1, "x")
    assert "next" in told(client)["can"] and "previous" not in told(client)["can"]
    assert control(client, action="next").status_code == 202
    assert store.claim(user_id=1, target_device_id="tv")[0].payload["path"] == at % 2
    playing(client, at % 2, "x")
    last = control(client, action="next")
    assert last.status_code == 409 and last.headers["X-Nomad-Reason"] == "not_found"
    client.post("/api/playback/devices/tv/heartbeat", json={"now_playing": None})
    assert control(client, action="next").headers["X-Nomad-Reason"] == "gone"


def test_move_stops_the_first_device_only_once_the_second_plays(store, client, fresh):
    sign_in(1)
    playing(client, "/data/movies/x.mkv", "X", position=600, duration=6000)
    move = lambda **to: client.post(f"{ALL}/devices/tv/move", json=to)
    assert move(to="tv").status_code == 400
    assert move(to="nobody").headers["X-Nomad-Reason"] == "no_device"
    sent = move(to="phone", to_user_id=2)
    assert sent.status_code == 202 and sent.json()["user_id"] == 2
    play = store.claim(user_id=2, target_device_id="phone")[0]
    assert play.payload["path"] == "/data/movies/x.mkv" and 600 <= play.payload["position"] < 605
    assert store.claim(user_id=1, target_device_id="tv") == []

    sign_in(2)
    ack = f"/api/playback/devices/phone/commands/{play.id}/ack"
    assert client.post(ack, json={"status": "failed"}).status_code == 200
    assert store.claim(user_id=1, target_device_id="tv") == []
    assert client.post(ack, json={"status": "completed"}).status_code == 200
    assert store.claim(user_id=1, target_device_id="tv")[0].payload == {"action": "stop"}
    # Somebody else's TV cannot be emptied by an ordinary account.
    assert client.post(f"{ALL}/devices/tv/move", json={"user_id": 1, "to": "phone"}).status_code == 403


def test_a_move_leaves_what_was_started_meanwhile_alone(store, client, fresh):
    sign_in(1)
    store.register(user_id=1, device_id="tv2", name="Bedroom", kind="tv", capabilities=FULL)
    playing(client, "/data/movies/x.mkv", "X", position=600)
    assert client.post(f"{ALL}/devices/tv/move", json={"to": "tv2"}).status_code == 202
    play = store.claim(user_id=1, target_device_id="tv2")[0]
    playing(client, "/data/movies/another.mkv", "Another")
    client.post(f"/api/playback/devices/tv2/commands/{play.id}/ack", json={"status": "completed"})
    assert store.claim(user_id=1, target_device_id="tv") == []


def test_continue_lists_what_is_half_watched(store, client, library, fresh):
    sign_in(1)
    show, film, done = "/data/shows/Zz Kestrel (2022)/Season 01/k.s01e02.mkv", "/data/movies/Zz.Film.2024.mkv", "/data/movies/Zz.Done.2024.mkv"
    library("shows", show, imdb="tt1234567", title="Zz Kestrel")
    library("movies", film)
    library("movies", done)
    conn = database.get_db()
    try:
        for path, position, when in ((show, 600, "2026-12-22 19:00:00"), (film, 900, "2026-12-21 19:00:00"), (done, 5900, "2026-12-22 20:00:00")):
            conn.execute('INSERT OR REPLACE INTO progress (user_id, path, "current_time", duration, last_played) VALUES (1,?,?,6000,?)', (path, position, when))
        conn.commit()
    finally:
        database.return_db(conn)
    items = [i for i in client.get(ALL + "/continue").json()["items"] if i["title"].startswith("Zz")]
    assert [(i["title"], i["kind"], i.get("season"), i.get("episode"), i["position"]) for i in items] == [("Zz Kestrel", "series", 1, 2, 600), ("Zz Film", "movie", None, None, 900)]
    assert items[0]["imdb_id"] == "tt1234567" and items[1]["year"] == 2024


def test_a_waiting_device_gets_a_command_at_once(store, client, fresh):
    sign_in(1)
    at = "/api/playback/devices/tv/commands"
    started = time.monotonic()
    assert client.get(at, params={"wait": 0.5}).json() == {"commands": []}
    assert 0.4 < time.monotonic() - started < 2
    threading.Timer(0.4, lambda: store.enqueue(user_id=1, target_device_id="tv", command="control", payload={"action": "pause"})).start()
    started = time.monotonic()
    assert client.get(at, params={"wait": 10}).json()["commands"][0]["payload"] == {"action": "pause"}
    assert time.monotonic() - started < 2
