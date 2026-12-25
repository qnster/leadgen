"""Перевод страниц суперадмина. Шаблоны там написаны по-русски, поэтому переводим готовую страницу: текст между тегами
и подписи (aria-label, title, placeholder). Словарь — profile/i18n_admin.txt: «ru | en | tr», {} — число, имя или вложенная фраза."""
import html
import re
from functools import lru_cache
from pathlib import Path

FILE = Path(__file__).resolve().parent.parent / "profile" / "i18n_admin.txt"
RU = re.compile(r"[А-Яа-яЁё]")
SKIP = re.compile(r"(<(script|style|textarea)\b.*?</\2>)", re.S | re.I)
TAG = re.compile(r'(<(?:"[^"]*"|[^">])*>)')                 # «>» внутри кавычек тег не закрывает
ATTR = re.compile(r'((?:aria-label|title|placeholder|data-ask)=")([^"]*)(")')


@lru_cache
def book() -> tuple[dict, list]:
    exact, patterns = {}, []
    for line in FILE.read_text(encoding="utf-8").splitlines() if FILE.exists() else []:
        cells = [x.strip() for x in line.split(" | ")]
        if len(cells) != 3 or line.startswith("#"):
            continue
        if "{}" in cells[0]:
            patterns.append((re.compile("^" + r"((?:(?!\. ).)+?)".join(re.escape(x) for x in cells[0].split("{}")) + "$", re.S), cells[1], cells[2]))
        else:
            exact[cells[0]] = cells[1:]
    patterns.sort(key=lambda x: -len(x[0].pattern))         # сначала самые точные
    patterns.append((re.compile(r"^([^()]+) \((\d+)\)$"), "{} ({})", "{} ({})"))
    return exact, patterns


def translator(lang: str, base):
    """base — общий словарь менеджеров: i18n.tr с переводами данных из базы."""
    exact, patterns = book()
    i, seen = 0 if lang == "en" else 1, {}

    def one(s: str) -> str:
        if not RU.search(s):
            return s
        if s in exact:
            return exact[s][i]
        done = base(s)
        if done != s:
            return done
        if " · " in s:
            return " · ".join(say(x) for x in s.split(" · "))
        if "), " in s and s.endswith(")"):                  # «цена и доплаты (51), качество, чистота или порча (17)»
            return ", ".join(say(x) for x in re.split(r"(?<=\)), ", s))
        for rx, *out in patterns:
            m = rx.match(s)
            if m:
                return out[i].format(*(say(x) for x in m.groups()))
        return s

    def say(s: str) -> str:
        if s not in seen:
            seen[s] = s                                    # на случай, если фраза вложена сама в себя
            done = one(s)
            icon = re.match(r"[^\w«(]+ ", s)
            if done == s and icon:                          # «📨 Отправлено»
                done = icon[0] + say(s[icon.end():])
            for cut in (". ", ": ", ", "):                  # целиком не нашли: по частям
                if done == s and RU.search(s) and cut in s:
                    bits = s.split(cut)
                    parts = [say(b + "." if cut == ". " and k < len(bits) - 1 else b) for k, b in enumerate(bits)]
                    done = " ".join(parts) if cut == ". " else cut.join(parts)
            seen[s] = done
        return seen[s]
    return say


def page(text: str, lang: str, base) -> str:
    say = translator(lang, base)

    def put(body: str) -> str:
        if not RU.search(body):
            return body
        raw = html.unescape(body)
        core = " ".join(raw.split())
        done = say(core)
        if done == core:
            return body
        return html.escape(raw[:len(raw) - len(raw.lstrip())] + done + raw[len(raw.rstrip()):])

    def plain(x: str) -> str:                               # нечётные куски — теги, чётные — текст между ними
        return "".join(ATTR.sub(lambda m: m[1] + put(m[2]) + m[3], t) if k % 2 else put(t) for k, t in enumerate(TAG.split(x)))
    # куски: обычный, пропускаемый, имя его тега, обычный…
    return "".join(plain(x) if k % 3 == 0 else x if k % 3 == 1 else "" for k, x in enumerate(SKIP.split(text)))
