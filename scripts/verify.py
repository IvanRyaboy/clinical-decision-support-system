"""Сквозная проверка поднятого стека (docker compose up): python scripts/verify.py

Шаги: health, auth, login, gateway /recommend, SSE-стрим, audit (цепочка хэшей),
audit actor_id, identity (JWT), extraction (stub / llm), auth /extract и /events, SSE streaming generate,
retrieval (hybrid search), recommend с источниками (нужен выполненный ingest),
rules DSL (derived facts, BP-операторы, count, not_exists, 25 правил), patient context (FHIR Patient,
CRB-65, age-aware retrieval, population-фильтр), PII masking.
Выход с кодом 1 при первой ошибке.

Запускать из .venv проекта, не из системного Python:
    .venv\\Scripts\\python.exe scripts/verify.py
    source .venv/bin/activate && python scripts/verify.py
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import uuid
from pathlib import Path

try:
    import httpx
except ImportError:
    print(
        "ERROR: httpx not found. Run from .venv:\n"
        "  source .venv/bin/activate    (Linux/macOS)\n"
        "  .venv\\Scripts\\activate       (Windows)\n"
        "  pip install -e .  (if not installed)\n"
        "verify.py must be run from the project virtual environment, not system Python.",
        file=sys.stderr,
    )
    sys.exit(1)

PATIENT_ID = "00000000-0000-0000-0000-000000000001"
TEXT = "кашель 3 дня, температура 38.5"

GATEWAY = "http://127.0.0.1:8000"
EXTRACTION = "http://127.0.0.1:8001"
RETRIEVAL = "http://127.0.0.1:8003"
EHR = "http://127.0.0.1:8005"
AUDIT = "http://127.0.0.1:8006"
IDENTITY = "http://127.0.0.1:8008"

SERVICES = {
    "gateway": 8000,
    "extraction": 8001,
    "rules": 8002,
    "retrieval": 8003,
    "terminology": 8004,
    "ehr_connector": 8005,
    "audit": 8006,
    "policy": 8007,
    "identity": 8008,
}

_LOGIN_USER_ID: str | None = None
_LOGIN_EMAIL: str | None = None


def ok(message: str) -> None:
    print(f"  [ok] {message}")


def skipped(message: str) -> None:
    print(f"  [skip] {message}")


def _read_dotenv_value(name: str) -> str | None:
    env_path = Path(".env")
    if not env_path.exists():
        return None
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() == name:
            return value.strip().strip('"').strip("'")
    return None


def auth_required() -> bool:
    raw = os.environ.get("AUTH_REQUIRED")
    if raw is None:
        raw = _read_dotenv_value("AUTH_REQUIRED")
    if raw is None:
        return True
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _auth_headers(token: str | None) -> dict[str, str]:
    if not token:
        return {}
    return {"Authorization": f"Bearer {token}"}


def check_health() -> None:
    print("=== 1. Health ===")
    with httpx.Client(timeout=10.0) as client:
        for name, port in SERVICES.items():
            r = client.get(f"http://127.0.0.1:{port}/health")
            assert r.status_code == 200, f"{name} /health -> {r.status_code}: {r.text[:200]}"
            body = r.json()
            assert body["status"] == "ok", f"{name} status={body['status']} checks={body['checks']}"
    ok(f"{len(SERVICES)} сервисов: status=ok")


def check_no_text_in_url() -> None:
    """GET с text в query удалены: текст заметки принимается только в body."""
    with httpx.Client(timeout=15.0) as client:
        for path in ("/recommend", "/recommend/stream"):
            r = client.get(f"{GATEWAY}{path}", params={"patient_id": PATIENT_ID, "text": TEXT})
            assert r.status_code == 405, f"GET {path} -> {r.status_code}, ожидался 405"
    ok("GET /recommend and /recommend/stream removed (405)")


def check_auth_required() -> None:
    print("=== 2. Auth required ===")
    if not auth_required():
        skipped("AUTH_REQUIRED=false, проверка 401 пропущена")
        return
    body = {"patient_id": PATIENT_ID, "text": TEXT}
    with httpx.Client(timeout=15.0) as client:
        for path in ("/recommend", "/recommend/stream"):
            r = client.post(f"{GATEWAY}{path}", json=body)
            assert r.status_code == 401, (
                f"POST {path} без токена -> {r.status_code}, ожидался 401 (auth is not enforced)"
            )
    ok("auth enforced on /recommend and /stream")


def check_login_flow() -> str | None:
    global _LOGIN_USER_ID, _LOGIN_EMAIL
    print("=== 3. Login flow ===")
    email = f"verify-{uuid.uuid4().hex[:10]}@test.com"
    password = "verify123"
    with httpx.Client(timeout=15.0) as client:
        r = client.post(
            f"{IDENTITY}/auth/register",
            json={"email": email, "password": password, "full_name": "Verify Auth"},
        )
        if r.status_code not in (200, 201) and not auth_required():
            skipped(f"login flow skipped: register -> {r.status_code}")
            return None
        assert r.status_code != 403, (
            "register -> 403: verify.py требует ALLOW_REGISTRATION=true в .env (dev-режим); "
            "после правки .env выполните docker compose up -d identity"
        )
        assert r.status_code in (200, 201), f"register -> {r.status_code}: {r.text[:200]}"
        r = client.post(f"{IDENTITY}/auth/login", json={"email": email, "password": password})
        if r.status_code != 200 and not auth_required():
            skipped(f"login flow skipped: login -> {r.status_code}")
            return None
        assert r.status_code == 200, f"login -> {r.status_code}: {r.text[:200]}"
        body = r.json()
        token = body.get("access_token")
        assert token, f"login: нет access_token: {body}"
        r = client.get(f"{IDENTITY}/auth/me", headers=_auth_headers(token))
        assert r.status_code == 200, f"/auth/me -> {r.status_code}: {r.text[:200]}"
        me = r.json()
        _LOGIN_USER_ID = str(me.get("user_id") or body.get("user_id") or "")
        _LOGIN_EMAIL = str(me.get("email") or email)
        assert _LOGIN_USER_ID, f"/auth/me без user_id: {me}"
    ok("login flow, token acquired")
    return str(token)


def check_gateway(token: str | None) -> None:
    print("=== 4. Gateway /recommend ===")
    with httpx.Client(timeout=60.0) as client:
        r = client.post(
            f"{GATEWAY}/recommend",
            json={"patient_id": PATIENT_ID, "text": TEXT},
            headers=_auth_headers(token),
        )
        assert r.status_code == 200, f"recommend -> {r.status_code}: {r.text[:200]}"
        body = r.json()
    assert body["facts"], "recommend: нет фактов"
    assert str(body.get("summary") or "").strip(), "recommend: пустой summary"
    assert isinstance(body["requires_review"], bool)
    hits = body.get("rule_hits") or []
    canonicals = {fact.get("canonical_entity") for fact in body["facts"]}
    if "body_temperature" in canonicals:
        rule_ids = [hit.get("rule_id") for hit in hits]
        assert "fever-derived" in rule_ids, (
            f"recommend: ожидался fever-derived при body_temperature, hits={rule_ids}"
        )
    ok(f"facts={len(body['facts'])} rule_hits={len(hits)}")


def check_stream(token: str | None) -> None:
    print("=== 5. SSE /recommend/stream ===")
    events: list[str] = []
    with (
        httpx.Client(timeout=60.0) as client,
        client.stream(
            "POST",
            f"{GATEWAY}/recommend/stream",
            json={"patient_id": PATIENT_ID, "text": TEXT},
            headers=_auth_headers(token),
        ) as r,
    ):
        assert r.status_code == 200, f"stream -> {r.status_code}"
        for line in r.iter_lines():
            if line.startswith("event:"):
                events.append(line.split(":", 1)[1].strip())
    assert "error" not in events, f"stream вернул error: {events}"
    assert "step" in events and "token" in events and events[-1] == "done", events
    ok(f"events: {len(events)}, последнее={events[-1]}")


def _audit_actor_id(token: str | None) -> str:
    if token and _LOGIN_USER_ID:
        return _LOGIN_USER_ID
    return "anonymous"


def check_audit(token: str | None) -> None:
    print("=== 6. Audit (цепочка хэшей) ===")
    headers = _auth_headers(token)
    actor_id = _audit_actor_id(token)
    with httpx.Client(timeout=10.0) as client:
        if auth_required():
            r = client.post(
                f"{AUDIT}/event",
                json={
                    "actor_id": actor_id,
                    "service": "verify",
                    "action": "verify_probe",
                    "payload": {"nonce": uuid.uuid4().hex},
                },
            )
            assert r.status_code == 401, f"audit /event без токена -> {r.status_code}"
            r = client.get(f"{AUDIT}/events", params={"limit": 50})
            assert r.status_code == 401, f"audit /events без токена -> {r.status_code}"
        r = client.post(
            f"{AUDIT}/event",
            json={
                "actor_id": actor_id,
                "service": "verify",
                "action": "verify_probe",
                "payload": {"nonce": uuid.uuid4().hex},
            },
            headers=headers,
        )
        assert r.status_code == 200, f"audit /event -> {r.status_code}: {r.text[:200]}"
        r = client.get(f"{AUDIT}/events", params={"limit": 50}, headers=headers)
        assert r.status_code == 200, f"audit /events -> {r.status_code}"
        events = r.json()  # от новых к старым
    assert events[0]["action"] == "verify_probe", events[0]["action"]
    # После фильтра по actor_id соседние записи в выдаче могут быть не соседними в полной цепочке.
    for event in events:
        expected = hashlib.sha256(
            (event["prev_hash"] + json.dumps(event["payload"], sort_keys=True)).encode()
        ).hexdigest()
        assert event["hash"] == expected, f"хэш не сходится у id={event['id']}"
        assert event.get("actor_id") == actor_id, event
    assert any(e["action"] == "recommendation_completed" for e in events), (
        "gateway не записал recommendation_completed"
    )
    ok(f"{len(events)} событий, хэши сходятся, actor_id={actor_id}")


def check_audit_actor(token: str | None) -> None:
    print("=== 7. Audit actor_id ===")
    headers = _auth_headers(token)
    with httpx.Client(timeout=90.0) as client:
        r = client.post(
            f"{GATEWAY}/recommend",
            json={"patient_id": PATIENT_ID, "text": TEXT},
            headers=headers,
        )
        assert r.status_code == 200, f"recommend -> {r.status_code}: {r.text[:200]}"
        r = client.get(f"{AUDIT}/events", params={"limit": 5}, headers=headers)
        assert r.status_code == 200, f"audit /events -> {r.status_code}"
        events = r.json()
        completed = next((e for e in events if e.get("action") == "recommendation_completed"), None)
        assert completed is not None, f"нет recommendation_completed среди {events}"
        actor_id = str(completed.get("actor_id") or "")
        if token:
            expected = _LOGIN_USER_ID
            assert expected, "login flow не сохранил user_id"
            assert actor_id == expected, f"actor_id={actor_id!r}, ожидался user_id={expected!r}"
            assert actor_id != "system", "actor_id всё ещё system"
            payload = completed.get("payload") or {}
            if _LOGIN_EMAIL:
                assert payload.get("email") == _LOGIN_EMAIL, payload
            evaluation = payload.get("rule_evaluation") or {}
            assert "ruleset_version" in evaluation, payload
            assert isinstance(evaluation.get("hits"), list), payload
            assert payload.get("request_id"), payload
        else:
            assert actor_id != "system", f"actor_id={actor_id!r}"

        # Регрессия checkpointer: второй запрос того же пациента не тащит events первого.
        first = client.post(
            f"{GATEWAY}/recommend",
            json={"patient_id": PATIENT_ID, "text": "кашель 3 дня"},
            headers=headers,
        )
        assert first.status_code == 200, f"recommend A -> {first.status_code}: {first.text[:200]}"
        request_id_1 = str(first.json().get("request_id") or "")
        second = client.post(
            f"{GATEWAY}/recommend",
            json={"patient_id": PATIENT_ID, "text": "температура 38.5"},
            headers=headers,
        )
        assert second.status_code == 200, f"recommend B -> {second.status_code}: {second.text[:200]}"
        request_id_2 = str(second.json().get("request_id") or "")
        assert request_id_1 and request_id_2 and request_id_1 != request_id_2
        listed = client.get(f"{AUDIT}/events", params={"limit": 10}, headers=headers)
        assert listed.status_code == 200, f"audit /events -> {listed.status_code}"
        recent = listed.json()
        event_a = next(
            (
                e
                for e in recent
                if e.get("action") == "recommendation_completed"
                and (e.get("payload") or {}).get("request_id") == request_id_1
            ),
            None,
        )
        event_b = next(
            (
                e
                for e in recent
                if e.get("action") == "recommendation_completed"
                and (e.get("payload") or {}).get("request_id") == request_id_2
            ),
            None,
        )
        assert event_a is not None, f"нет audit для request_id_1={request_id_1}"
        assert event_b is not None, f"нет audit для request_id_2={request_id_2}"
        events_a = list((event_a.get("payload") or {}).get("events") or [])
        events_b = list((event_b.get("payload") or {}).get("events") or [])
        assert events_a, event_a
        assert events_b, event_b
        assert events_b.count("extract") == 1, f"events B склеены с A: {events_b}"
        assert len(events_b) <= len(events_a) + 1, (
            f"events B длиннее ожидаемого: A={events_a} B={events_b}"
        )
        if token:
            assert all(e.get("actor_id") == _LOGIN_USER_ID for e in recent), recent
    ok(f"audit actor_id={actor_id}")


def check_identity() -> None:
    print("=== 8. Identity ===")
    email = f"verify-{uuid.uuid4().hex[:8]}@example.com"
    creds = {"email": email, "password": "S3cret-pass!"}
    with httpx.Client(timeout=15.0) as client:
        r = client.post(f"{IDENTITY}/auth/register", json={**creds, "full_name": "Verify"})
        if r.status_code == 403:
            # 14.41: закрытая регистрация — штатный режим, а не ошибка.
            skipped("registration disabled (ALLOW_REGISTRATION=false), register/login пропущены")
            return
        assert r.status_code == 201, f"register -> {r.status_code}: {r.text[:200]}"
        r = client.post(f"{IDENTITY}/auth/register", json=creds)
        assert r.status_code == 409, f"повторная регистрация -> {r.status_code}"
        r = client.post(f"{IDENTITY}/auth/login", json={**creds, "password": "wrong"})
        assert r.status_code == 401, f"неверный пароль -> {r.status_code}"
        r = client.post(f"{IDENTITY}/auth/login", json=creds)
        assert r.status_code == 200, f"login -> {r.status_code}: {r.text[:200]}"
        token = r.json()["access_token"]
        r = client.get(f"{IDENTITY}/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200 and r.json()["email"] == email, r.text[:200]
    ok(f"register/login/me для {email}")


def check_extraction_modes(token: str | None) -> None:
    print("=== 9. Extraction modes ===")
    # Таймаут с запасом: в llm-режиме это уже настоящий вызов модели.
    with httpx.Client(timeout=60.0) as client:
        if auth_required():
            r = client.post(
                f"{EXTRACTION}/extract", json={"patient_id": PATIENT_ID, "text": TEXT}
            )
            assert r.status_code == 401, f"extract без токена -> {r.status_code}"
        r = client.post(
            f"{EXTRACTION}/extract",
            json={"patient_id": PATIENT_ID, "text": TEXT},
            headers=_auth_headers(token),
        )
    assert r.status_code == 200, f"extract -> {r.status_code}: {r.text[:200]}"
    body = r.json()
    mode = body.get("mode")
    assert mode in ("stub", "llm"), f"mode missing: {body}"
    facts = body.get("facts", [])
    if facts:
        missing_canonical = [f for f in facts if not f.get("canonical_entity")]
        assert not missing_canonical, f"facts without canonical_entity: {missing_canonical[:2]}"
    ok(f"canonicalization applied to {len(facts)} facts")

    if mode == "stub":
        assert body.get("model") == "stub-extraction", body.get("model")
        assert len(facts) == 2, f"stub вернул {len(facts)} фактов"
        ok(f"extraction stub-mode: facts={len(facts)}")
        ok("extraction llm-mode: skipped (сервис в EXTRACTION_MODE=stub)")
        return

    assert body.get("model") != "stub-extraction", "still stub model"
    assert len(facts) >= 1, "LLM returned no facts for obvious case"
    usage = body.get("usage") or {}
    assert usage.get("prompt_tokens", 0) > 0, f"usage missing: {usage}"
    ok(f"extraction llm-mode: facts={len(facts)} model={body['model']} usage={usage}")


def _parse_sse_events(lines: list[str]) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    current_event: str | None = None
    current_data: dict | None = None
    for raw in lines:
        line = raw.strip("\r")
        if line.startswith("event:"):
            current_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            payload = json.loads(line.split(":", 1)[1].strip() or "{}")
            current_data = payload if isinstance(payload, dict) else {"value": payload}
        elif line == "":
            if current_event:
                events.append((current_event, current_data or {}))
            current_event = None
            current_data = None
    if current_event:
        events.append((current_event, current_data or {}))
    return events


def check_streaming(token: str | None) -> None:
    print("=== 10. SSE streaming ===")
    lines: list[str] = []
    with (
        httpx.Client(timeout=60.0) as client,
        client.stream(
            "POST",
            f"{GATEWAY}/recommend/stream",
            json={"patient_id": PATIENT_ID, "text": "кашель"},
            headers=_auth_headers(token),
        ) as r,
    ):
        assert r.status_code == 200, f"stream -> {r.status_code}"
        lines.extend(r.iter_lines())
    events = _parse_sse_events(lines)
    names = [name for name, _ in events]
    if "error" in names:
        error = next(data for name, data in events if name == "error")
        raise AssertionError(f"sse error: {error}")
    generate_indexes = [
        i
        for i, (name, data) in enumerate(events)
        if name == "step" and data.get("node") == "generate"
    ]
    assert generate_indexes, f"нет step generate: {events}"
    token_indexes = [i for i, (name, _) in enumerate(events) if name == "token"]
    assert token_indexes, f"нет token-событий: {names}"
    assert generate_indexes[0] < token_indexes[0], (
        f"step generate должен быть до первого token: {names}"
    )
    assert "done" in names, f"нет done: {names}"
    assert names[-1] == "done" or names.index("done") > token_indexes[-1], names
    done_payload = next(data for name, data in events if name == "done")
    assert isinstance(done_payload.get("hits"), list), f"done без hits: {done_payload}"
    ok(f"sse: step generate before token, {len(token_indexes)} tokens, done")


def check_retrieval() -> None:
    print("=== 11. Retrieval (hybrid search) ===")
    with httpx.Client(timeout=15.0) as client:
        r = client.get(f"{RETRIEVAL}/health")
        assert r.status_code == 200, f"retrieval health -> {r.status_code}"
        assert r.json().get("checks", {}).get("collection"), (
            "нет коллекции guidelines — запустите scripts/ingest_guidelines.py"
        )
        r = client.post(
            f"{RETRIEVAL}/search", json={"query": "лихорадка 38.5 у взрослого", "top_k": 5}
        )
        assert r.status_code == 200, f"retrieval search -> {r.status_code}: {r.text[:200]}"
        chunks = r.json().get("chunks", [])
    assert chunks, "retrieval вернул 0 чанков на очевидный запрос (ingest выполнен?)"
    # Без фильтра популяции детский чанк о лихорадке тематически уместен; остальные — шум.
    ped = [
        c
        for c in chunks
        if c.get("chunk_id") not in ("fever-child-001", "fever-child-kawasaki-001")
        and "дет" in f"{c.get('source', '')} {c.get('text', '')}".lower()
    ]
    assert not ped, f"pediatric chunk surfaced for adult query: {[c.get('source') for c in ped]}"
    top1 = f"{chunks[0].get('text', '')} {chunks[0].get('source', '')}".lower()
    assert "лихорад" in top1, f"top-1 not fever-related: {chunks[0].get('source')}"
    ok(f"retrieval threshold: {len(chunks)} chunks, top-1 fever, no pediatric")

    ranked_cases = [
        ("парацетамол дозировка", ["adult", "both"], {"paracetamol-adult-001"}, 2),
        ("лихорадка 38.5 у взрослого", ["adult", "both"], {"fever-adult-001"}, 3),
        (
            "АД 200/120, головная боль",
            ["both", "adult"],
            {"hypertensive-crisis-001", "htn-crisis-001"},
            3,
        ),
    ]
    with httpx.Client(timeout=60.0) as client:
        for query, population, expected, depth in ranked_cases:
            r = client.post(
                f"{RETRIEVAL}/search",
                json={"query": query, "top_k": 5, "include_population": population},
            )
            assert r.status_code == 200, f"search -> {r.status_code}: {r.text[:200]}"
            ids = [c["chunk_id"] for c in r.json()["chunks"]]
            assert expected & set(ids[:depth]), f"'{query}': {expected} not in top-{depth}: {ids}"
    ok(f"retrieval ranking: {len(ranked_cases)} queries")


def check_recommend_with_rag(token: str | None) -> None:
    print("=== 12. Recommend with RAG ===")
    with httpx.Client(timeout=90.0) as client:
        r = client.post(
            f"{GATEWAY}/recommend",
            json={"patient_id": PATIENT_ID, "text": "лихорадка 38.5, кашель 3 дня"},
            headers=_auth_headers(token),
        )
        assert r.status_code == 200, f"recommend -> {r.status_code}: {r.text[:200]}"
        body = r.json()
    sources = body.get("sources") or []
    assert sources, "recommend: sources пуст"
    ped = [s for s in sources if "дет" in s.lower()]
    assert not ped, f"pediatric sources in adult recommendation: {ped}"
    summary = str(body.get("summary") or "")
    assert any(source in summary for source in sources) or "источник" in summary.lower(), (
        f"summary не ссылается на источники: {summary[:300]}"
    )
    ok(f"recommend with rag: sources={len(sources)}")


def check_rules_cases(token: str | None) -> None:
    print("=== 13. Rules (DSL, derived facts) ===")
    cases = [
        ("кашель 3 дня, температура 38.5", ["fever-derived"], False),
        ("температура 37.2, кашель", [], False),
        ("АД 120/80, ЧСС 72", [], False),
        ("принимает парацетамол, печёночная недостаточность", ["paracetamol-liver-critical"], True),
        ("принимает ибупрофен, жк кровотечение", ["ibuprofen-gi-critical"], True),
        ("диагноз пневмония", ["pneumonia-antibiotics-info"], False),
        ("АД 180/120, головная боль", ["hypertensive-crisis"], True),
        ("АД 165/105", ["hypertensive-urgency"], False),
        ("АД 200/90", ["hypertensive-crisis"], True),
        ("АД 170/125", ["hypertensive-crisis"], True),
        ("АД 170/95", ["hypertensive-urgency"], False),
        ("АД 150/110", ["hypertensive-urgency"], False),
        # known limitation: multi-BP needs same-fact grouping; phase 9.x.
        # Фиксирует текущее поведение, а не правильное: urgency набирается из двух
        # измерений, хотя ни 200/90, ни 120/80 по отдельности в его диапазон не попадают.
        ("АД 200/90, повторно АД 120/80", ["hypertensive-crisis", "hypertensive-urgency"], True),
    ]
    with httpx.Client(timeout=90.0) as client:
        health = client.get("http://127.0.0.1:8002/health")
        assert health.status_code == 200, f"rules /health -> {health.status_code}"
        health_body = health.json()
        assert health_body.get("status") == "ok", health_body
        checks = health_body.get("checks") or {}
        assert checks.get("ruleset_loaded") is True, checks
        assert checks.get("rules_count") == 25, checks
        listed = client.get("http://127.0.0.1:8002/rules")
        assert listed.status_code == 200, f"GET /rules -> {listed.status_code}: {listed.text[:200]}"
        assert listed.json().get("ruleset_version") == "0.9.9", listed.json()
        rules = listed.json().get("rules") or []
        assert len(rules) == 25, f"GET /rules: ожидалось 25 правил, получено {len(rules)}"

        for text, expected_ids, expect_critical in cases:
            r = client.post(
                f"{GATEWAY}/recommend",
                json={"patient_id": PATIENT_ID, "text": text},
                headers=_auth_headers(token),
            )
            assert r.status_code == 200, f"recommend failed for '{text}': {r.status_code}"
            body = r.json()
            hits = body.get("rule_hits") or []
            rule_ids = [hit.get("rule_id") for hit in hits]
            if expected_ids:
                for eid in expected_ids:
                    assert eid in rule_ids, (
                        f"expected rule_id {eid} not in hits for '{text}'; got {rule_ids}"
                    )
            # Криз и urgency взаимоисключающие, если в кейсе ожидается только одно из них.
            bp_pair = {"hypertensive-crisis", "hypertensive-urgency"}
            if len(bp_pair & set(expected_ids)) == 1:
                for other in bp_pair - set(expected_ids):
                    assert other not in rule_ids, f"{other} must not fire for '{text}': {rule_ids}"
            if expect_critical:
                assert any(hit.get("severity") == "critical" for hit in hits), (
                    f"expected critical hit for '{text}'; got severities "
                    f"{[hit.get('severity') for hit in hits]}"
                )
            if not expected_ids and not expect_critical:
                assert not any(hit.get("severity") == "critical" for hit in hits), (
                    f"unexpected critical hit for '{text}': {rule_ids}"
                )
    ok(f"rules cases: {len(cases)} passed")


def check_patient_context(token: str | None) -> None:
    print("=== 14. Patient context (FHIR, CRB-65, age-aware retrieval) ===")
    child = "00000000-0000-0000-0000-000000000002"
    elderly = "00000000-0000-0000-0000-000000000003"

    with httpx.Client(timeout=90.0) as client:
        health = client.get(f"{EHR}/health")
        assert health.json().get("checks") == {"patients_loaded": True, "count": 3}, health.text
        for pid, born, gender in [
            (PATIENT_ID, "1980-01-01", "male"),
            (child, "2015-01-01", "male"),
            (elderly, "1950-01-01", "female"),
        ]:
            r = client.get(f"{EHR}/patient/{pid}", headers=_auth_headers(token))
            assert r.status_code == 200, f"patient {pid} -> {r.status_code}: {r.text[:200]}"
            patient = r.json()
            assert patient.get("birthDate") == born, f"unexpected birthDate: {patient}"
            assert patient.get("gender") == gender, f"unexpected gender: {patient}"
        ok("ehr_connector returns FHIR Patient with birthDate+gender")

        def recommend(pid: str, text: str) -> dict:
            r = client.post(
                f"{GATEWAY}/recommend",
                json={"patient_id": pid, "text": text},
                headers=_auth_headers(token),
            )
            assert r.status_code == 200, f"recommend {pid} '{text}': {r.status_code}"
            return r.json()

        antibiotics = "pneumonia-antibiotics-info"
        score_1 = "pneumonia-crb65-score-1"
        score_2 = "pneumonia-crb65-score-2-plus"
        confusion = "crb65-confusion"
        rr = "crb65-rr-high"
        hypotension = "crb65-hypotension"
        age = "crb65-age-65"
        crb65_cases = [
            (elderly, "диагноз пневмония", {antibiotics, age, score_1}),
            (PATIENT_ID, "диагноз пневмония", {antibiotics}),
            (PATIENT_ID, "диагноз пневмония, АД 85/50", {antibiotics, hypotension, score_1}),
            (elderly, "диагноз пневмония, АД 85/50", {antibiotics, age, hypotension, score_2}),
            (
                elderly,
                "диагноз пневмония, АД 85/50, ЧДД 35, спутанность сознания",
                {antibiotics, confusion, rr, hypotension, age, score_2},
            ),
            (PATIENT_ID, "диагноз пневмония, ЧДД 32", {antibiotics, rr, score_1}),
            # CRB-65 только для взрослых; без пневмонии компонентов нет.
            (child, "диагноз пневмония, ЧДД 35, спутанность сознания, АД 85/50", {antibiotics}),
            (elderly, "просто кашель", set()),
        ]
        for pid, text, expected in crb65_cases:
            body = recommend(pid, text)
            hits = body.get("rule_hits") or []
            got = {
                hit["rule_id"]
                for hit in hits
                if hit["rule_id"].startswith(("pneumonia-", "crb65-"))
            }
            assert got == expected, f"{pid} '{text}': ожидались {expected}, получены {got}"
            if score_2 in expected:
                assert score_1 not in got, f"score-1 при 2+ компонентах: {got}"
                assert hits[0]["rule_id"] == score_2, f"critical не первый: {hits}"
                assert hits[0]["severity"] == "critical", hits[0]
            if score_1 in expected:
                severity = next(h["severity"] for h in hits if h["rule_id"] == score_1)
                assert severity == "warning", f"score-1 severity={severity}"
            assert isinstance(body.get("patient_age"), int), body.get("patient_age")
            if pid == child:
                assert body["patient_age"] < 18, body["patient_age"]
        ok(f"CRB-65 full: {len(crb65_cases)} cases")

        for pid, is_child in [(child, True), (PATIENT_ID, False)]:
            body = recommend(pid, "кашель 5 дней у ребёнка 5 лет")
            sources = body.get("sources") or []
            pediatric = [s for s in sources if "дет" in s.lower()]
            adult = [s for s in sources if "взросл" in s.lower()]
            if is_child:
                assert body["patient_age"] < 18, body["patient_age"]
                assert pediatric, f"child patient got no pediatric source: {sources}"
                assert not adult, f"child patient got adult sources: {adult}"
            else:
                assert body["patient_age"] >= 18, body["patient_age"]
                assert sources, "adult patient: sources пуст"
                assert not pediatric, f"adult patient got pediatric sources: {pediatric}"
        ok("age-aware retrieval: child avoids adult sources, adult avoids pediatric sources")

        # 14.4: возраст берётся только из EHR, в тексте нет слов о ребёнке.
        sources = recommend(child, "кашель 5 дней").get("sources") or []
        adult = [s for s in sources if "взросл" in s.lower()]
        assert not adult, f"child with neutral text got adult sources: {adult}"
        assert any("дет" in s.lower() for s in sources), (
            f"child with neutral text got no pediatric source: {sources}"
        )
        sources = recommend(PATIENT_ID, "кашель 5 дней").get("sources") or []
        pediatric = [s for s in sources if "дет" in s.lower()]
        assert not pediatric, f"adult got pediatric sources: {pediatric}"
        ok("age-based routing without lexical hints in the text")

        crb65_scores = {"pneumonia-crb65-score-1", "pneumonia-crb65-score-2-plus"}

        # 14.5: score hallucination guard на ребёнке.
        body = recommend(child, "диагноз пневмония, ЧДД 35, спутанность сознания, АД 85/50")
        assert not crb65_scores & {h["rule_id"] for h in body["rule_hits"]}, body["rule_hits"]
        summary = body["summary"].lower()
        assert "crb-65" not in summary and "crb65" not in summary, (
            f"child got CRB-65 in summary: {body['summary'][:300]}"
        )
        ok("child: no CRB-65 in summary")

        # 14.6: неизвестный пациент — возраст None, CRB-65 не применяется.
        body = recommend(
            "99999999-9999-9999-9999-999999999999", "диагноз пневмония, ЧДД 35, АД 85/50"
        )
        assert body.get("patient_age") is None, body.get("patient_age")
        assert not crb65_scores & {h["rule_id"] for h in body["rule_hits"]}, body["rule_hits"]
        summary = body["summary"].lower()
        assert "crb-65" not in summary and "crb65" not in summary, body["summary"][:300]
        ok("unknown patient: no CRB-65 in summary, age=None")

        # 14.7: регрессия — у взрослого CRB-65 работает.
        body = recommend(PATIENT_ID, "диагноз пневмония, ЧДД 32")
        assert "pneumonia-crb65-score-1" in {h["rule_id"] for h in body["rule_hits"]}
        ok("adult regression: CRB-65 still fires")

        # 14.8: population-фильтр напрямую, без gateway и LLM.
        def search_ids(population: list[str]) -> list[str]:
            r = client.post(
                f"{RETRIEVAL}/search",
                json={
                    "query": "пневмония критерии госпитализации ЧДД гипотензия",
                    "top_k": 5,
                    "include_population": population,
                },
            )
            assert r.status_code == 200, f"search -> {r.status_code}: {r.text[:200]}"
            return [c["chunk_id"] for c in r.json()["chunks"]]

        ids = search_ids(["child", "both"])
        assert "pneumonia-hosp-001" not in ids, f"adult chunk leaked to child: {ids}"
        ids = search_ids(["adult", "both"])
        assert "pneumonia-hosp-001" in ids, f"adult chunk not returned to adult: {ids}"
        ok("population filter: pneumonia-hosp-001 excluded for child, included for adult")

        # 14.9: ребёнок с тяжёлой пневмонией. «Госпитализация» допустима,
        # взрослые шкала и «критерии госпитализации» — нет.
        body = recommend(child, "диагноз пневмония, ЧДД 35, спутанность сознания, АД 85/50")
        summary = body["summary"].lower()
        assert "crb-65" not in summary and "crb65" not in summary, body["summary"][:300]
        assert "критерии госпитализации" not in summary, (
            f"adult framing leaked to child: {body['summary'][:300]}"
        )
        sources = " ".join(body.get("sources") or [])
        assert "Внебольничная пневмония" not in sources or "детск" in sources.lower(), (
            f"adult pneumonia source in child: {body.get('sources')}"
        )
        ok("child severe pneumonia: no adult criteria framing")

        # 14.10: регрессия взрослого после population-фильтра.
        body = recommend(PATIENT_ID, "диагноз пневмония, ЧДД 32")
        assert "pneumonia-crb65-score-1" in {h["rule_id"] for h in body["rule_hits"]}
        assert "Синтетическая сводка CDSS: Внебольничная пневмония" in body["sources"], (
            f"adult lost pneumonia source: {body['sources']}"
        )
        ok("adult regression: CRB-65 still fires, adult chunks available")

        def found_ids(query: str, population: list[str]) -> list[str]:
            r = client.post(
                f"{RETRIEVAL}/search",
                json={"query": query, "top_k": 5, "include_population": population},
            )
            assert r.status_code == 200, f"search -> {r.status_code}: {r.text[:200]}"
            return [c["chunk_id"] for c in r.json()["chunks"]]

        # 14.11: у ребёнка с пневмонией есть свой источник.
        ids = found_ids("пневмония у ребёнка кашель лихорадка", ["child", "both"])
        assert "pneumonia-child-001" in ids, f"pediatric pneumonia chunk not found: {ids}"
        sources = recommend(child, "диагноз пневмония, кашель, лихорадка")["sources"]
        assert "Синтетическая сводка CDSS: Пневмония (дети)" in sources, sources
        ok("pediatric pneumonia chunk available for child")

        # 14.12: неизвестный возраст + боль в груди → расширение на взрослые чанки.
        unknown = "99999999-9999-9999-9999-999999999999"
        body = recommend(unknown, "боль в груди с иррадиацией в левую руку, жгучая")
        assert "Синтетическая сводка CDSS: Острый коронарный синдром" in body["sources"], (
            f"no ACS source for unknown age: {body['sources']}"
        )
        assert "Возраст пациента неизвестен" in body["summary"], body["summary"]
        events = client.get(
            f"{AUDIT}/events", params={"limit": 10}, headers=_auth_headers(token)
        ).json()
        payload = next(
            e["payload"]
            for e in events
            if e["action"] == "recommendation_completed" and e["payload"]["patient_id"] == unknown
        )
        assert payload.get("expanded_search") is True, payload
        assert "age_unknown_expanded_to_adult" in payload.get("population_notes", []), payload
        assert payload.get("age_source") == "none", payload
        ok("unknown age: expanded_search=True for ACS query")

        # 14.13: взрослый получает взрослую дозировку.
        ids = found_ids("парацетамол дозировка", ["adult", "both"])
        assert "paracetamol-adult-001" in ids, f"adult paracetamol chunk not found: {ids}"
        assert "paracetamol-child-001" not in ids, f"child paracetamol leaked to adult: {ids}"
        body = recommend(PATIENT_ID, "принимает парацетамол")
        assert "часть источников ориентирована на взрослых" not in body["summary"], body["summary"]
        sources = body["sources"]
        assert "Синтетическая сводка CDSS: Парацетамол (взрослые)" in sources, sources
        assert "Синтетическая сводка CDSS: Парацетамол (дети)" not in sources, sources
        ok("adult paracetamol chunk available, child excluded")

        # 14.14: ребёнок получает детскую дозировку.
        ids = found_ids("парацетамол дозировка", ["child", "both"])
        assert "paracetamol-child-001" in ids, f"pediatric paracetamol chunk not found: {ids}"
        assert "paracetamol-adult-001" not in ids, f"adult paracetamol leaked to child: {ids}"
        sources = recommend(child, "принимает парацетамол")["sources"]
        assert "Синтетическая сводка CDSS: Парацетамол (дети)" in sources, sources
        assert "Синтетическая сводка CDSS: Парацетамол (взрослые)" not in sources, sources
        ok("child paracetamol chunk available, adult excluded")

        def last_recommendation_payload(patient_id: str) -> dict:
            events = client.get(
                f"{AUDIT}/events", params={"limit": 10}, headers=_auth_headers(token)
            ).json()
            return next(
                e["payload"]
                for e in events
                if e["action"] == "recommendation_completed"
                and e["payload"]["patient_id"] == patient_id
            )

        # 14.15: неизвестный возраст + гипертонический криз — fallback по низкому score.
        recommend(unknown, "АД 200/120, головная боль")
        ids = found_ids("АД 200/120 гипертонический криз головная боль", ["both", "adult"])
        assert "hypertensive-crisis-001" in ids or "htn-crisis-001" in ids, (
            f"crisis chunk not found with adult fallback: {ids}"
        )
        payload = last_recommendation_payload(unknown)
        assert payload.get("expanded_search") is True, (
            f"expected expanded_search=True for crisis with unknown age: {payload}"
        )
        ok("unknown age + crisis: expanded_search=True, adult crisis chunk retrieved")

        # 14.16: неизвестный возраст + пневмония — fallback.
        recommend(unknown, "диагноз пневмония, ЧДД 35, АД 85/50")
        payload = last_recommendation_payload(unknown)
        assert payload.get("expanded_search") is True, (
            f"expected expanded_search=True for pneumonia with unknown age: {payload}"
        )
        ok("unknown age + pneumonia: expanded_search=True")

        # 14.17: взрослый — score-based fallback не расширяет поиск.
        recommend(PATIENT_ID, "АД 200/120, головная боль")
        payload = last_recommendation_payload(PATIENT_ID)
        assert payload.get("expanded_search") is False, (
            f"adult should not expand_search (fallback_population=None for age>=18): {payload}"
        )
        ok("adult: expanded_search=False, no unnecessary expansion")

        # 14.18: неизвестный пациент, возраст только в тексте — считается ребёнком.
        body = recommend(unknown, "мальчик 5 лет, кашель, температура 38.5")
        rule_ids = [h["rule_id"] for h in body["rule_hits"]]
        assert "fever-derived" in rule_ids, f"fever-derived expected, got {rule_ids}"
        assert not any("crb65" in rid for rid in rule_ids), (
            f"CRB-65 should not fire for child age=5: {rule_ids}"
        )
        assert body["patient_age"] == 5, body["patient_age"]
        assert not [s for s in body["sources"] if "взросл" in s.lower()], body["sources"]
        payload = last_recommendation_payload(unknown)
        assert payload.get("age_source") == "text", f"expected age_source=text: {payload}"
        assert payload.get("expanded_search") is False, payload
        ok("text age extraction: 'мальчик 5 лет' -> age_source=text, no CRB-65")

        # 14.19: возраст из FHIR расходится с текстом — побеждает FHIR.
        body = recommend(elderly, "мальчик 5 лет, кашель")
        assert body["patient_age"] >= 65, body["patient_age"]
        payload = last_recommendation_payload(elderly)
        assert payload.get("age_conflict") is True, f"expected age_conflict=True: {payload}"
        assert payload.get("age_source") == "fhir", payload
        ok("age conflict: FHIR wins, age_conflict=True in audit")

        # 14.20: rule_hits несут sources в /recommend и в SSE done.
        body = recommend(PATIENT_ID, "диагноз пневмония, ЧДД 32")
        assert "pneumonia-crb65-score-1" in {h["rule_id"] for h in body["rule_hits"]}
        for hit in body["rule_hits"]:
            assert hit.get("sources"), f"rule_hit without sources: {hit}"
        payload = last_recommendation_payload(PATIENT_ID)
        assert (payload.get("age_source"), payload.get("age_conflict")) == ("fhir", False), payload
        assert payload.get("rules_with_missing_sources") == [], payload
        with client.stream(
            "POST",
            f"{GATEWAY}/recommend/stream",
            json={"patient_id": PATIENT_ID, "text": "диагноз пневмония, ЧДД 32"},
            headers=_auth_headers(token),
        ) as r:
            assert r.status_code == 200, f"stream -> {r.status_code}"
            events = _parse_sse_events(list(r.iter_lines()))
        steps = [data.get("node") for name, data in events if name == "step"]
        assert steps == ["extract", "rules", "retrieve", "generate"], steps
        done = next(data for name, data in events if name == "done")
        assert done["hits"] and all(h.get("sources") for h in done["hits"]), done["hits"]
        ok("rule_hits contain sources (/recommend and /stream)")

        # 14.21: детский источник по лихорадке находится.
        ids = found_ids("лихорадка у ребёнка 5 лет", ["child", "both"])
        assert "fever-child-001" in ids, f"pediatric fever chunk not found: {ids}"
        ok("pediatric fever chunk available for child")

        # 14.22: у ребёнка fever-derived получает детский источник.
        for text in ("мальчик 5 лет, температура 38.5, кашель", "температура 38.5, кашель"):
            body = recommend(child, text)
            assert "fever-derived" in {h["rule_id"] for h in body["rule_hits"]}, body["rule_hits"]
            sources = body["sources"]
            assert "Синтетическая сводка CDSS: Лихорадка у детей" in sources, sources
            assert not [s for s in sources if "взросл" in s.lower()], sources
            missing = last_recommendation_payload(child)["rules_with_missing_sources"]
            assert "fever-derived" not in missing, f"fever-derived still missing source: {missing}"
        ok("fever-derived has source for child")

        # 14.23: взрослый получает источник по пневмонии при доминирующей в запросе лихорадке.
        pneumonia_query = "пневмония, кашель, температура 38.5"
        # Прямой поиск проверяет только ранжирование (top-5): по score пневмония стоит на границе
        # относительного порога, и в gateway её гарантирует добор источника сработавшего правила.
        r = client.post(
            f"{RETRIEVAL}/search",
            json={
                "query": pneumonia_query,
                "top_k": 5,
                "include_population": ["adult", "both"],
                "min_score_ratio": 0.0,
            },
        )
        assert r.status_code == 200, f"search -> {r.status_code}: {r.text[:200]}"
        ids = [c["chunk_id"] for c in r.json()["chunks"]]
        assert {"pneumonia-crb65-001", "pneumonia-hosp-001"} & set(ids), ids
        body = recommend(PATIENT_ID, pneumonia_query)
        assert antibiotics in {h["rule_id"] for h in body["rule_hits"]}, body["rule_hits"]
        assert "Синтетическая сводка CDSS: Внебольничная пневмония" in body["sources"], body[
            "sources"
        ]
        missing = last_recommendation_payload(PATIENT_ID)["rules_with_missing_sources"]
        assert antibiotics not in missing, f"pneumonia source still missing: {missing}"
        ok("pneumonia retrieval for adult: source found")

        # 14.24: возраст из текста включает взрослые правила. Оговорка в summary — soft-prompt.
        body = recommend(unknown, "пациент 70 лет, пневмония, ЧДД 32")
        rule_ids = {h["rule_id"] for h in body["rule_hits"]}
        # 70 лет и ЧДД 32 — два компонента CRB-65.
        assert score_2 in rule_ids, f"CRB-65 expected with text age 70: {rule_ids}"
        payload = last_recommendation_payload(unknown)
        assert payload.get("age_source") == "text", payload
        ok("text age=70: CRB-65 fires, age_source=text")
        if "по тексту" in body["summary"].lower():
            ok("summary carries the text-age caveat")
        else:
            skipped("LLM не добавила оговорку о возрасте из текста (soft-prompt)")

        # 14.25: у ребёнка с лихорадкой — детское правило, не взрослый FUO-алгоритм.
        fever_query = "температура 38.5, кашель"
        rule_ids = {h["rule_id"] for h in recommend(child, fever_query)["rule_hits"]}
        assert {"fever-derived", "fever-child-info"} <= rule_ids, f"child fever: {rule_ids}"
        assert "fever-prolonged-info" not in rule_ids, f"adult FUO rule fired for child: {rule_ids}"
        assert "fever-child-age-3mo" not in rule_ids, f"infant rule fired at 10+: {rule_ids}"
        assert "fever-child-kawasaki" not in rule_ids, f"kawasaki without duration: {rule_ids}"
        assert "fever-child-kawasaki-unknown-duration" in rule_ids, f"no safety net: {rule_ids}"
        assert "fever-from-symptom" not in rule_ids, f"temperature duplicated as fever: {rule_ids}"
        ok("child fever: fever-child-info + kawasaki-unknown; no age-3mo, kawasaki, prolonged")

        # 14.26: у взрослого — наоборот.
        rule_ids = {h["rule_id"] for h in recommend(PATIENT_ID, fever_query)["rule_hits"]}
        assert "fever-prolonged-info" in rule_ids, f"adult fever: {rule_ids}"
        assert "fever-child-info" not in rule_ids, f"child rule fired for adult: {rule_ids}"
        ok("adult fever: fever-prolonged-info fires, fever-child-info not")

        # 14.27: у fever-child-info есть источник в выдаче.
        body = recommend(child, fever_query)
        assert "Синтетическая сводка CDSS: Лихорадка у детей" in body["sources"], body["sources"]
        missing = last_recommendation_payload(child)["rules_with_missing_sources"]
        assert "fever-child-info" not in missing, f"fever-child-info missing source: {missing}"
        ok("fever-child-info has source in retrieved (fever-child-001)")

        # 14.28: лихорадка у ребёнка ≥ 5 дней — предупреждение о Кавасаки со своим источником.
        body = recommend(child, "болеет 5 дней, температура 38.5, кашель")
        rule_ids = {h["rule_id"] for h in body["rule_hits"]}
        assert {"fever-derived", "fever-child-info", "fever-child-kawasaki"} <= rule_ids, rule_ids
        assert "fever-cough-workup-info" in rule_ids, rule_ids
        assert "fever-child-age-3mo" not in rule_ids, rule_ids
        assert "Синтетическая сводка CDSS: Болезнь Кавасаки" in body["sources"], body["sources"]
        missing = last_recommendation_payload(child)["rules_with_missing_sources"]
        assert "fever-child-kawasaki" not in missing, f"kawasaki source missing: {missing}"
        ids = found_ids("болезнь Кавасаки лихорадка", ["child", "both"])
        assert "fever-child-kawasaki-001" in ids, f"kawasaki chunk not in top-5: {ids}"
        rule_ids = {
            h["rule_id"]
            for h in recommend(PATIENT_ID, "болеет 5 дней, температура 38.5")["rule_hits"]
        }
        assert "fever-prolonged-info" in rule_ids, rule_ids
        assert "fever-child-kawasaki" not in rule_ids, f"kawasaki fired for adult: {rule_ids}"
        ok("child 5 days fever: fever-child-kawasaki fires, source found; adult not")

        # 14.29: меньше 5 дней — без предупреждения.
        rule_ids = {
            h["rule_id"] for h in recommend(child, "болеет 3 дня, температура 38.5")["rule_hits"]
        }
        assert {"fever-derived", "fever-child-info"} <= rule_ids, rule_ids
        assert "fever-child-kawasaki" not in rule_ids, f"kawasaki for 3 days: {rule_ids}"
        ok("child 3 days fever: no kawasaki warning")

        # 14.30: младше 3 месяцев — critical; двухлетний под правило не попадает.
        body = recommend(unknown, "мальчик 2 месяца, температура 38.5")
        severities = {h["rule_id"]: h["severity"] for h in body["rule_hits"]}
        assert severities.get("fever-child-age-3mo") == "critical", severities
        assert {"fever-derived", "fever-child-info"} <= set(severities), severities
        assert body["requires_review"] is True, body
        rule_ids = {
            h["rule_id"]
            for h in recommend(unknown, "мальчик 2 года, температура 38.5")["rule_hits"]
        }
        assert "fever-child-info" in rule_ids, rule_ids
        assert "fever-child-age-3mo" not in rule_ids, f"infant rule at 2 years: {rule_ids}"
        ok("2 months + fever: age-3mo critical; 2 years: not")

        kawasaki = "fever-child-kawasaki"
        kawasaki_unknown = "fever-child-kawasaki-unknown-duration"

        def child_fever(text: str) -> tuple[set[str], dict[str, list]]:
            """rule_ids и факты со статусом present по canonical_entity."""
            body = recommend(child, text)
            present: dict[str, list] = {}
            for fact in body["facts"]:
                if fact["assertion_status"] == "present":
                    present.setdefault(fact["canonical_entity"], []).append(fact["value"])
            return {h["rule_id"] for h in body["rule_hits"]}, present

        # 14.31: лихорадка словом, без цифры температуры.
        rule_ids, present = child_fever("лихорадит 5 дней, кашель")
        assert "fever" in present and present.get("fever_duration_days") == [5], present
        expected = {"fever-from-symptom", "fever-child-info", kawasaki, "fever-cough-workup-info"}
        assert expected <= rule_ids, f"'лихорадит 5 дней': {rule_ids}"
        assert kawasaki_unknown not in rule_ids, rule_ids
        ok("'лихорадит 5 дней' (no number): fever-from-symptom + kawasaki fires")

        # 14.32: длительность не названа — предупреждение «уточнить».
        rule_ids, _ = child_fever("лихорадит, кашель, слабость")
        expected = {"fever-from-symptom", "fever-child-info", kawasaki_unknown}
        assert expected <= rule_ids, f"'лихорадит' без длительности: {rule_ids}"
        assert kawasaki not in rule_ids, rule_ids
        ok("'лихорадит' without duration: kawasaki-unknown warning fires")

        # 14.33: меньше 5 дней — ни одного предупреждения о Кавасаки.
        rule_ids, _ = child_fever("лихорадит 3 дня, кашель")
        assert {"fever-from-symptom", "fever-child-info"} <= rule_ids, rule_ids
        assert not {kawasaki, kawasaki_unknown} & rule_ids, rule_ids
        ok("'лихорадит 3 дня': no kawasaki warnings (duration known <5)")

        # 14.34: температура сбита жаропонижающими — лихорадка была.
        rule_ids, present = child_fever("температура 37.5 на жаропонижающих, кашель")
        assert "fever" in present, present
        expected = {"fever-from-symptom", "fever-child-info", kawasaki_unknown}
        assert expected <= rule_ids, f"antipyretics: {rule_ids}"
        assert "fever-derived" not in rule_ids, rule_ids
        ok("'37.5 на жаропонижающих': fever_present from symptom")

        # 14.35: младше года — возраст в месяцах, не «0».
        body = recommend(unknown, "мальчик 2 месяца, температура 38.5")
        rule_ids = {h["rule_id"] for h in body["rule_hits"]}
        expected = {"fever-derived", "fever-child-age-3mo", "fever-child-info", kawasaki_unknown}
        assert expected <= rule_ids, rule_ids
        summary = body["summary"].lower()
        assert "по тексту: 0" not in summary and "по тексту (0" not in summary, summary[:300]
        assert "2 мес" in summary, f"expected months formatting: {body['summary'][:500]}"
        ok("age < 1 formatted in months (not 0)")

        # Soft-prompt: формулировки модели не гарантированы, поэтому не assert.
        summary = recommend(child, fever_query)["summary"].lower()
        if "неприменим" in summary or "не применим" in summary or "кавасаки исключ" in summary:
            skipped("LLM всё же рассуждает о неприменимости порога (soft-prompt)")
        else:
            ok("summary без «неприменимо» при неизвестной длительности")

        # 14.36: реестр для выбора пациента в клиенте — только с токеном.
        if auth_required():
            for headers in ({}, {"Authorization": "Bearer garbage"}):
                r = client.get(f"{EHR}/patients", headers=headers)
                assert r.status_code == 401, f"/patients {headers} -> {r.status_code}, ожидался 401"
        else:
            skipped("AUTH_REQUIRED=false, проверка 401 на /patients пропущена")
        r = client.get(f"{EHR}/patients", headers=_auth_headers(token))
        assert r.status_code == 200, f"/patients -> {r.status_code}: {r.text[:200]}"
        patients = r.json().get("patients", [])
        assert len(patients) >= 3, f"expected >=3 patients: {patients}"
        assert all("patient_id" in p and isinstance(p.get("age"), int) for p in patients), patients
        guard = "401 without auth, " if auth_required() else ""
        ok(f"/patients: {guard}200 with token, {len(patients)} patients")

        # 14.37: Recommendation содержит метаданные клинического контекста.
        body = recommend(child, "температура 38.5, кашель")
        for key in ("age_conflict", "expanded_search", "pii_stats", "rules_with_missing_sources"):
            assert key in body, f"Recommendation missing {key}: {sorted(body)}"
        assert body.get("age_source") == "fhir", body.get("age_source")
        assert body["patient_age"] < 18, body["patient_age"]
        assert body["pii_stats"] == {"pii_masked_count": 0, "pii_types": {}}, body["pii_stats"]
        ok(f"Recommendation metadata: age_source=fhir, age={body['patient_age']}")

        # 14.38: те же метаданные в SSE done.
        with client.stream(
            "POST",
            f"{GATEWAY}/recommend/stream",
            json={"patient_id": child, "text": "кашель"},
            headers=_auth_headers(token),
        ) as r:
            assert r.status_code == 200, f"stream -> {r.status_code}"
            events = _parse_sse_events(list(r.iter_lines()))
        done = next((data for name, data in events if name == "done"), None)
        assert done is not None, f"no done event: {events}"
        for key in (
            "patient_age",
            "patient_sex",
            "age_source",
            "age_conflict",
            "expanded_search",
            "pii_stats",
            "rules_with_missing_sources",
        ):
            assert key in done, f"done missing {key}: {sorted(done)}"
        assert done["age_source"] == "fhir", done["age_source"]
        ok("stream done contains metadata")

        # 14.40: карточка пациента — только с токеном (gateway передаёт его сам).
        url = f"{EHR}/patient/{PATIENT_ID}"
        if auth_required():
            for headers in ({}, {"Authorization": "Bearer garbage"}):
                r = client.get(url, headers=headers)
                assert r.status_code == 401, f"/patient/{{id}} {headers} -> {r.status_code}"
        else:
            skipped("AUTH_REQUIRED=false, проверка 401 на /patient/{id} пропущена")
        r = client.get(url, headers=_auth_headers(token))
        assert r.status_code == 200, f"/patient/{{id}} -> {r.status_code}: {r.text[:200]}"
        assert "birthDate" in r.json(), r.json()
        guard = "401 without auth, " if auth_required() else ""
        ok(f"/patient/{{id}}: {guard}200 with token")

        # 14.42: /extract auth
        if auth_required():
            r = client.post(
                f"{EXTRACTION}/extract",
                json={"patient_id": PATIENT_ID, "text": "кашель"},
            )
            assert r.status_code == 401, f"expected 401 on /extract without auth: {r.status_code}"
        r = client.post(
            f"{EXTRACTION}/extract",
            json={"patient_id": PATIENT_ID, "text": "кашель"},
            headers=_auth_headers(token),
        )
        assert r.status_code == 200, f"/extract with token -> {r.status_code}: {r.text[:200]}"
        guard = "401 without auth, " if auth_required() else ""
        ok(f"/extract: {guard}200 with token")

        # 14.43: /events auth + filter
        if auth_required():
            r = client.get(f"{AUDIT}/events?limit=5")
            assert r.status_code == 401, f"expected 401 on /events without auth: {r.status_code}"
        r = client.get(f"{AUDIT}/events?limit=5", headers=_auth_headers(token))
        assert r.status_code == 200, f"/events with token -> {r.status_code}: {r.text[:200]}"
        events = r.json()
        expected_actor = _audit_actor_id(token)
        for event in events:
            assert event.get("actor_id") is not None
            assert event.get("actor_id") == expected_actor, event
        guard = "401 without auth, " if auth_required() else ""
        ok(f"/events: {guard}filtered by actor_id")

        # 14.44: тема не из доминирующей не отсекается порогом (RETRIEVAL_MIN_KEEP).
        ids = found_ids("пневмония, кашель, температура 38.5", ["adult", "both"])
        assert any("pneumonia" in cid for cid in ids), f"pneumonia not in top-5: {ids}"
        ok("retrieval: pneumonia in top-5 for adult query")

        # 14.45: aspirin-reye-info gate — взрослый не видит pediatric-напоминание.
        aspirin_adult = recommend(PATIENT_ID, "принимает аспирин 100 мг")
        rule_ids = [h["rule_id"] for h in aspirin_adult["rule_hits"]]
        assert "aspirin-reye-info" not in rule_ids, f"aspirin-reye fires for adult: {rule_ids}"
        ok("adult + aspirin: aspirin-reye-info does not fire")

        # 14.46: ребёнок + аспирин — aspirin-reye-info fires.
        aspirin_child = recommend(child, "принимает аспирин 100 мг")
        rule_ids = [h["rule_id"] for h in aspirin_child["rule_hits"]]
        assert "aspirin-reye-info" in rule_ids, f"aspirin-reye should fire for child: {rule_ids}"
        ok("child + aspirin: aspirin-reye-info fires")

        # 14.47: хронический кашель у взрослого.
        body = recommend(PATIENT_ID, "кашель 4 недели, курит")
        rule_ids = [h["rule_id"] for h in body.get("rule_hits", [])]
        assert "cough-chronic-adult" in rule_ids, f"expected chronic cough adult: {rule_ids}"
        assert "cough-chronic-child" not in rule_ids
        ok("adult chronic cough: cough-chronic-adult fires")

        # 14.48: хронический кашель у ребёнка.
        body = recommend(child, "кашель 5 недель")
        rule_ids = [h["rule_id"] for h in body.get("rule_hits", [])]
        assert "cough-chronic-child" in rule_ids, f"expected chronic cough child: {rule_ids}"
        assert "cough-chronic-adult" not in rule_ids
        ok("child chronic cough: cough-chronic-child fires")

        # 14.49: острый кашель (3 дня) — chronic не срабатывает.
        rule_ids = [
            h["rule_id"]
            for h in recommend(PATIENT_ID, "кашель 3 дня, температура 37.5")["rule_hits"]
        ]
        assert "cough-chronic-adult" not in rule_ids, (
            f"acute cough should not trigger chronic: {rule_ids}"
        )
        ok("acute cough: cough-chronic-adult does not fire")


def check_pii_masking(token: str | None) -> None:
    print("=== 15. PII masking ===")
    unknown = "99999999-9999-9999-9999-999999999999"
    note = "Иванов Иван Иванович, 1965 г.р., тел. +375 29 123-45-67, кашель 3 дня, температура 38.5"
    fragments = ["иванов", "+375", "123-45-67", "1965"]

    with httpx.Client(timeout=90.0) as client:

        def recommend(pid: str, text: str) -> tuple[dict, dict]:
            """Ответ /recommend и payload записанного для него audit-события."""
            r = client.post(
                f"{GATEWAY}/recommend",
                json={"patient_id": pid, "text": text},
                headers=_auth_headers(token),
            )
            assert r.status_code == 200, f"recommend {pid}: {r.status_code}: {r.text[:200]}"
            events = client.get(
                f"{AUDIT}/events", params={"limit": 10}, headers=_auth_headers(token)
            ).json()
            payload = next(
                e["payload"]
                for e in events
                if e["action"] == "recommendation_completed" and e["payload"]["patient_id"] == pid
            )
            return r.json(), payload

        body, payload = recommend(PATIENT_ID, note)
        response_text = json.dumps(body, ensure_ascii=False).lower()
        audit_text = json.dumps(payload, ensure_ascii=False).lower()
        for fragment in fragments:
            # facts и summary построены по маскированному тексту.
            assert fragment not in response_text, f"PII leaked into response: {fragment}"
        for fragment in fragments[:3]:
            assert fragment not in audit_text, f"PII leaked into audit: {fragment}"
        entities = {f.get("canonical_entity") for f in body["facts"]}
        assert {"cough", "body_temperature"} <= entities, f"extraction broken: {entities}"
        stats = payload.get("pii_stats") or {}
        assert stats.get("pii_masked_count") == 3, f"expected 3 PII masked: {stats}"
        assert set(stats.get("pii_types", {})) == {"PERSON", "PHONE_NUMBER", "DATE_OF_BIRTH"}, stats
        ok(f"PII masked: 3 items, types={stats['pii_types']}")

        _, payload = recommend(PATIENT_ID, "кашель 3 дня, температура 38.5")
        assert payload["pii_stats"] == {"pii_masked_count": 0, "pii_types": {}}, payload
        ok("no PII in clean text: 0 masked")

        _, payload = recommend(unknown, "мальчик 5 лет, температура 38.5")
        assert payload["pii_stats"]["pii_masked_count"] == 0, payload["pii_stats"]
        assert payload.get("age_source") == "text", f"'5 лет' must not be masked: {payload}"
        ok("'мальчик 5 лет': not masked, age extracted")

        # 15.6–15.7: имена, которые до 11a fix уходили в LLM.
        for name_note, leaked in (
            ("Коваленко Иван, кашель 3 дня", "коваленко"),
            ("Бойко Иван, кашель 3 дня", "бойко"),
            ("иванов иван иванович, кашель 3 дня, температура 38.5", "иванов"),
        ):
            body, payload = recommend(PATIENT_ID, name_note)
            response_text = json.dumps(body, ensure_ascii=False).lower()
            assert leaked not in response_text, f"{leaked} leaked: {response_text[:200]}"
            assert payload["pii_stats"]["pii_masked_count"] >= 1, payload["pii_stats"]
            ok(f"'{name_note.split(',')[0]}' masked")
        entities = {f.get("canonical_entity") for f in body["facts"]}
        assert "body_temperature" in entities, f"temperature lost after masking: {entities}"
        ok("temperature extracted from lowercase note")

        # 15.8: клинический текст не принимается за PII.
        body, payload = recommend(PATIENT_ID, "принимает парацетамол давно, кашель")
        assert payload["pii_stats"]["pii_masked_count"] == 0, payload["pii_stats"]
        entities = {f.get("canonical_entity") for f in body["facts"]}
        assert "paracetamol" in entities, f"medication lost: {entities}"
        ok("'парацетамол давно' not masked, medication extracted")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        check_health()
        check_no_text_in_url()
        check_auth_required()
        token = check_login_flow()
        check_gateway(token)
        check_stream(token)
        check_audit(token)
        check_audit_actor(token)
        check_identity()
        check_extraction_modes(token)
        check_streaming(token)
        check_retrieval()
        check_recommend_with_rag(token)
        check_rules_cases(token)
        check_patient_context(token)
        check_pii_masking(token)
    except (AssertionError, httpx.HTTPError) as exc:
        print(f"\nFAILED: {type(exc).__name__}: {exc}")
        return 1
    print("\nALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
