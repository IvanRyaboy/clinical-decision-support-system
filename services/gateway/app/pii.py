"""Маскирование PII в заметке врача перед отправкой в облачную LLM (фаза 11a).

Presidio `PatternRecognizer` вызывается напрямую, без `AnalyzerEngine`: тому нужна spaCy-модель,
а регулярным выражениям она не нужна.

Fail-closed: если маскирование упало, поднимается PIIMaskingError и текст никуда не уходит.
Plaintext PII не пишется ни в лог, ни в stats — только счётчики и типы.
"""

import re
from functools import lru_cache
from typing import Any

import structlog
from presidio_analyzer import Pattern, PatternRecognizer, RecognizerResult
from presidio_anonymizer import AnonymizerEngine
from presidio_anonymizer.entities import OperatorConfig

from shared.settings import settings

log = structlog.get_logger()


class PIIMaskingError(RuntimeError):
    """Raised when PII masking fails and fail-closed mode is required."""


_PLACEHOLDERS = {
    "PERSON": "<PERSON>",
    "PHONE_NUMBER": "<PHONE>",
    "EMAIL_ADDRESS": "<EMAIL>",
    "ID": "<ID>",
    "DATE_OF_BIRTH": "<DOB>",
}

# Без IGNORECASE (в Presidio он включён по умолчанию): иначе «принимает парацетамол давно» — ФИО.
_FLAGS = re.MULTILINE | re.DOTALL

# Слова с заглавной, которые не являются именем: роли пациента и начала эпонимов
# («Болезнь Боткина»). Без этого списка теряются пол, возрастная группа и диагнозы.
_NOT_NAME = (
    r"(?!(?:Пациент(?:ка|а|у|ки)?|Больн(?:ой|ая|ого|ую)|Мальчик|Девочка|Мужчина|Женщина|"
    r"Реб[её]нок|Жалобы|Жалуется|Диагноз|Врач|Доктор|Осмотр|Принимает|Болеет|Обратил(?:ся|ась)|"
    r"Болезнь|Синдром|Симптом|Проба|Реакция|Тест|Шкала|Метод|Операция|Гепатит|Витамин)\b)"
)
# Препараты с «фамильным» окончанием: «Пьёт Аспирин» не должно стать ФИО.
_NOT_DRUG = r"(?!(?:Аспирин|Анальгин|Гепарин|Инсулин|Варфарин|Кларитин|Аугментин)[а-яё]*\b)"

# Пробел внутри ФИО — только горизонтальный: имя не склеивается со следующей строкой.
_SP = r"[ \t]+"
_WORD = r"[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?"
_SURNAME = (
    r"[А-ЯЁ][а-яё]+(?:ов|ев|ёв|ин|ын|ова|ева|ёва|ина|ына|ский|цкий|ская|цкая|енко|ук|юк)"
    r"(?:а|у|ым|ой)?"
)
_PATRONYMIC = r"[А-ЯЁ][а-яё]*(?:ович|евич|ич|овн|евн|ичн|инишн)(?:а|у|ем|е|ы|ой)?"
# Окончания, которые есть и у обычных слов («Только», «Сухих»): фамилией считаются лишь рядом
# с именем из списка или после «Имя Отчество».
_SURNAME_WITH_NAME = r"[А-ЯЁ][а-яё]+(?:ко|ич|ых|их)"
# Отчество для записи без заглавных. Только мужское: женские «-овна/-ична» есть у обычных слов
# («неровна», «типична»), поэтому без имени из списка они не считаются.
_PATRONYMIC_ANY_CASE = r"[а-яё]{2,}(?:ович|евич)(?:а|у|ем|е)?"
_INITIALS = r"[А-ЯЁ]\.[ \t]?[А-ЯЁ]\."
# Для порядка «Фамилия Имя» без отчества: по одному окончанию имя не узнать, нужен список.
_FIRST_NAMES = (
    r"(?:Александр|Алексей|Анатолий|Андрей|Антон|Артур|Артём|Артем|Борис|Вадим|Валерий|Василий|"
    r"Виктор|Виталий|Владимир|Владислав|Вячеслав|Геннадий|Георгий|Григорий|Даниил|Денис|Дмитрий|"
    r"Евгений|Егор|Иван|Игорь|Илья|Кирилл|Константин|Леонид|Максим|Матвей|Михаил|Никита|Николай|"
    r"Олег|Павел|Пётр|Петр|Роман|Руслан|Сергей|Станислав|Степан|Тимофей|Фёдор|Федор|Юрий|Ярослав|"
    r"Александра|Алина|Алла|Анастасия|Ангелина|Анна|Валентина|Валерия|Вера|Вероника|Виктория|"
    r"Галина|Дарья|Диана|Евгения|Екатерина|Елена|Елизавета|Жанна|Зинаида|Инна|Ирина|Карина|"
    r"Кристина|Ксения|Лариса|Лидия|Любовь|Людмила|Маргарита|Марина|Мария|Надежда|Наталья|"
    r"Наталия|Нина|Оксана|Ольга|Полина|Раиса|Светлана|София|Софья|Тамара|Татьяна|Ульяна|Юлия|Яна)"
)

