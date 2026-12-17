import datetime as dt
import tpu_schedule
from campus import Campus, ENG_TEACHERS, GUARD, SUBJECTS
from conversation import Rec
from dates import fmt, parse_at, parse_day, remind_time, when
from records import HOMEWORK_EVENING

POST_LIMIT = 10
ANNOUNCE_DAYS = 7


class Reader(Campus):
    def __init__(self, source, now, **profile):
        self.now = now
        self.profile = dict(source.profile, **profile)
        self.live_schedule = source.live_schedule


def homework_due(c, code, name, due):

    if due == "next_class":
        when = c.next_class_of(code) if code else None
        if when is None:
            return {"error": "next_class_not_found", "subject": name}
        return {"due": fmt(when), "no_class_that_day": False}
    try:
        d = parse_day(c.now, due, future=True)
    except (ValueError, OverflowError):
        return {"error": "bad_date"}
    if d < c.now.date():
        return {"error": "due_in_past", "subject": name}
    classes = [l for l in c.lessons_on(d) if l["subject"] == code] if code else []
    for lesson in classes:
        when = c._at(d, lesson["start"])
        if when > c.now:
            return {"due": fmt(when), "no_class_that_day": False}
    return {"due": d.isoformat(), "no_class_that_day": bool(code) and not classes}


def _blocked(p):
    return GUARD.check_obj({k: p.get(k) for k in ("subject", "task", "text")})


def post_text(p, due):

    if p["kind"] == "homework":
        return f"📚 Д/З от старосты по предмету «{p['subject']}»: {p['task']} (к {when(due)})"
    return f"📢 Объявление от старосты: {p['text']}" + (
        f" ({when(p['at'])})" if p.get("at") else ""
    )


