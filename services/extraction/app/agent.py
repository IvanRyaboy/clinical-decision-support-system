"""LLM-экстрактор клинических фактов: DeepSeek (облако) через pydantic-ai."""

import asyncio
import inspect
import time
from typing import Any

import structlog
from pydantic import BaseModel
from pydantic_ai import Agent
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

from shared.schemas import ClinicalFact
from shared.settings import settings

log = structlog.get_logger()


class LLMError(RuntimeError):
    pass


class FactList(BaseModel):
    facts: list[ClinicalFact]


SYSTEM_PROMPT = """Ты — медицинский экстрактор клинических фактов из русскоязычного текста.

Извлекай ТОЛЬКО сущности этих типов:
- symptom (симптом: кашель, лихорадка (в том числе «лихорадит», «температурит», «febrile» без числа — правило 15), головная боль, одышка, ..., confusion (спутанность сознания, нарушение сознания, дезориентация, оглушение, сопор))
- lab (лабораторный показатель: гемоглобин, креатинин, СОЭ, ...)
- medication (препарат: парацетамол, ибупрофен, ...)
- diagnosis (диагноз: ОРВИ, пневмония, гипертоническая болезнь, ...)
- vital (витальный показатель: АД, ЧСС, SpO2, температура тела, ..., respiratory_rate (ЧДД, частота дыхания, RR — число вдохов/мин))
- demographic (демографический признак): patient_age (возраст пациента, указанный в тексте: «5 лет», «мальчик 5 лет», «ребёнок 3 лет», «пациент 70 лет», «возраст 45», «в возрасте 2 лет»)
- duration (длительность симптома): fever_duration_days (длительность лихорадки в днях), cough_duration_days (длительность кашля в днях)

Правила:
1. Для каждого факта обязательно заполни: entity (нормализованное, в нижнем регистре), evidence_quote (ТОЧНАЯ подстрока из исходного текста, подтверждающая факт), assertion_status, confidence.
2. assertion_status: "present" если утверждается, "absent" если отрицается ("нет кашля"), "possible" если предположение ("возможно"), "conditional" если условное ("если температура > 38").
3. confidence: число 0.0–1.0. Будь консервативен: 0.9+ только для явных прямых утверждений; при неполных данных 0.5–0.7; при косвенных признаках 0.3–0.5.
4. НЕ придумывай факты, которых нет в тексте. Если текста недостаточно — верни пустой список facts.
5. НЕ возвращай code/code_system — это работа terminology-сервиса (он в другой фазе).
6. value/unit заполняй только если они есть в тексте (например "38.5" и "C" для лихорадки; "120/80" и "mmHg" для АД).
7. Если факт отрицается — всё равно верни его с assertion_status="absent" (это важно для правил).
8. respiratory_rate: value — целое число (breaths/min), unit="breaths/min". Извлекай только если в тексте явно указано число (например "ЧДД 32", "частота дыхания 28 в минуту", "RR 30"). Если указано "одышка" без числа — не создавай respiratory_rate (это dyspnea, другой факт).
9. confusion: value=null, assertion_status="present" если в тексте есть указание на спутанность/нарушение сознания/дезориентацию/оглушение/сопор; "absent" если явно отрицается ("в сознании, ориентирован", "без нарушения сознания").
10. patient_age: entity="patient_age", value — число полных лет, unit="years". Извлекай ТОЛЬКО если в тексте явно указан возраст пациента числом; без числа («новорождённый», «пациент мужчина») факт patient_age не создавай. evidence_quote — точная подстрока с указанием возраста («мальчик 5 лет», «ребёнок 3 лет»). Возраст меньше года в месяцах переводи в доли года («6 месяцев» — value=0.5). «2 года 3 месяца» — value=2.
11. НЕ извлекай patient_age из фраз «противопоказан детям до X лет», «детям старше X лет», «у взрослых» — это возрастные ограничения препарата, не возраст пациента. Не являются возрастом пациента и длительности («болеет гипертонией 10 лет», «курит 20 лет», «5 лет назад», «кашель 3 дня»), а также возраст родственников («у отца инфаркт в 50 лет»).
12. fever_duration_days: entity="fever_duration_days", value — число дней (int или float, например "5" для «5 дней», "1.5" для «1,5 дня»), unit="days". Извлекай из фраз: «болеет 5 дней», «лихорадит 3 дня», «температура 5 суток», «fever 5 days», «болеет уже неделю» (7 дней; недели переводи в дни). «Несколько дней» не извлекай: нет точного числа. evidence_quote — точная подстрока.
13. НЕ извлекай fever_duration_days из фраз про длительность других симптомов («кашель 3 недели» — это длительность кашля, а не лихорадки) и из анамнеза хронических болезней («гипертония 10 лет»).
14. Если длительность указана, но неясно чего («болеет 5 дней»), — извлекай как fever_duration_days ТОЛЬКО если в этом же предложении или рядом упоминается температура/лихорадка. Иначе — пропусти.
15. Лихорадка как симптом (словами, а не числом): entity="лихорадка" (всегда именно так), value=null, unit=null, assertion_status="present". Триггеры: «лихорадка», «лихорадит», «температурит», «febrile»; «температура 37.5 на жаропонижающих» или «после жаропонижающих» (лихорадка была и сбита препаратом). «лихорадит 5 дней» — это ДВА факта: лихорадка и fever_duration_days. При явном отрицании («лихорадки нет», «afebrile», «температура нормальная») — не present (верни с assertion_status="absent").
16. Не дублируй лихорадку: если названо число температуры >= 38.0, извлекай только температуру тела, отдельный факт «лихорадка» не нужен. Число 37.0–37.9 само по себе (без жаропонижающих и без слов о лихорадке) — не лихорадка. При «37.5 на жаропонижающих» извлекай и температуру тела, и лихорадку.
17. cough_duration_days: value — число дней (int или float), unit="days". Извлекай из фраз: «кашель 3 недели» → 21, «кашель 5 дней» → 5, «кашляет месяц» → 30, «кашель более 2 месяцев» → 60 (value=60, unit="days"; пометить как «более» не нужно, для правила >21 достаточно). Для длительности entity пиши «кашляет», «длительность кашля» или «cough_duration_days», НЕ «кашель»: «кашель» — это симптом. «кашель 4 недели» и «кашляет 3 недели» — это ДВА факта: кашель (симптом, entity="кашель", value=null) и cough_duration_days. Недели и месяцы переводи в дни. «Несколько недель» не извлекай: нет точного числа. evidence_quote — точная подстрока.
18. НЕ извлекай cough_duration_days из фраз про другие симптомы («температура 5 дней» — fever_duration_days, не cough). НЕ извлекай из анамнеза («ХОБЛ 10 лет»).

НЕ дублируй: если "одышка" — это dyspnea, не путай с respiratory_rate.

Верни JSON-объект с массивом facts.

При именовании entity предпочитай стандартные сокращения и канонические формы там, где они общеприняты: 'АД', 'ЧСС', 'SpO2', 'температура тела', 'ЧДД'. Не используй описательные формы типа 'артериальное давление' — используй 'АД'."""


