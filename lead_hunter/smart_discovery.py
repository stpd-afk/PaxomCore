"""Explainable local discovery hypotheses, not evidence of intent or demand."""
from dataclasses import dataclass
import re

from .lead_rules import Assessment, Evidence, normalize_text

PLAN_VERSION = "1"
MAX_CATEGORIES = 4
PLAN_LABEL = "Гипотезы по рабочим сценариям бизнеса, не прогноз спроса"


@dataclass(frozen=True)
class Category:
    query: str
    markers: tuple[str, ...]
    scenario: str
    action: str
    points: tuple[int, int, int]

    def to_json(self) -> dict:
        labels = ("Ясный сценарий заявки или записи", "Роль отдельной страницы", "Применимость для локальных компаний")
        return {
            "query": self.query, "score": sum(self.points), "reasons": [self.scenario],
            "evidence": [{"label": label, "points": value} for label, value in zip(labels, self.points)],
        }


# Hypotheses from docs/smart-selection.md; not inferred market statistics.
_CATEGORIES = (
    Category("Изготовление мебели", ("мебель на заказ", "кухни на заказ", "корпусная меб",
             "изготовление меб", "мебельное производств", "мебельная мастерск"),
             "Портфолио, материалы и расчёт по размерам сложно уместить в карточку.",
             "Проверить портфолио и возможность приложить размеры или эскиз к запросу.", (36, 38, 22)),
    Category("Ремонт квартир", ("ремонт квартир", "отделочн", "ремонт под ключ", "дизайн интерьеров"),
             "Примеры ремонта, состав сметы и границы выезда дают понятный сценарий для заявки.",
             "Проверить работы, состав сметы и возможность запросить расчёт по площади.", (35, 37, 22)),
    Category("Окна и монтаж", ("окон", "окна", "оконн", "остеклен", "стеклопакет"),
             "Страница с вариантами остекления и формой замера помогает сравнить услуги.",
             "Проверить, где клиент сравнивает варианты, указывает размеры и заказывает замер.", (35, 35, 22)),
    Category("Автодиагностика", ("диагностик автомобил", "диагностик авто", "автодиагност", "автосервис",
             "ремонт авто", "сто", "ремонт машин"),
             "Для сложных работ полезны список услуг и запись с моделью авто; обычной записи может хватить.",
             "Проверить, можно ли выбрать работу и записаться с указанием автомобиля.", (35, 32, 23)),
    Category("Сервис кондиционеров", ("кондиционер", "климатическ", "сплит систем", "вентиляц"),
             "Виды работ, зона выезда и модель оборудования дают сценарий квалифицированной заявки.",
             "Проверить, где указана зона выезда и можно ли передать модель оборудования.", (33, 33, 22)),
    Category("Клининг", ("клининг", "уборк", "чистка мебел", "химчистка ковр"),
             "Список работ и расчёт по площади могут дополнить стандартную карточку и запись.",
             "Проверить, где клиент задаёт параметры уборки и узнаёт условия выезда.", (32, 33, 22)),
)
_BY_NAME = {category.query: category for category in _CATEGORIES}


def all_categories() -> list[dict]:
    return [category.to_json() for category in sorted(_CATEGORIES, key=lambda item: -sum(item.points))]


def build_plan(selected: list[str] | None = None) -> tuple[Category, ...]:
    if selected is None:
        return tuple(sorted(_CATEGORIES, key=lambda item: -sum(item.points))[:MAX_CATEGORIES])
    if (not isinstance(selected, list) or not 1 <= len(selected) <= MAX_CATEGORIES
            or any(not isinstance(item, str) or item not in _BY_NAME for item in selected)
            or len(set(selected)) != len(selected)):
        raise ValueError(f"Выберите от 1 до {MAX_CATEGORIES} предложенных направлений")
    return tuple(_BY_NAME[item] for item in selected)


def category_for(name: str | None) -> Category | None:
    return _BY_NAME.get(name or "")


@dataclass(frozen=True)
class SmartCandidate:
    reason: str
    next_action: str


def inspect_candidate(e: Evidence, rating: Assessment, category: Category) -> SmartCandidate | None:
    if not rating.verified or not rating.fit.eligible or not rating.score or rating.is_chain:
        return None
    activity = normalize_text(" ".join(filter(None, (e.category, e.description))) or e.company_name)
    if not any(re.search(rf"\b{re.escape(marker)}" + (r"\b" if len(marker) <= 4 else ""), activity) for marker in category.markers):
        return None
    if not ((e.address and re.search(r"\d", e.address)) or e.category or e.description):
        return None
    if rating.site_status == "verified" and not rating.issues:
        return None
    # A card explicitly advertising online booking can already cover a simple
    # appointment. We do not claim the booking works, or extend that inference
    # to complex quote/portfolio needs.
    if (category.query == "Автодиагностика" and not rating.issues
            and any(marker in activity for marker in ("онлайн запись доступна", "онлайн бронирование доступно"))):
        return None
    if rating.issues:
        why = "Есть техническое наблюдение, которое нужно воспроизвести вручную."
    elif rating.site_status == "absent":
        why = "В карточке нет ссылки. Сначала проверить поиск и другие официальные профили."
    else:
        why = "Наличие официального сайта не установлено. Сначала сверить домен с карточкой."
    return SmartCandidate(f"{category.scenario} {why} Если карточка или сайт уже закрывают задачу, не предлагать замену.", category.action)