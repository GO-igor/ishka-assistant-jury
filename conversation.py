import json
import re
import unicodedata
from collections import namedtuple

from campus import SUBJECTS, resolve_subject


Rec = namedtuple("Rec", "id show text code")
STOP = {
    "по",
    "в",
    "во",
    "на",
    "с",
    "со",
    "к",
    "ко",
    "и",
    "о",
    "об",
    "про",
    "для",
    "от",
    "до",
    "за",
    "из",
    "у",
    "мою",
    "мой",
    "мое",
    "моё",
    "мои",
    "мне",
    "все",
    "всё",
}


class Conversation:
    def __init__(self, state=None):
        self.lists, self.pending, self.turn = {}, {}, None
        if state:
            self.restore(state)

    def new_turn(self):

        self.turn = (self.turn or 0) + 1

    def state(self):

        return json.loads(
            json.dumps({"lists": self.lists, "pending": self.pending, "turn": self.turn})
        )

    def restore(self, state):
        state = json.loads(json.dumps(state))
        self.lists, self.pending, self.turn = state["lists"], state["pending"], state["turn"]

    def seen(self, entry, previous=False):

        if entry is None:
            return False
        if self.turn is None or entry.get("turn") is None:
            return True
        return entry["turn"] == self.turn - 1 if previous else entry["turn"] < self.turn

    def numbered(self, ns, recs, ask=False, kind=None, part=False, found=False):

        ids = [r.id for r in recs]
        if ids:
            self.lists[ns] = {"ids": ids, "turn": self.turn} | ({"found": True} if found else {})
        if ask:
            self.pending[ns] = {"ids": ids, "turn": self.turn, "kind": kind, "part": part}
        return [{"n": i} | r.show for i, r in enumerate(recs, 1)]

    def delete(self, ns, recs, numbers, query, all_, drop, kind=None):

        all_ = all_ is True or str(all_).strip().lower() in ("true", "1", "yes", "да")
        pending = self.pending.get(ns)

        if all_ or self.turn is None or (pending or {}).get("turn") != self.turn:
            self.pending.pop(ns, None)
        if not self.seen(pending, previous=True):
            pending = None
        stems = _stems(query) if query else []

        marks = [] if stems else re.findall(r"[^\w\s]+", query or "")
        if not recs:
            return {"error": "nothing_to_delete"}
        shown, by_number = self.lists.get(ns), numbers not in (None, "", [])
        live = {r.id: r for r in recs}
        if by_number:
            nums = _nums(numbers)
            if not self.seen(shown):
                return {"choose": True, "items": self.numbered(ns, recs, ask=True, kind=kind)}
            ids = shown["ids"]
            bad = [n for n in nums if not 1 <= n <= len(ids)] if nums else [numbers]
            if bad:
                still = [(i, x) for i, x in enumerate(ids, 1) if x in live]
                if not still:
                    return {
                        "error": "bad_number",
                        "numbers": bad,
                        "items": self.numbered(ns, recs, ask=True, kind=kind),
                    }
                self.pending[ns] = {
                    "ids": [x for _, x in still],
                    "turn": self.turn,
                    "kind": kind,
                    "part": False,
                }
                return {
                    "error": "bad_number",
                    "numbers": bad,
                    "items": [{"n": i} | live[x].show for i, x in still],
                }
            picked = [(n, ids[n - 1]) for n in nums]
        elif stems or marks or all_:
            hits, guessed = recs, False
            if marks:
                hits = [r for r in recs if all(m in r.text for m in marks)]
            elif stems:
                hits = [r for r in recs if _matches(stems, r)]
                code = None if hits else resolve_subject(query)
                if code:
                    hits = [r for r in recs if r.code == code]
                    guessed = True
                elif len(hits) == 1 and not _close(query, hits[0]):
                    guessed = True
            if not hits:
                return {
                    "error": "not_found",
                    "query": query,
                    "items": self.numbered(ns, recs, ask=True, kind=kind),
                }
            ids = [r.id for r in hits]
            if all_:
                part = bool(stems or marks)

                ok = pending and (
                    set(pending["ids"]) == set(ids)
                    if part
                    else not pending["part"] and kind in (None, pending["kind"])
                )
                if not ok:
                    return {
                        "confirm": True,
                        "count": len(hits),
                        "items": self.numbered(
                            ns, hits, ask=True, kind=kind, part=part, found=part
                        ),
                    }
                ids = pending["ids"]
            elif len(hits) > 1 or guessed:
                return {
                    "choose": True,
                    "items": self.numbered(
                        ns, hits, ask=True, kind=kind, found=bool(stems or marks)
                    ),
                }
            picked = [(None, x) for x in ids]
        else:
            return {"choose": True, "items": self.numbered(ns, recs, ask=True, kind=kind)}
        chosen, gone = [], []
        for n, x in picked:
            if x in live and live[x] not in chosen:
                chosen.append(live[x])
            elif x not in live and n is not None:
                gone.append(n)
        if not chosen:
            return {"error": "already_deleted"}
        drop(chosen)
        out = {"ok": True, "deleted": [r.show for r in chosen]} | ({"gone": gone} if gone else {})
        left = set(live) - {r.id for r in chosen}

        if by_number and not shown.get("found"):
            return out | {"left": sum(x in left for x in shown["ids"])}
        return out | {"left": len(left)}


def _words(text):

    return re.findall(
        r"\w+", unicodedata.normalize("NFC", str(text or "")).lower().replace("ё", "е")
    )


def _stem(w):
    if len(w) == 4 and w[-1] in "аеиоуыэюяьй":
        return w[:3]
    return w if len(w) <= 4 else w[: len(w) - (1 if len(w) <= 6 else 2)]


def _stems(query):

    return [w if w.isdigit() else _stem(w) for w in _words(query) if w not in STOP]


def _rec_words(r):

    return _words(r.text), _words(
        " ".join([SUBJECTS[r.code]["name"]] + SUBJECTS[r.code]["aliases"])
        if r.code in SUBJECTS
        else ""
    )


def _matches(stems, r):

    mw, sw = _rec_words(r)
    return all(s in mw if s.isdigit() else any(w.startswith(s) for w in mw + sw) for s in stems)


def _close(query, r):

    mw, sw = _rec_words(r)

    def ok(w):
        s = _stem(w)
        return any(
            x.startswith(s) and len(x) <= len(w) + (1 if len(w) <= 4 else 2) for x in mw + sw
        )

    return all(ok(w) for w in _words(query) if w not in STOP and not w.isdigit())


def _nums(x):

    if isinstance(x, str):
        try:
            v = json.loads(x)
        except ValueError:
            v = None
        if isinstance(v, (list, int)) and not isinstance(v, bool):
            x = v if isinstance(v, list) else [v]
        else:
            t = re.sub(r"^\s*[№#]\s*|\.\s*$", "", x)
            x = (
                re.findall(r"-?\d+", t)
                if re.fullmatch(r"\s*-?\d+(?:(?:\s*[,;и]\s*|\s+)-?\d+)*\s*", t)
                else None
            )
    elif isinstance(x, (int, float)) and not isinstance(x, bool):
        x = [x]
    if not isinstance(x, list) or not x:
        return None
    out = []
    for v in x:
        if isinstance(v, str) and re.fullmatch(r"\s*-?\d{1,9}\s*", v):
            v = int(v.strip())
        if (
            isinstance(v, bool)
            or not isinstance(v, (int, float))
            or (isinstance(v, float) and not v.is_integer())
        ):
            return None
        if int(v) not in out:
            out.append(int(v))
    return out
