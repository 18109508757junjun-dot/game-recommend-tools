"""Five offline SYE 6602 checks. Run from backend with pytest -vs tests/test_course.py."""

import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from app.domain.enums import CanonicalGenre, GeneId
from app.domain.llm import RankedCandidate
from app.domain.recommendations import StartRecommendationRequest
from app.persistence.database import create_database
from app.persistence.repositories import GameRepository
from app.services.recommendation import RecommendationService
from tests.factories import make_game
from tests.test_services_api import api_app, questionnaire_payload  # noqa: F401

pytestmark = pytest.mark.asyncio
TRACKS = ("same_track", "cross_track")


@pytest.fixture
def course_app(api_app):
    """Extend the existing isolated Windows RPG fixture with a Windows action game."""
    app, llm = api_app
    with app.state.services.database.session_factory.begin() as session:
        GameRepository(session).upsert(make_game(30, genre=CanonicalGenre.ACTION))
    llm.ranking_result.cross_track = [
        RankedCandidate(
            appid=30,
            rank=1,
            ranking_reason="Challenge fit",
            matched_gene_ids=[GeneId.CHALLENGE],
            evidence_ids=["ev_30_challenge"],
        )
    ]
    print(f"\nWindows fixtures: RPG 20, Action 30 | {type(llm).__name__}")
    return app, llm


def client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


async def create_profile(c: httpx.AsyncClient, platform: str = "windows") -> str:
    data = questionnaire_payload()
    data["hard_filters"]["platforms"] = [platform]
    response = await c.post("/api/profiles", json=data)
    print(f"POST /api/profiles | {len(data['gene_targets'])} targets, {platform} -> {response.status_code}")
    assert response.status_code == 201
    return response.json()["profile"]["profile_id"]


async def recommend(c: httpx.AsyncClient, profile_id: str):
    start = await c.post("/api/recommendations", json={"profile_id": profile_id, "tracks": TRACKS})
    print(f"POST /api/recommendations | both tracks -> {start.status_code}")
    assert start.status_code == 202
    ids = start.json()
    # The ASGI transport waits for FastAPI's background task before returning.
    job_response = await c.get(f"/api/jobs/{ids['job']['job_id']}")
    result = await c.get(f"/api/recommendations/{ids['run_id']}")
    assert job_response.status_code == result.status_code == 200
    job = job_response.json()["job"]
    run = result.json()["recommendation"]
    assert run["profile_id"] == profile_id and run["run_id"] == ids["run_id"]
    print(f"GET result -> {result.status_code} | job={job['status']} run={run['status']}")
    for track in TRACKS:
        print(track, [(g["appid"], g["evidence_ids"]) for g in run[track]])
    return job, run


async def test_1_normal(course_app):
    app, llm = course_app
    async with client(app) as c:
        job, run = await recommend(c, await create_profile(c))
    assert job["status"] == "completed" and run["status"] == "ok"
    for track, appid in zip(TRACKS, (20, 30)):
        (item,) = run[track]
        assert item["appid"] == appid and item["ai_rank"] == 1
        assert item["evidence_ids"] == [f"ev_{appid}_challenge"]
    assert llm.calls["rank_candidates"] == 1


async def test_2_invalid(course_app):
    app, llm = course_app
    data = questionnaire_payload()
    del data["gene_targets"]
    async with client(app) as c:
        response = await c.post("/api/profiles", json=data)
    error = response.json()
    field = error["details"]["problems"][0]["loc"][-1]
    print(f"POST /api/profiles without gene_targets -> {response.status_code}")
    print(f"error={error['code']} field={field} model calls={sum(llm.calls.values())}")
    assert response.status_code == 400 and error["code"] == "invalid_input"
    assert field == "gene_targets" and not llm.calls


async def test_3_no_match(course_app):
    app, llm = course_app
    async with client(app) as c:
        job, run = await recommend(c, await create_profile(c, "linux"))
    print("Model calls:", sum(llm.calls.values()))
    assert job["status"] == "completed" and run["status"] == "no_match"
    assert run["same_track"] == run["cross_track"] == [] and not llm.calls


async def test_4_forced_error(course_app, monkeypatch):
    app, llm = course_app
    bad = llm.ranking_result.same_track[0]
    bad.appid = 999
    print("Injected same-track AppID:", bad.appid)
    rank = AsyncMock(wraps=llm.rank_candidates)
    monkeypatch.setattr(llm, "rank_candidates", rank)
    async with client(app) as c:
        job, run = await recommend(c, await create_profile(c))
    print(f"error={job['error']['code']} ranking calls={rank.await_count}")
    assert job["status"] == run["status"] == "failed"
    assert job["error"]["code"] == "invalid_llm_ranking"
    assert rank.await_count == 2
    first, retry = (call.args[0] for call in rank.await_args_list)
    assert not first.repair_feedback and "whitelist" in retry.repair_feedback
    assert first.same_track_candidates == retry.same_track_candidates
    assert first.cross_track_candidates == retry.cross_track_candidates
    assert run["same_track"] == run["cross_track"] == []


async def test_5_reopen(course_app, tmp_path: Path):
    app, llm = course_app
    async with client(app) as c:
        pid = await create_profile(c)
        job, original = await recommend(c, pid)
    assert job["status"] == "completed" and original["status"] == "ok"
    app.state.services.database.engine.dispose()
    db = create_database(f"sqlite:///{tmp_path / 'api.db'}")
    try:
        service = RecommendationService(db, llm)
        saved = service.get(original["run_id"]).model_dump(mode="json")
        for label, data in (("Initial", original), ("Reopened", saved)):
            digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
            print(f"{label} SHA-256 prefix: {digest[:20]}")
        assert saved == original
        request = StartRecommendationRequest(profile_id=pid)
        run = service.create_run(request)
        await service.execute(run.run_id, request, lambda *_: None)
        new = service.get(run.run_id).model_dump(mode="json")
        print(f"New run: {new['run_id'] != saved['run_id']} | Same profile: {new['profile_id'] == pid}")
        assert new["run_id"] != saved["run_id"] and new["profile_id"] == pid
        assert new["status"] == "ok" and llm.calls["rank_candidates"] == 2
        assert all(new[track] == saved[track] and new[track] for track in TRACKS)
    finally:
        db.engine.dispose()
