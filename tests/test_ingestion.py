from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
import requests

from app.crud import create_event
from app.models import Event, Repo
from ingestion import enrich_repos as er
from ingestion import fetch_events as fe


def test_fetch_and_store_writes_events(db_session, db_sessionmaker, make_event, monkeypatch):
    monkeypatch.setattr(fe, "SessionLocal", db_sessionmaker)

    payload = [make_event(id="1", repo="org/a"), make_event(id="2", repo="org/b")]
    fake_response = MagicMock()
    fake_response.json.return_value = payload
    monkeypatch.setattr(fe.requests, "get", lambda *a, **kw: fake_response)

    fe.fetch_and_store()

    rows = db_session.query(Event).order_by(Event.id).all()
    assert [(r.id, r.repo) for r in rows] == [("1", "org/a"), ("2", "org/b")]


@pytest.mark.postgres  # SQLite's DateTime rejects strings
def test_fetch_and_store_parses_github_timestamps(db_session, db_sessionmaker, make_event, monkeypatch):
    monkeypatch.setattr(fe, "SessionLocal", db_sessionmaker)

    now = datetime.now(timezone.utc).replace(microsecond=0)
    fake_response = MagicMock()
    fake_response.json.return_value = [make_event(created_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"))]
    monkeypatch.setattr(fe.requests, "get", lambda *a, **kw: fake_response)

    fe.fetch_and_store()

    assert db_session.query(Event).one().created_at == now.replace(tzinfo=None)


def test_fetch_and_store_continues_after_bad_event(db_session, db_sessionmaker, make_event, monkeypatch):
    monkeypatch.setattr(fe, "SessionLocal", db_sessionmaker)

    payload = [
        {"id": "bad"},  # missing fields → KeyError inside create_event
        make_event(id="2", repo="org/b"),
    ]
    fake_response = MagicMock()
    fake_response.json.return_value = payload
    monkeypatch.setattr(fe.requests, "get", lambda *a, **kw: fake_response)

    fe.fetch_and_store()

    rows = db_session.query(Event).all()
    assert [r.id for r in rows] == ["2"]


def test_fetch_and_store_calls_github_events_url(db_session, db_sessionmaker, monkeypatch):
    monkeypatch.setattr(fe, "SessionLocal", db_sessionmaker)

    fake_response = MagicMock()
    fake_response.json.return_value = []
    mock_get = MagicMock(return_value=fake_response)
    monkeypatch.setattr(fe.requests, "get", mock_get)

    fe.fetch_and_store()

    mock_get.assert_called_once_with(
        fe.GITHUB_EVENTS_URL,
        params={"per_page": 100},
        headers=fe.HEADERS,
        timeout=fe.REQUEST_TIMEOUT,
    )


def test_fetch_and_store_drops_non_building_event_types(db_session, db_sessionmaker, make_event, monkeypatch):
    monkeypatch.setattr(fe, "SessionLocal", db_sessionmaker)

    payload = [
        make_event(id="push", type="PushEvent"),
        make_event(id="watch", type="WatchEvent"),
        make_event(id="fork", type="ForkEvent"),
        make_event(id="pr", type="PullRequestEvent"),
        make_event(id="sponsor", type="SponsorshipEvent"),
    ]
    fake_response = MagicMock()
    fake_response.json.return_value = payload
    monkeypatch.setattr(fe.requests, "get", lambda *a, **kw: fake_response)

    fe.fetch_and_store()

    stored = sorted(r.id for r in db_session.query(Event).all())
    assert stored == ["pr", "push"]


def test_fetch_and_store_prunes_events_older_than_retention(db_session, db_sessionmaker, make_event, monkeypatch):
    monkeypatch.setattr(fe, "SessionLocal", db_sessionmaker)

    stale = make_event(id="stale", created_at=datetime.now(timezone.utc) - timedelta(days=fe.RETENTION_DAYS + 1))
    create_event(db_session, stale)

    fake_response = MagicMock()
    fake_response.json.return_value = []
    monkeypatch.setattr(fe.requests, "get", lambda *a, **kw: fake_response)

    fe.fetch_and_store()

    assert db_session.query(Event).count() == 0


def test_fetch_and_store_raises_on_http_error(db_session, db_sessionmaker, monkeypatch):
    monkeypatch.setattr(fe, "SessionLocal", db_sessionmaker)

    fake_response = MagicMock()
    fake_response.raise_for_status.side_effect = requests.HTTPError("403 rate limited")
    monkeypatch.setattr(fe.requests, "get", lambda *a, **kw: fake_response)

    with pytest.raises(requests.HTTPError):
        fe.fetch_and_store()

    # No events should have been written, and the session should be closed cleanly.
    assert db_session.query(Event).count() == 0


def test_enrich_batch_writes_repo_on_success(db_session, db_sessionmaker, make_event, monkeypatch):
    monkeypatch.setattr(er, "SessionLocal", db_sessionmaker)
    create_event(db_session, make_event(id="1", repo="org/needs-enrich"))

    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.json.return_value = {"language": "Python", "topics": ["api", "cli"]}
    monkeypatch.setattr(er.requests, "get", lambda *a, **kw: fake_response)

    er.enrich_batch()

    repo = db_session.query(Repo).filter_by(name="org/needs-enrich").one()
    assert repo.language == "Python"
    assert repo.topics == ["api", "cli"]


def test_enrich_batch_skips_non_200_responses(db_session, db_sessionmaker, make_event, monkeypatch):
    monkeypatch.setattr(er, "SessionLocal", db_sessionmaker)
    create_event(db_session, make_event(id="1", repo="org/flaky"))

    fake_response = MagicMock()
    fake_response.status_code = 500
    monkeypatch.setattr(er.requests, "get", lambda *a, **kw: fake_response)

    er.enrich_batch()

    assert db_session.query(Repo).count() == 0


def test_enrich_batch_dead_repos_do_not_starve_live_ones(db_session, db_sessionmaker, make_event, monkeypatch):
    monkeypatch.setattr(er, "SessionLocal", db_sessionmaker)
    for i in range(er.BATCH_SIZE):  # a full batch of deleted repos, sorted first
        create_event(db_session, make_event(id=f"d{i}", repo=f"a/dead{i}"))
    create_event(db_session, make_event(id="live", repo="b/live"))

    def fake_get(url, **kw):
        response = MagicMock()
        response.status_code = 404 if "dead" in url else 200
        response.json.return_value = {"language": "Go", "topics": []}
        return response

    monkeypatch.setattr(er.requests, "get", fake_get)

    er.enrich_batch()
    er.enrich_batch()

    assert db_session.get(Repo, "b/live").language == "Go"
    dead = db_session.get(Repo, "a/dead0")
    assert dead.language is None
    assert dead.topics == []


def test_enrich_batch_keeps_metadata_when_repo_becomes_unavailable(db_session, db_sessionmaker, make_event, monkeypatch):
    monkeypatch.setattr(er, "SessionLocal", db_sessionmaker)
    create_event(db_session, make_event(id="1", repo="org/gone"))
    stale = datetime.now(timezone.utc) - timedelta(days=10)
    db_session.add(Repo(name="org/gone", language="Python", topics=["api"], fetched_at=stale))
    db_session.commit()

    monkeypatch.setattr(er.requests, "get", lambda *a, **kw: MagicMock(status_code=404))

    er.enrich_batch()

    db_session.expire_all()
    repo = db_session.get(Repo, "org/gone")
    assert (repo.language, repo.topics) == ("Python", ["api"])
    assert repo.fetched_at > stale.replace(tzinfo=None)


def test_enrich_batch_stops_on_rate_limit(db_session, db_sessionmaker, make_event, monkeypatch):
    monkeypatch.setattr(er, "SessionLocal", db_sessionmaker)
    create_event(db_session, make_event(id="1", repo="org/a"))
    create_event(db_session, make_event(id="2", repo="org/b"))

    rate_limited = MagicMock()
    rate_limited.status_code = 403
    rate_limited.headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "9999999999"}
    mock_get = MagicMock(return_value=rate_limited)
    monkeypatch.setattr(er.requests, "get", mock_get)

    er.enrich_batch()

    # Stop the batch on the first rate-limited response instead of burning the
    # rest of the token budget on calls that will also be rejected.
    assert mock_get.call_count == 1
    assert db_session.query(Repo).count() == 0


def test_enrich_batch_calls_repos_api_with_headers(db_session, db_sessionmaker, make_event, monkeypatch):
    monkeypatch.setattr(er, "SessionLocal", db_sessionmaker)
    create_event(db_session, make_event(id="1", repo="org/foo"))

    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.json.return_value = {"language": "Go", "topics": []}
    mock_get = MagicMock(return_value=fake_response)
    monkeypatch.setattr(er.requests, "get", mock_get)

    er.enrich_batch()

    mock_get.assert_called_once_with(
        "https://api.github.com/repos/org/foo",
        headers=er.HEADERS,
        timeout=er.REQUEST_TIMEOUT,
    )
