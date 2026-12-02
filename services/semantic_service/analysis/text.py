"""Нормализация и токенизация текста для анализа (версия `text_norm_v1`, ТЗ §9.2).

Правила закреплены версией, чтобы результаты были воспроизводимы: Unicode NFKC, нижний регистр,
`ё` → `е`, токен = последовательность букв (латиница, кириллица) и цифр. Морфология не учитывается:
«аудит» и «аудита» разные токены. Это ограничение метода, а не покрытие всех форм слова.
"""
import re
import unicodedata

TEXT_NORM_VERSION = "text_norm_v1"
MAX_TEXT_CHARS = 200_000
_TOKEN = re.compile(r"[a-zа-я0-9]+")

STOPWORDS_RU = frozenset(
    "и в во не что он на я с со как а то все она так его но да ты к у же вы за бы по только ее мне было вот от "
    "меня еще нет о из ему теперь когда даже ну вдруг ли если уже или ни быть был него до вас нибудь опять уж "
    "вам ведь там потом себя ничего ей может они тут где есть надо ней для мы тебя их чем была сам чтоб без "
    "будто чего раз тоже себе под будет ж тогда кто этот того потому этого какой совсем ним здесь этом один "
    "почти мой тем чтобы нее сейчас были куда зачем всех можно при наконец два об другой хоть после над больше "
    "тот через эти нас про всего них какая много разве три эту моя впрочем свою этой перед иногда лучше чуть "
    "том нельзя такой им более всегда конечно всю между".split()
)
STOPWORDS_EN = frozenset(
    "a an and are as at be but by for from has have he her his i if in into is it its of on or our she so that "
    "the their them then there these they this to us was we were what when where which who will with you your "
    "not no do does did can could should would may might than too very also more most other some such".split()
)
STOPWORDS = STOPWORDS_RU | STOPWORDS_EN


def normalize(text: str | None) -> str:
    """Строка в нормальной форме `text_norm_v1`; текст длиннее предела обрезается до обработки."""
    if not isinstance(text, str):
        return ""
    cleaned = unicodedata.normalize("NFKC", text[:MAX_TEXT_CHARS]).lower()
    return cleaned.replace("ё", "е")


def tokens(text: str | None) -> list[str]:
    return _TOKEN.findall(normalize(text))
