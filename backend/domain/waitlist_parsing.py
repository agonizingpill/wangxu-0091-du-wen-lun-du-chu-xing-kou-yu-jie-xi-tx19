"""Parse 候补原话 into one atomic group's route and resource needs.

The intake keeps the raw utterance; this module only turns it into structured
``(departure, arrival, people, bicycles, cars)``.  Dock recognition reuses the
approved alias dictionary and the same direction-slot logic as the inquiry
flow, so colloquial names and ambiguity behave identically.
"""

from dataclasses import dataclass, field
import re
from datetime import date

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain.alias_catalog import read_dictionary
from domain.understanding import dock_slots
from domain.text_normalization import normalize

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_NUM = r"(?:[0-9]{1,3}|[零〇一二两三四五六七八九十]{1,4})"

# 三个人 / 3人 / 两位乘客 / 一家四口 / 三位
_PEOPLE_RE = re.compile(
    rf"({_NUM})\s*(?:个|位|名|口)?\s*(?:人|旅客|乘客|游客)"
    rf"|(?:一家|全家|一家子|共)?\s*({_NUM})\s*口(?:人)?"
    rf"|({_NUM})\s*(?:位|名)(?!\s*辆)"
)

_BIKE_WORDS = ("电动自行车", "自行车", "脚踏车", "电瓶车", "电动车", "单车")
_CAR_WORDS = ("小汽车", "小轿车", "私家车", "汽车", "轿车", "小车", "机动车", "车")
_VEHICLE_WORDS = tuple(sorted(set(_BIKE_WORDS + _CAR_WORDS), key=lambda w: (-len(w), w)))
_VEHICLE_RE = re.compile("|".join(re.escape(word) for word in _VEHICLE_WORDS))
_BIKE_SET = set(_BIKE_WORDS)
_PREFIX_COUNT_RE = re.compile(rf"({_NUM})\s*辆?\s*$")
_SUFFIX_COUNT_RE = re.compile(rf"^\s*辆?\s*({_NUM})")
# 否定短语：不带车 / 不骑车 / 没有自行车 / 无汽车 …
_NEGATION_RE = re.compile(r"(?:没有|没|不|无|未|别|勿)(?:带|骑|开|要|有|乘|用)?\s*$")


def _is_negated(text: str, start: int) -> bool:
    window = text[max(0, start - 4):start]
    return bool(_NEGATION_RE.search(window))


def chinese_number(token: str) -> int | None:
    """Convert a small Arabic/Chinese numeral (0–999) to int."""
    token = token.strip()
    if not token:
        return None
    if token.isascii() and token.isdigit():
        return int(token)
    if token in _CN_DIGITS:
        return _CN_DIGITS[token]
    total = 0
    if "百" in token:
        left, rest = token.split("百", 1)
        hundreds = _CN_DIGITS.get(left, 1) if left else 1
        total += hundreds * 100
        token = rest
        if token.startswith("零"):
            token = token[1:]
    if "十" in token:
        left, right = token.split("十", 1)
        tens = _CN_DIGITS.get(left, 1) if left else 1
        total += tens * 10
        if right:
            total += _CN_DIGITS.get(right, 0)
        return total
    if token:
        return _CN_DIGITS.get(token)
    return total or None


@dataclass
class GroupNeeds:
    people: int = 1
    bicycles: int = 0
    cars: int = 0
    notes: list[str] = field(default_factory=list)
    vehicle_mentions: list[dict] = field(default_factory=list)


def _nearby_count(text: str, start: int, end: int) -> int:
    before = text[max(0, start - 10):start]
    prefix = _PREFIX_COUNT_RE.search(before)
    if prefix:
        value = chinese_number(prefix.group(1))
        if value is not None:
            return value
    after = text[end:end + 8]
    suffix = _SUFFIX_COUNT_RE.match(after)
    if suffix:
        value = chinese_number(suffix.group(1))
        if value is not None:
            return value
    return 1


