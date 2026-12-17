import functools
import json
import pathlib
import re

import tpu_schedule
from campus import EVENTS, SESSION, Campus, walk_minutes
from conversation import Conversation
from dates import with_words
from records import LIMITS, Records
from starosta import POST_LIMIT, Starosta
from university import University

SPEC = {
    t["function"]["name"]: t["function"]["parameters"]
    for t in json.loads((pathlib.Path(__file__).parent / "tools.json").read_text(encoding="utf-8"))
}
DELETE_TOOLS = {"delete_items", "group_delete_post"}


class Backend(Campus, Records, Starosta, University):
    def __init__(self, now, profile, store=None, account_id=None, conv=None):

        self.now, self.profile = now, dict(profile or {})
        self.store, self.account_id = store, account_id
        self.conv = conv or Conversation()
        self.events, self.session = EVENTS, SESSION
        self.limits = dict(LIMITS, posts=POST_LIMIT)

    def get_daily_brief(self, day="today"):

        s = self.get_schedule(day)
        if "error" in s:
            return s
        lessons = s["lessons"]
        for a, b in zip(lessons, lessons[1:]):
            if (
                a["time"][:5] != b["time"][:5]
                and a.get("building")
                and b.get("building")
                and a["building"] != b["building"]
            ):
                b["walk_from_prev_minutes"] = walk_minutes(a["building"], b["building"])
        news = self.starosta_news()
        if news:
            s["from_starosta"] = news
        if not self._login():
            active = [r for r in self._recs("reminder") if not r.show.get("no_class")]
            reminders = self.conv.numbered("notes", active)
            if reminders:
                s["reminders"] = reminders
        return s

    def call(self, name, args):

        if name not in SPEC:
            return {"error": "unknown_tool", "name": name}
        if not isinstance(args, dict):
            return {"error": "bad_args"}
        if name not in DELETE_TOOLS:
            self.conv.pending = {}
        kw, err = check_args(SPEC[name], _clean(args))
        return err or getattr(self, name)(**kw)


def _with_words(tool):

    @functools.wraps(tool)
    def run(self, *a, **kw):
        with tpu_schedule.query() as query:
            result = tool(self, *a, **kw)
            query.annotate(result)
            return with_words(result, self.now)

    return run


for _name in SPEC:
    setattr(Backend, _name, _with_words(getattr(Backend, _name)))


def check_args(spec, args):

    props, out = spec.get("properties", {}), {}
    for k, v in args.items():
        p = props.get(k)
        if p is None or v is None:
            continue
        t = p.get("type")
        if t == "integer":
            if isinstance(v, str) and re.fullmatch(r"\s*-?[0-9]{1,9}\s*", v):
                v = int(v.strip())
            elif isinstance(v, float) and v.is_integer() and abs(v) < 1e9:
                v = int(v)
            if isinstance(v, bool) or not isinstance(v, int):
                return None, {"error": "bad_args", "arg": k}
        elif t == "string":
            if isinstance(v, list) and all(
                isinstance(x, (str, int, float)) and not isinstance(x, bool) for x in v
            ):
                v = " ".join(map(str, v))
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                v = str(v)
            if not isinstance(v, str):
                return None, {"error": "bad_args", "arg": k}
        elif t == "boolean" and not isinstance(v, bool):
            v = str(v).strip().lower() in ("true", "1", "yes", "да")
        if "enum" in p and v not in p["enum"]:
            return None, {"error": "bad_value", "arg": k, "allowed": p["enum"]}
        out[k] = v
    missing = [k for k in spec.get("required", []) if k not in out]
    return (None, {"error": "missing_args", "missing": missing}) if missing else (out, None)


def _clean(v):

    if isinstance(v, str):
        return v.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if isinstance(v, list):
        return [_clean(x) for x in v]
    if isinstance(v, dict):
        return {_clean(k): _clean(x) for k, x in v.items()}
    return v