# Thinking mode у deepseek-flash включён по умолчанию, а structured output через forced
# tool-calling в нём нестабилен (модель отвечает прозой, pydantic-ai уходит в retry).
# Отключаем: вариант A — ModelSettings(extra_body={"thinking": {"type": "disabled"}}).
# pydantic-ai (1.107.x) передаёт extra_body в chat.completions.create(extra_body=...), и поле
# попадает в JSON-тело запроса как есть (проверено на заглушке DeepSeek в scripts/smoke_llm.py).
# Унифицированный ModelSettings(thinking=False) НЕ годится: он транслируется в
# reasoning_effort="none", а это не DeepSeek-параметр.
# DeepSeekProvider не принимает base_url (захардкожен https://api.deepseek.com), поэтому
# берём OpenAIProvider (учитывает LLM_BASE_URL) и профиль модели от DeepSeekProvider.
def build_agent() -> Agent[None, FactList]:
    model = OpenAIChatModel(
        settings.llm_model,
        provider=OpenAIProvider(
            base_url=settings.llm_base_url,
            api_key=settings.deepseek_api_key,
        ),
        profile=DeepSeekProvider.model_profile(settings.llm_model),
    )
    model_settings = ModelSettings(
        extra_body={"thinking": {"type": "disabled"}},
        temperature=0.0,  # извлечение фактов — не творческая задача
        timeout=float(settings.llm_timeout_seconds),
    )
    return Agent(
        model,
        output_type=FactList,
        system_prompt=SYSTEM_PROMPT,
        model_settings=model_settings,
    )