_PERSON_PATTERNS = {
    # Иванов Иван Иванович
    "fio_full": rf"\b{_NOT_NAME}{_WORD}{_SP}{_WORD}{_SP}{_PATRONYMIC}\b",
    # иванов иван иванович, ИВАНОВА АННА ПЕТРОВНА
    "fio_full_any_case_known_name": (
        rf"(?i)\b{_NOT_NAME}{_WORD}{_SP}{_FIRST_NAMES}{_SP}{_PATRONYMIC}\b"
    ),
    # иванова ивана ивановича — имя в косвенном падеже или не из списка
    "fio_full_any_case_male": (
        rf"(?i)\b{_NOT_NAME}{_WORD}{_SP}{_WORD}{_SP}{_PATRONYMIC_ANY_CASE}\b"
    ),
    # Иван Иванович Коваленко
    "name_patronymic_surname": (
        rf"\b{_NOT_NAME}{_WORD}{_SP}{_PATRONYMIC}{_SP}(?:{_SURNAME}|{_SURNAME_WITH_NAME})\b"
    ),
    # Иван Иванович
    "name_patronymic": rf"\b{_NOT_NAME}{_WORD}{_SP}{_PATRONYMIC}\b",
    # Иванов И.И.
    "surname_initials": rf"\b{_NOT_NAME}{_WORD}{_SP}{_INITIALS}",
    # И.И. Иванов
    "initials_surname": rf"(?<![\w.]){_INITIALS}[ \t]?{_NOT_NAME}{_WORD}\b",
    # Иван Иванов
    "name_surname": rf"\b{_NOT_NAME}{_WORD}{_SP}{_NOT_DRUG}{_SURNAME}\b",
    # Иванов Иван
    "surname_name": (
        rf"\b{_NOT_NAME}(?:{_SURNAME}|{_SURNAME_WITH_NAME}){_SP}{_FIRST_NAMES}\b"
    ),
    # Иван Бойко
    "name_surname_listed": rf"\b{_FIRST_NAMES}{_SP}{_SURNAME_WITH_NAME}\b",
    # пациент Иванов
    "labelled_surname": (
        r"(?<=\b(?:[Пп]ациент(?:ка)?|[Бб]ольн(?:ой|ая)|ФИО:?|[Фф]амилия:?)[ \t]+)"
        rf"{_NOT_NAME}{_SURNAME}(?:{_SP}{_WORD})?\b"
    ),
}

_PHONE_PATTERNS = {
    "international": r"(?<![\w+])\+\d[\d \-()]{8,17}\d",
    "ru": r"(?<![\d+])[78][ \-]?\(?\d{3}\)?[ \-]?\d{3}[ \-]?\d{2}[ \-]?\d{2}(?!\d)",
    "by": r"(?<![\d+])375[ \-]?\(?\d{2}\)?[ \-]?\d{3}[ \-]?\d{2}[ \-]?\d{2}(?!\d)",
    "by_trunk": (
        r"(?<![\d+])8[ \-]?\(?0(?:17|25|29|33|44)\)?[ \-]?\d{3}[ \-]?\d{2}[ \-]?\d{2}(?!\d)"
    ),
    "by_local": r"(?<![\d+])\(?0?(?:17|25|29|33|44)\)?[ \-]?\d{3}[ \-]\d{2}[ \-]\d{2}(?!\d)",
    "city": r"(?<![\d\-])\d{3}-\d{2}-\d{2}(?![\d\-])",
    "labelled": r"(?i)(?<=\b(?:тел|телефон|моб)\b\.?:?[ \t]*)\+?[\d(][\d \-()]{4,17}\d",
}

_ID_PATTERNS = {
    "snils": r"(?<![\d\-])\d{3}-\d{3}-\d{3}[ \-]?\d{2}(?!\d)",
    "snils_labelled": r"(?i)(?<=\bснилс:?[ \t]*)\d{11}(?!\d)",
    "passport_rf": r"(?<![\d.,])\d{2}[ ]?\d{2}[ ]?\d{6}(?!\d|[.,]\d)",
    # Серии паспорта РБ: латиницей или похожими буквами кириллицы.
    "passport_by": r"(?<!\w)(?:AB|BM|HB|KH|MP|MC|KB|PP|АВ|ВМ|НВ|КН|МР|МС|КВ|РР)[ ]?\d{7}(?!\d)",
    "personal_number_by": r"(?<!\w)\d{7}[A-ZА-Я]\d{3}[A-ZА-Я]{2}\d(?!\w)",
}