class Starosta:
    def _posts(self):

        if self.store is None or not self.profile.get("group"):
            return []
        posts = self.store.posts(
            self.profile["group"], self.profile.get("subgroup"), after=fmt(self.now)
        )
        return [p for p in posts if not _blocked(p)]

    def _post_due(self, p):

        if not p.get("spec") or not p.get("code"):
            return p["due"]
        profile = {"subgroup": p["subgroup"]} if p.get("subgroup") else {}
        reader = Reader(self, dt.datetime.fromisoformat(p["created"]), **profile)
        with tpu_schedule.query() as query:
            before = query.missing
            result = homework_due(reader, p["code"], p["subject"], p["spec"])
            if not self.uses_tpu:
                return result.get("due", p["due"])
            if query.missing != before:
                return p["due"]
            return result.get("due")

    def post_notifications(self, seen, since=None):

        now = fmt(self.now)
        for p in self._posts():
            if p["id"] in seen or p["author_id"] == self.account_id:
                continue
            fire, due = p["created"], None
            if p["kind"] == "homework":
                due = self._post_due(p)
                if not due:
                    continue
                deadline = due if " " in due else due + " 23:59"
                if deadline <= now:
                    continue
                if p.get("remind_at") and p["remind_at"] < deadline:
                    fire = p["remind_at"]
                else:
                    start = dt.datetime.fromisoformat(due)
                    if " " not in due:
                        start = dt.datetime.combine(start.date(), HOMEWORK_EVENING)
                    fire = fmt(start - dt.timedelta(days=1))
                fire = max(fire, p["created"])
            if (since or "") <= fire <= now:
                yield p["id"], post_text(p, due)

    def starosta_news(self):

        out, now = [], fmt(self.now)
        for p in self._posts():
            if p["kind"] == "homework":
                due = self._post_due(p)
                if not due:
                    continue
                if due > now if " " in due else due >= now[:10]:
                    out.append(
                        (
                            {
                                "kind": "homework",
                                "subject": p["subject"],
                                "task": p["task"],
                                "due": due,
                            },
                            due,
                        )
                    )
            else:
                o = {"kind": "announcement", "text": p["text"]} | (
                    {"at": p["at"]} if p.get("at") else {}
                )
                out.append((o, p.get("at") or p["created"]))
        return [o for o, _ in sorted(out, key=lambda x: x[1])]

    def _starosta(self, subgroup=None):

        if self.profile.get("role") != "starosta":
            return {"error": "not_starosta"}
        if self.store is None or self.account_id is None or not self.profile.get("group"):
            return {"error": "not_logged_in"}
        if subgroup is not None and subgroup not in (1, 2, 3):
            return {"error": "bad_subgroup"}
        return None

    def _post(self, kind, data, until, subgroup):
        self.store.add_post(
            self.account_id,
            self.profile["group"],
            kind,
            data,
            until,
            subgroup=subgroup,
            created=fmt(self.now),
        )
        out = {
            "recipients": self.store.members(
                self.profile["group"], subgroup, exclude=self.account_id
            )
        }
        return out | ({"subgroup": subgroup} if subgroup else {})

    def _group_recs(self, kind=None):

        out = []
        for p in self.store.posts(self.profile["group"], after=fmt(self.now), kind=kind):
            if _blocked(p):
                continue
            if self.uses_tpu and p["kind"] == "homework" and p.get("code") and p.get("spec"):
                deadlines = self._audience_deadlines(
                    dt.datetime.fromisoformat(p["created"]),
                    p["subgroup"],
                    p["code"],
                    p["subject"],
                    p["spec"],
                )
                dates = [item["due"] for _, item in deadlines]
                future = [d for d in dates if (d if " " in d else d + " 23:59") > fmt(self.now)]
                if not future:
                    continue
                p = dict(p, due=min(future))
            o = {} if kind else {"kind": p["kind"]}
            keys = ("text", "at") if p["kind"] == "announcement" else ("subject", "task", "due")
            o |= {k: p[k] for k in keys if p.get(k)} | (
                {"subgroup": p["subgroup"]} if p.get("subgroup") else {}
            )
            out.append(
                Rec(
                    p["id"],
                    o,
                    " ".join(str(p.get(k) or "") for k in ("text", "subject", "task")),
                    p.get("code"),
                )
            )
        return out

    def _posts_full(self):

        recs, cap = self._group_recs(), self.limits["posts"]
        if len(recs) >= cap:
            return {
                "error": "limit",
                "limit": cap,
                "items": self.conv.numbered("posts", recs, ask=True),
            }
        return None

    def group_announce(self, text, at=None, subgroup=None):

        err = self._starosta(subgroup)
        if err:
            return err
        if not isinstance(text, str) or not text.strip():
            return {"error": "empty_text"}
        data = {"text": text.strip()}
        if at:
            try:
                when, timed = parse_at(self.now, at)
            except (ValueError, OverflowError):
                return {"error": "bad_date"}
            if when <= self.now:
                return {"error": "date_in_past"}
            data["at"] = fmt(when) if timed else when.date().isoformat()
            until = fmt(when)
        else:
            until = fmt(self.now + dt.timedelta(days=ANNOUNCE_DAYS))
        full = self._posts_full()
        if full:
            return full
        return (
            {"ok": True}
            | data
            | {"until": until}
            | self._post("announcement", data, until, subgroup)
        )

    def _audience_deadlines(self, created, subgroup, code, name, due):
        groups = [subgroup] if subgroup else [1, 2, 3]
        if self.uses_tpu:
            teachers = {None}
            if code == "eng":
                reader = Reader(self, created, subgroup=subgroup, english_teacher=None)
                teachers = {
                    l["teacher"] for l in reader._catalog() if l["subject"] == code and l["teacher"]
                } or {None}
            adaptations = (True,)
        else:
            teachers = ENG_TEACHERS
            adaptations = (False, True)
        results = []
        for s in groups:
            for teacher in teachers:
                for adaptation in adaptations:
                    reader = Reader(
                        self, created, subgroup=s, english_teacher=teacher, adaptation=adaptation
                    )
                    result = homework_due(reader, code, name, due)
                    if "error" not in result:
                        has = self.uses_tpu or not code or reader.next_class_of(code) is not None
                        results.append((has, result))
        return results

    def group_add_homework(self, subject, task, due="next_class", subgroup=None, remind_at=None):
        err = self._starosta(subgroup)
        if err:
            return err
        code = self._subject_code(subject)
        name = SUBJECTS.get(code, {}).get("name", code or subject)
        due = due or "next_class"

        me = (
            self
            if not subgroup or subgroup == self.profile.get("subgroup")
            else Reader(self, self.now, subgroup=subgroup)
        )
        r = homework_due(me, code, name, due)
        if r.get("error") in ("bad_date", "due_in_past"):
            return r
        alls = self._audience_deadlines(self.now, subgroup, code, name, due)
        outs = [x for has, x in alls if has]
        if "error" in r or (not self.uses_tpu and code and me.next_class_of(code) is None):
            if not outs:
                return r
            r = min(outs, key=lambda x: x["due"])
        dues = {x["due"] for x in outs} | {r["due"]}
        until = max(d if " " in d else d + " 23:59" for d in dues | {x["due"] for _, x in alls})
        full = self._posts_full()
        if full:
            return full
        data = {"code": code, "subject": name, "task": task, "due": r["due"], "spec": due}
        out = {"ok": True, "subject": name, "due": r["due"]}
        if remind_at is not None:
            fire, err = remind_time(self.now, at=remind_at)
            if err or fire is None:
                return {"error": err or "bad_time"}
            if fmt(fire) >= min(d if " " in d else d + " 23:59" for d in dues):
                return {"error": "reminder_after_due"}
            data["remind_at"] = out["remind_at"] = fmt(fire)
        sent = self._post("homework", data, until, subgroup)
        if len(dues) > 1:
            out["due_differs"] = True
        elif r["no_class_that_day"]:
            out["no_class_that_day"] = True
        return out | sent

    def group_delete_post(self, kind=None, numbers=None, query=None, all=None):
        err = self._starosta()
        if err:
            return err
        return self.conv.delete(
            "posts",
            self._group_recs(kind),
            numbers,
            query,
            all,
            lambda chosen: self.store.delete_posts(self.profile["group"], [r.id for r in chosen]),
            kind,
        )