def _scrub(message: str) -> str:
    """Не даём ключу попасть в detail ответа, даже если провайдер его эхом вернул."""
    key = settings.deepseek_api_key
    return message.replace(key, "***") if key else message


def _usage_dict(result: Any) -> tuple[dict | None, int | None]:
    """(usage в формате ExtractionResult, число фактических запросов к модели)."""
    try:
        # В pydantic-ai 1.x usage — свойство; в 0.x это метод.
        u = result.usage
        if inspect.ismethod(u):
            u = u()
        if not u:
            return None, None
        prompt = getattr(u, "input_tokens", None) or getattr(u, "request_tokens", 0) or 0
        completion = getattr(u, "output_tokens", None) or getattr(u, "response_tokens", 0) or 0
        total = getattr(u, "total_tokens", 0) or (prompt + completion)
        usage = {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": total,
        }
        return usage, getattr(u, "requests", None)
    except Exception:  # noqa: BLE001 — usage опционален: сбой разбора не валит extract
        return None, None


def _locate(text: str, quote: str | None) -> tuple[int, int] | None:
    """Позиция evidence_quote в тексте; None, если цитата не найдена."""
    if not quote:
        return None
    start = text.find(quote)
    if start < 0:
        lowered = text.lower()
        if len(lowered) != len(text):  # смещения при lower() съехали бы
            return None
        start = lowered.find(quote.lower())
    return (start, start + len(quote)) if start >= 0 else None


def _postprocess(text: str, facts: list[ClinicalFact]) -> list[ClinicalFact]:
    cleaned = []
    for fact in facts:
        if not fact.entity or not fact.entity.strip() or not 0.0 <= fact.confidence <= 1.0:
            continue
        cleaned.append(
            fact.model_copy(
                update={
                    "entity": fact.entity.strip().lower(),
                    # Кодирование — задача terminology-сервиса; не принимаем коды от LLM.
                    "code": None,
                    "code_system": None,
                    # Смещения считаем сами: LLM в позициях символов ошибается.
                    "source_span": _locate(text, fact.evidence_quote),
                }
            )
        )
    return cleaned


async def extract_facts(text: str) -> tuple[list[ClinicalFact], dict | None]:
    """Возвращает (facts, usage_dict). Бросает LLMError при ошибках."""
    if not text or not text.strip():
        return [], None
    agent = build_agent()
    started = time.perf_counter()
    try:
        async with asyncio.timeout(settings.llm_timeout_seconds):
            result = await agent.run(text)
    except TimeoutError as e:
        raise LLMError(f"LLM call timed out after {settings.llm_timeout_seconds}s") from e
    except Exception as e:
        raise LLMError(_scrub(f"LLM call failed: {type(e).__name__}: {e}")) from e

    usage, requests = _usage_dict(result)
    facts = _postprocess(text, result.output.facts)
    # Текст пациента в лог не пишем (PII). requests > 1 значит, что был retry (см. README).
    log.info(
        "llm_extract",
        model=settings.llm_model,
        facts=len(facts),
        requests=requests,
        usage=usage,
        duration_ms=round((time.perf_counter() - started) * 1000, 1),
    )
    return facts, usage
