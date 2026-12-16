import json
import pathlib
import sys

from guard import Guard

PATH = pathlib.Path(__file__).parent / "db" / "university.json"
GUARD = Guard()
_loaded = {"mtime": None, "data": {}, "error": None}


def current():

    try:
        mtime = PATH.stat().st_mtime
        if mtime != _loaded["mtime"]:
            _loaded["mtime"] = mtime
            data = json.loads(PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError('нужен объект { "раздел": {...} } в фигурных скобках')
            _loaded["data"], _loaded["error"] = data, None
    except (OSError, ValueError) as e:
        if str(e) != _loaded["error"]:
            print(
                f"db/university.json не читается ({e}), отвечаю по прошлой версии", file=sys.stderr
            )
            _loaded["error"] = str(e)
    return _loaded["data"]


current()


def empty(v):
    return v is None or (isinstance(v, (str, list)) and not v)


class University:
    university = None

    def get_tpu_info(self, topic):

        db = self.university if self.university is not None else current()
        if not isinstance(topic, str) or topic.startswith("_"):
            return {"error": "unknown_topic", "topics": [k for k in db if not k.startswith("_")]}
        t = db.get(topic)
        t = t if isinstance(t, dict) else {}
        fields = t.get("info") if isinstance(t.get("info"), dict) else {}
        title = t.get("title")
        out = {
            "topic": title
            if isinstance(title, str) and title and not GUARD.check(title)
            else topic,
            "info": {},
        }
        missing = []
        for k, v in fields.items():
            if GUARD.check(k):
                continue
            if empty(v) or GUARD.check_obj(v):
                missing.append(k)
            else:
                out["info"][k] = v
        if missing:
            out["not_filled"] = missing
        ask = t.get("ask")
        if isinstance(ask, str) and ask and not GUARD.check(ask):
            out["ask"] = ask
        return out
