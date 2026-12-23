"""Сквозная проверка поднятого стека (docker compose up): python scripts/verify.py

Шаги: 1 health, 2 gateway /recommend, 3 SSE-стрим, 4 audit (цепочка хэшей),
5 identity (JWT), 6 extraction (stub / llm), 7 SSE streaming generate.
Выход с кодом 1 при первой ошибке.
"""

import hashlib
import json
import sys
import uuid

import httpx

PATIENT_ID = "00000000-0000-0000-0000-000000000001"
TEXT = "кашель 3 дня, температура 38.5"

GATEWAY = "http://127.0.0.1:8000"
EXTRACTION = "http://127.0.0.1:8001"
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


def ok(message: str) -> None:
    print(f"  [ok] {message}")


def check_health() -> None:
    print("=== 1. Health ===")
    with httpx.Client(timeout=10.0) as client:
        for name, port in SERVICES.items():
            r = client.get(f"http://127.0.0.1:{port}/health")
            assert r.status_code == 200, f"{name} /health -> {r.status_code}: {r.text[:200]}"
            body = r.json()
            assert body["status"] == "ok", f"{name} status={body['status']} checks={body['checks']}"
    ok(f"{len(SERVICES)} сервисов: status=ok")


def check_gateway() -> None:
    print("=== 2. Gateway /recommend ===")
    with httpx.Client(timeout=60.0) as client:
        r = client.post(f"{GATEWAY}/recommend", json={"patient_id": PATIENT_ID, "text": TEXT})
        assert r.status_code == 200, f"recommend -> {r.status_code}: {r.text[:200]}"
        body = r.json()
    assert body["facts"], "recommend: нет фактов"
    assert str(body.get("summary") or "").strip(), "recommend: пустой summary"
    assert isinstance(body["requires_review"], bool)
    ok(f"facts={len(body['facts'])} rule_hits={len(body['rule_hits'])}")


def check_stream() -> None:
    print("=== 3. SSE /recommend/stream ===")
    events: list[str] = []
    with httpx.Client(timeout=60.0) as client:
        with client.stream(
            "GET", f"{GATEWAY}/recommend/stream", params={"patient_id": PATIENT_ID, "text": TEXT}
        ) as r:
            assert r.status_code == 200, f"stream -> {r.status_code}"
            for line in r.iter_lines():
                if line.startswith("event:"):
                    events.append(line.split(":", 1)[1].strip())
    assert "error" not in events, f"stream вернул error: {events}"
    assert "step" in events and "token" in events and events[-1] == "done", events
    ok(f"events: {len(events)}, последнее={events[-1]}")


def check_audit() -> None:
    print("=== 4. Audit (цепочка хэшей) ===")
    with httpx.Client(timeout=10.0) as client:
        r = client.post(
            f"{AUDIT}/event",
            json={
                "actor_id": "verify",
                "service": "verify",
                "action": "verify_probe",
                "payload": {"nonce": uuid.uuid4().hex},
            },
        )
        assert r.status_code == 200, f"audit /event -> {r.status_code}: {r.text[:200]}"
        r = client.get(f"{AUDIT}/events", params={"limit": 50})
        assert r.status_code == 200, f"audit /events -> {r.status_code}"
        events = r.json()  # от новых к старым
    assert events[0]["action"] == "verify_probe", events[0]["action"]
    for newer, older in zip(events, events[1:]):
        assert newer["prev_hash"] == older["hash"], f"цепочка разорвана на id={newer['id']}"
    for event in events:
        expected = hashlib.sha256(
            (event["prev_hash"] + json.dumps(event["payload"], sort_keys=True)).encode()
        ).hexdigest()
        assert event["hash"] == expected, f"хэш не сходится у id={event['id']}"
    assert any(e["action"] == "recommendation_completed" for e in events), (
        "gateway не записал recommendation_completed"
    )
    ok(f"цепочка из {len(events)} событий целостна")


def check_identity() -> None:
    print("=== 5. Identity ===")
    email = f"verify-{uuid.uuid4().hex[:8]}@example.com"
    creds = {"email": email, "password": "S3cret-pass!"}
    with httpx.Client(timeout=15.0) as client:
        r = client.post(f"{IDENTITY}/auth/register", json={**creds, "full_name": "Verify"})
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


def check_extraction_modes() -> None:
    print("=== 6. Extraction modes ===")
    # Таймаут с запасом: в llm-режиме это уже настоящий вызов модели.
    with httpx.Client(timeout=60.0) as client:
        r = client.post(f"{EXTRACTION}/extract", json={"patient_id": PATIENT_ID, "text": TEXT})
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


def check_streaming() -> None:
    print("=== 7. SSE streaming ===")
    lines: list[str] = []
    with httpx.Client(timeout=60.0) as client:
        with client.stream(
            "GET",
            f"{GATEWAY}/recommend/stream",
            params={"patient_id": PATIENT_ID, "text": "кашель"},
        ) as r:
            assert r.status_code == 200, f"stream -> {r.status_code}"
            for line in r.iter_lines():
                lines.append(line)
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
    ok(f"sse: step generate before token, {len(token_indexes)} tokens, done")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        check_health()
        check_gateway()
        check_stream()
        check_audit()
        check_identity()
        check_extraction_modes()
        check_streaming()
    except (AssertionError, httpx.HTTPError) as exc:
        print(f"\nFAILED: {type(exc).__name__}: {exc}")
        return 1
    print("\nALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