def extract_needs(utterance: str) -> GroupNeeds:
    """Extract group size and per-type vehicle counts from normalized text."""
    text = normalize(utterance)
    needs = GroupNeeds()

    people_counts = []
    for match in _PEOPLE_RE.finditer(text):
        numeral = next((group for group in match.groups() if group), None)
        value = chinese_number(numeral) if numeral else None
        if value:
            people_counts.append(value)
    if people_counts:
        needs.people = min(200, sum(people_counts))

    for match in _VEHICLE_RE.finditer(text):
        surface = match.group(0)
        kind = "bicycle" if surface in _BIKE_SET else "car"
        if _is_negated(text, match.start()):
            needs.vehicle_mentions.append(
                {"surface": surface, "kind": kind, "count": 0, "negated": True})
            continue
        count = _nearby_count(text, match.start(), match.end())
        needs.vehicle_mentions.append({"surface": surface, "kind": kind, "count": count})
        if kind == "bicycle":
            needs.bicycles = min(200, needs.bicycles + count)
        else:
            needs.cars = min(200, needs.cars + count)
            if surface == "车":
                needs.notes.append("原话只写了“车”，未说明车型，按汽车车位计数")
    return needs


def resolve_route(conn, utterance: str, context_scope: str | None,
                   departure: str | None, arrival: str | None) -> tuple[str, str, dict]:
    """Resolve the unique origin/destination dock codes for a waitlist group."""
    dictionary = read_dictionary(conn, context_scope)
    slots = dock_slots(normalize(utterance), dictionary)
    resolved: dict[str, str] = {}
    for role, override, label in (
        ("departure", departure, "出发"),
        ("arrival", arrival, "到达"),
    ):
        candidates = slots[role]
        if override:
            exists = conn.execute(
                "SELECT 1 FROM ferry_docks WHERE code=%s", (override,),
            ).fetchone()
            if exists is None:
                raise DomainError(404, f"{label}码头代码不存在：{override}")
            if candidates and override not in candidates:
                raise DomainError(
                    409,
                    f"补充的{label}码头 {override} 不在原话识别候选 {candidates} 中",
                )
            resolved[role] = override
        elif len(candidates) == 1:
            resolved[role] = candidates[0]
        elif len(candidates) > 1:
            raise DomainError(
                422,
                f"原话中的{label}码头存在多个候选（{', '.join(candidates)}），"
                "请由客服向旅客确认后用 departure/arrival 补全",
            )
        else:
            raise DomainError(
                422,
                f"未识别到{label}码头，请使用已发布的码头俗称或正式名称重新登记",
            )
    if resolved["departure"] == resolved["arrival"]:
        raise DomainError(422, "出发与到达码头相同，请重新登记路线")
    return resolved["departure"], resolved["arrival"], slots


def register_group(
    conn, *, utterance: str, service_day: date | None, context_scope: str | None,
    departure: str | None, arrival: str | None, actor: int,
    people_override: int | None = None, bicycles_override: int | None = None,
    cars_override: int | None = None,
) -> dict:
    utterance = (utterance or "").strip()
    if not 2 <= len(utterance) <= 200:
        raise DomainError(422, "候补原话长度须为 2–200 字")
    origin, destination, slots = resolve_route(conn, utterance, context_scope, departure, arrival)
    needs = extract_needs(utterance)
    people = people_override if people_override is not None else needs.people
    bicycles = bicycles_override if bicycles_override is not None else needs.bicycles
    cars = cars_override if cars_override is not None else needs.cars
    for name, value, low, high in (
        ("人数", people, 1, 200), ("单车数", bicycles, 0, 200), ("汽车数", cars, 0, 200),
    ):
        if not isinstance(value, int) or not low <= value <= high:
            raise DomainError(422, f"{name}须在 {low}–{high} 之间")
    day = service_day or date.today()
    row = conn.execute(
        """INSERT INTO ferry_waitlist_groups
               (utterance,service_day,context_scope,departure_dock,arrival_dock,
                people,bicycles,cars,parse,registered_by)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING id,seq,utterance,service_day,context_scope,departure_dock,arrival_dock,
                     people,bicycles,cars,parse,state,registered_by,confirmed_sailing_code,created_at""",
        (
            utterance, day, context_scope, origin, destination,
            people, bicycles, cars,
            Jsonb({
                "parser": "waitlist-v1",
                "slots": slots,
                "notes": needs.notes,
                "vehicle_mentions": needs.vehicle_mentions,
                "overrides": {
                    "people": people_override, "bicycles": bicycles_override,
                    "cars": cars_override,
                },
            }),
            actor,
        ),
    ).fetchone()
    return dict(row)
