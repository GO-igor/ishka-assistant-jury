import datetime as dt
import tpu_schedule
from campus import SUBJECTS
from conversation import Rec
from dates import fmt, remind_time


def subject_name(code):
    return SUBJECTS.get(code, {}).get("name", code)


def reminder_line(r):

    if r.get("subject"):
        c = dt.datetime.fromisoformat(r["class_at"])
        what = f"Д/З к паре «{r['subject']}» ({c:%d.%m} в {c:%H:%M})"
        return f"⏰ Напоминаю: {what}" + (f": {r['text']}" if r["text"] else "")
    return f"⏰ Напоминаю: {r['text']}"


LIMITS = {"note": 10, "homework": 10}
HOMEWORK_EVENING = dt.time(19, 0)


class Records:
    def _login(self):
        return (
            None
            if self.store is not None and self.account_id is not None
            else {"error": "not_logged_in"}
        )

    def _homework_times(self, code, created):
        after = created
        while True:
            cls = self.next_class_of(code, after)
            if cls is None:
                return None
            fire = dt.datetime.combine(cls.date() - dt.timedelta(days=1), HOMEWORK_EVENING)
            if fire <= created:
                fire = cls - dt.timedelta(hours=1)
            if fire > created:
                return cls, fire
            after = cls

    def _notes(self, *, refresh=True):
        rows = self.store.notes(self.account_id)
        if not self.uses_tpu or not refresh:
            return rows
        with tpu_schedule.query() as query:
            for row in rows:
                if not row.get("subject") or not row.get("class_at"):
                    continue
                created = dt.datetime.fromisoformat(row["created"])
                if (self.now - created).days > 15:
                    row["expired"] = True
                    continue
                before = query.missing
                times = self._homework_times(row["subject"], created)
                if query.missing != before:
                    continue
                if times is None:
                    row["no_class"] = True
                else:
                    cls, fire = times
                    row.update(class_at=fmt(cls), fire_at=fmt(fire))
        return [r for r in rows if not r.get("expired")]

    def _recs(self, kind=None, *, refresh=True):

        now, timed, notes = fmt(self.now), [], []
        for r in self._notes(refresh=refresh and kind != "note"):
            if r["fire_at"] is None:
                notes.append(Rec(r["id"], {"text": r["text"]}, r["text"], None))
            elif r.get("no_class"):
                timed.append(
                    Rec(
                        r["id"],
                        {
                            "subject": subject_name(r["subject"]),
                            "text": r["text"],
                            "no_class": True,
                        },
                        r["text"],
                        r["subject"],
                    )
                )
            elif r["fire_at"] > now:
                o = {"text": r["text"]} if r["text"] else {}
                if r["subject"]:
                    o |= {"subject": subject_name(r["subject"]), "class_at": r["class_at"]}
                timed.append(Rec(r["id"], o | {"fire_at": r["fire_at"]}, r["text"], r["subject"]))
        timed.sort(key=lambda r: (r.show.get("fire_at", "9999"), r.id))
        return {"note": notes, "reminder": timed}.get(kind, timed + notes)

    def _notes_full(self, homework):

        recs = [r for r in self._recs(refresh=homework) if bool(r.code) == homework]
        cap = self.limits["homework" if homework else "note"]
        if len(recs) >= cap:
            return {
                "error": "limit",
                "limit": cap,
                "items": self.conv.numbered("notes", recs, ask=True),
            }
        return None

    def add_note(self, text, in_minutes=None, in_hours=None, in_days=None, at=None):

        err = self._login()
        if err:
            return err
        if not isinstance(text, str) or not text.strip():
            return {"error": "empty_text"}
        fire, err = remind_time(self.now, in_minutes, in_hours, in_days, at)
        if err:
            return {"error": err}
        full = self._notes_full(homework=False)
        if full:
            return full
        self.store.add_note(
            self.account_id, text.strip(), fmt(fire) if fire else None, created=fmt(self.now)
        )
        return {"ok": True, "fire_at": fmt(fire)} if fire else {"ok": True}

    def add_homework_reminder(self, subject, task=None):

        err = self._login()
        if err:
            return err
        code = self._subject_code(subject)
        if not code:
            return {"error": "subject_not_found", "subject": subject}
        name = subject_name(code)
        times = self._homework_times(code, self.now)
        if times is None:
            return {"error": "no_class", "subject": name}
        cls, fire = times
        full = self._notes_full(homework=True)
        if full:
            return full
        task = task.strip() if isinstance(task, str) else ""
        self.store.add_note(
            self.account_id, task, fmt(fire), subject=code, class_at=fmt(cls), created=fmt(self.now)
        )
        return {"ok": True, "subject": name, "class_at": fmt(cls), "fire_at": fmt(fire)}

    def list_notes(self, kind=None):

        err = self._login()
        if err:
            return err
        out = {"items": self.conv.numbered("notes", self._recs(kind))}
        news = self.starosta_news() if kind is None else []
        return out | ({"from_starosta": news} if news else {})

    def delete_items(self, numbers=None, query=None, all=None, kind=None):
        err = self._login()
        if err:
            return err
        return self.conv.delete(
            "notes",
            self._recs(kind),
            numbers,
            query,
            all,
            lambda chosen: self.store.delete_notes(self.account_id, [r.id for r in chosen]),
            kind,
        )

    def due_reminders(self, delete=True):

        if self._login():
            return []
        rows = [
            r
            for r in self._notes()
            if r["fire_at"] and not r.get("no_class") and r["fire_at"] <= fmt(self.now)
        ]
        if delete:
            self.store.delete_notes(self.account_id, [r["id"] for r in rows])
        out = []
        for r in sorted(rows, key=lambda r: r["fire_at"]):
            o = {"id": r["id"], "text": r["text"], "fire_at": r["fire_at"]}
            if r["subject"]:
                o |= {"subject": subject_name(r["subject"]), "class_at": r["class_at"]}
            out.append(o)
        return out
