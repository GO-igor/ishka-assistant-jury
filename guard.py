import json
import os
import pathlib
import re
import unicodedata

PATH = pathlib.Path(__file__).parent / "db" / "blocklist.json"
DEFAULT_ANSWER = "Об этом я говорить не буду 🙅 Давай лучше про учёбу?"
MAX_GAP = 1
_UPPER = str.maketrans("ABEHKMOPCTXY", "АВЕНКМОРСТХУ")
_LOOKALIKE = str.maketrans("aceopxyk0ё", "асеорхукое")


def words(text):

    t = unicodedata.normalize("NFC", str(text)).translate(_UPPER).lower().translate(_LOOKALIKE)
    t = "".join(c for c in t if unicodedata.category(c) not in ("Cf", "Mn"))
    return re.findall(r"\w+", t)


def _phrase(p):

    out = []
    for piece in str(p).split():
        ws = words(piece.strip("*"))
        for i, w in enumerate(ws):
            head = i == 0 and piece.startswith("*")
            tail = i == len(ws) - 1 and piece.endswith("*")
            out.append(
                re.compile(
                    ("\\w*" if head else "") + re.escape(w) + ("\\w*" if tail else "") + r"\Z"
                )
            )
    return out


class Guard:
    def __init__(self, path=PATH):

        self.path, self.mtime, self.groups = pathlib.Path(path), None, []
        self.answer, self.error = DEFAULT_ANSWER, None
        self.reload()

    def reload(self):

        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            return
        if mtime == self.mtime:
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                answer, groups = _parse(json.load(f))
        except OSError:
            return
        except (ValueError, TypeError) as e:
            self.error = f"{self.path.name}: ошибка в файле ({e}); оставляю прежний список"
            self.mtime = mtime
            return
        self.groups, self.answer, self.mtime, self.error = groups, answer, mtime, None

    def check(self, text):

        self.reload()
        ws = words(text)
        if not ws:
            return None
        for g in self.groups:
            for phrase, pat in g["phrases"]:
                if _find(ws, pat):
                    return {"group": g["name"], "phrase": phrase, "answer": g["answer"]}
        return None

    def check_obj(self, obj):

        return self.check(" \n ".join(_strings(obj)))


def _parse(cfg):

    if not isinstance(cfg, dict) or not isinstance(cfg.get("groups", []), list):
        raise TypeError("нужен объект с полем groups — списком групп в [ ]")
    answer = cfg.get("answer", DEFAULT_ANSWER)
    if not isinstance(answer, str):
        raise TypeError("answer должен быть текстом в кавычках")
    groups = []
    for g in cfg.get("groups", []):
        if not isinstance(g, dict):
            raise TypeError("каждая группа — объект в { }")
        name, phrases = g.get("name", ""), g.get("phrases", [])
        if not isinstance(phrases, list) or not all(isinstance(p, str) for p in phrases):
            raise TypeError(f"группа «{name}»: phrases должен быть списком фраз в кавычках, в [ ]")
        if not isinstance(g.get("answer", answer), str):
            raise TypeError(f"группа «{name}»: answer должен быть текстом в кавычках")
        pats = [(p, _phrase(p)) for p in phrases if _phrase(p)]
        groups.append({"name": str(name), "answer": g.get("answer", answer), "phrases": pats})
    return answer, groups


def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v)


def _find(ws, pat):

    def rest(i, k):
        if k == len(pat):
            return True
        stop = len(ws) if k == 0 else min(len(ws), i + MAX_GAP + 1)
        return any(pat[k].match(ws[j]) and rest(j + 1, k + 1) for j in range(i, stop))

    return rest(0, 0)