_DATE = r"\d{1,2}[./-]\d{1,2}[./-](?:\d{4}|\d{2})"
_YEAR = r"(?:19|20)\d{2}"
_BORN_SUFFIX = r"(?:г\.[ \t]?р\.|г\.р\b|г/р\b|года?[ \t]+рождения)"

_DOB_PATTERNS = {
    "date_born_suffix": rf"(?<![\d.]){_DATE}[ \t]*{_BORN_SUFFIX}",
    "year_born_suffix": rf"(?<![\d.]){_YEAR}[ \t]*{_BORN_SUFFIX}",
    "born_context": (
        r"(?i)(?<![а-яё])(?:родил(?:ся|ась)|дата[ \t]+рождения|д\.[ \t]?р\.|д/р|род\.)"
        rf"[ \t]*(?:[:—–-][ \t]*)?(?:в[ \t]+)?(?:{_DATE}|{_YEAR}(?:[ \t]*(?:году?|года|г\.))?)"
    ),
}

_EMAIL_PATTERNS = {"email": r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b"}

_ENTITY_PATTERNS = {
    "PERSON": (_PERSON_PATTERNS, 0.85),
    "PHONE_NUMBER": (_PHONE_PATTERNS, 0.9),
    "ID": (_ID_PATTERNS, 0.95),
    "DATE_OF_BIRTH": (_DOB_PATTERNS, 0.95),
    "EMAIL_ADDRESS": (_EMAIL_PATTERNS, 1.0),
}


def _build_recognizers() -> list[PatternRecognizer]:
    return [
        PatternRecognizer(
            supported_entity=entity,
            supported_language="ru",
            patterns=[Pattern(name=name, regex=regex, score=score) for name, regex in raw.items()],
            global_regex_flags=_FLAGS,
        )
        for entity, (raw, score) in _ENTITY_PATTERNS.items()
    ]


@lru_cache(maxsize=1)
def _get_engines() -> tuple[list[PatternRecognizer], AnonymizerEngine]:
    return _build_recognizers(), AnonymizerEngine()


def _merge_overlaps(results: list[RecognizerResult]) -> list[RecognizerResult]:
    """Пересекающиеся находки — одна маска на всё объединение: хвост не остаётся открытым.

    Тип берётся у находки с большим score (при равенстве — у более длинной).
    """
    merged: list[RecognizerResult] = []
    best: list[tuple[float, int]] = []
    for item in sorted(results, key=lambda r: (r.start, -r.end)):
        rank = (item.score, item.end - item.start)
        if merged and item.start < merged[-1].end:
            last = merged[-1]
            last.end = max(last.end, item.end)
            if rank > best[-1]:
                last.entity_type, last.score, best[-1] = item.entity_type, item.score, rank
            continue
        merged.append(RecognizerResult(item.entity_type, item.start, item.end, item.score))
        best.append(rank)
    return merged


def mask_pii(text: str) -> tuple[str, dict[str, Any]]:
    """Возвращает (masked_text, {"pii_masked_count": N, "pii_types": {тип: N}}).

    Любая ошибка Presidio — PIIMaskingError: немаскированный текст вызывающему не возвращается.
    В исключении и логе только класс ошибки — сообщение могло бы процитировать текст пациента.
    """
    if not text or not text.strip():
        return text, {"pii_masked_count": 0, "pii_types": {}}
    try:
        recognizers, anonymizer = _get_engines()
        results = _merge_overlaps(
            [
                found
                for recognizer in recognizers
                for found in recognizer.analyze(text, recognizer.supported_entities)
            ]
        )
        if not results:
            return text, {"pii_masked_count": 0, "pii_types": {}}
        anonymized = anonymizer.anonymize(
            text=text,
            analyzer_results=results,
            operators={
                entity: OperatorConfig("replace", {"new_value": placeholder})
                for entity, placeholder in _PLACEHOLDERS.items()
            },
        )
        types: dict[str, int] = {}
        for result in results:
            types[result.entity_type] = types.get(result.entity_type, 0) + 1
        return anonymized.text, {"pii_masked_count": len(results), "pii_types": types}
    except Exception as exc:  # noqa: BLE001 — любой сбой блокирует запрос
        log.warning(
            "pii_masking_failed", error_type=type(exc).__name__, error_category="fail_closed"
        )
        # from None: traceback исходной ошибки не должен попасть в лог вместе с текстом.
        raise PIIMaskingError(f"PII masking failed: {type(exc).__name__}") from None


def mask_for_llm(text: str) -> tuple[str, dict[str, Any]]:
    """mask_pii с учётом settings.pii_masking_enabled. Всё, что уходит в extraction, — отсюда."""
    if not settings.pii_masking_enabled:
        return text, {"pii_masked_count": 0, "pii_types": {}, "disabled": True}
    masked, stats = mask_pii(text)
    log.info(
        "pii_masked",
        pii_masked_count=stats["pii_masked_count"],
        pii_types=stats["pii_types"],
        original_len=len(text),
        masked_len=len(masked),
    )
    return masked, stats
