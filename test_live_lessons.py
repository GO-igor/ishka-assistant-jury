import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import tpu_schedule as tpu
from backend import Backend
from dates import fmt
from notify import brief_text, tick
from store import Store

NOW = dt.datetime(2026, 12, 21, 7, 0)
SUBJECT = "Информатика 1.2"


def lesson(start="10:25", end="12:00", room="999", building="ГК", **changes):
    return (
        dict(
            slot=2,
            start=start,
            end=end,
            name=SUBJECT,
            short=SUBJECT,
            type="ПР",
            room=room,
            building=building,
            teacher="Иванова А. В.",
            subgroup=None,
        )
        | changes
    )


class LiveLessonsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        cache = patch.object(tpu, "CACHE", Path(temp.name) / "weeks.sqlite")
        cache.start()
        self.addCleanup(cache.stop)
        self.days = {}
        self.empty = {"lessons": [], "holiday": False}
        fetch = patch.object(tpu, "fetch_week", side_effect=self.week)
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)
        clock = patch.object(tpu.time, "time", return_value=100000)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.head = self.account("head", "starosta", 1)
        self.student = self.account("student", "student", 2)

    def account(self, login, role, subgroup):
        key = self.store.add_account(login, None, "8К64", role=role, subgroup=subgroup)
        return Backend(NOW, self.store.profile(self.store.account(account_id=key)), self.store, key)

    def week(self, first):
        return [self.days.get(first + dt.timedelta(days=i), self.empty) for i in range(7)]

    def set_day(self, offset, *lessons):
        self.days[NOW.date() + dt.timedelta(days=offset)] = dict(self.empty, lessons=list(lessons))

    def test_teacher_rooms_food_travel_and_new_courses(self):
        self.set_day(
            0,
            lesson("08:30", "10:05", "303", "КЦ"),
            lesson(subgroup=1, teacher="Другой И. И.", room="888"),
            lesson(subgroup=2),
        )
        self.set_day(
            1,
            lesson(
                name="Робототехника", short="Робототехника", type="СМ", building="НК", room="350"
            ),
        )
        b = self.student
        b.now = NOW.replace(hour=10, minute=6)
        self.assertEqual(b.get_teacher("инфа")["teachers"], {"практики": ["Иванова А. В."]})
        self.assertEqual(b.find_room(room="999")["building"], "ГК")
        self.assertEqual(b.find_room(subject="инфа")["next"]["room"], "999")
        self.assertEqual(b.find_room(subject="Робототехника")["rooms"][0]["building"], "НК")
        self.assertEqual(b.get_teacher("Робототехника")["teachers"]["СМ"], ["Иванова А. В."])
        self.assertTrue(b.add_homework_reminder("Робототехника")["ok"])
        self.assertEqual(b.check_travel_time("КЦ")["minutes_left"], 19)
        food = b.find_food()
        self.assertEqual(food["next_lesson"]["room"], "999")
        self.assertEqual(food["free_minutes"], 19)
        self.assertIs(food["schedule_fresh"], True)
        self.assertNotIn("schedule_fresh", b.find_room("234", "ГК"))
        self.assertNotIn("schedule_fresh", b.add_note("Книга"))
        self.assertEqual(self.fetch.call_count, 2)

    def test_personal_homework_moves_after_daily_refresh(self):
        self.set_day(1, lesson())
        b = self.student
        r = b.add_homework_reminder("инфа", "Лабораторная")
        self.assertEqual(r["class_at"], "2026-12-22 10:25")
        self.assertEqual(r["fire_at"], "2026-12-21 19:00")
        self.set_day(1)
        self.set_day(3, lesson("08:30", "10:05"))
        self.clock.return_value += 86400
        b.now = NOW + dt.timedelta(days=1, hours=5)
        self.store.purge_notes(fmt(b.now))
        self.assertFalse(b.due_reminders())
        self.assertEqual(b.list_notes()["items"][0]["fire_at"], "2026-12-23 19:00")
        self.assertIn("Лабораторная", brief_text(b.get_daily_brief()))
        b.now = dt.datetime(2026, 12, 23, 19)
        self.assertEqual(b.due_reminders()[0]["class_at"], "2026-12-24 08:30")
        self.assertEqual(b.due_reminders(), [])

    def test_cancelled_class_is_not_sent(self):
        self.set_day(1, lesson())
        self.student.add_homework_reminder("инфа")
        self.head.group_add_homework("инфа", "Задачи")
        self.set_day(1)
        self.clock.return_value += 86400
        self.student.now = NOW + dt.timedelta(days=1)
        self.assertFalse(self.student.due_reminders())
        self.assertFalse(list(self.student.post_notifications(set())))
        self.assertIsNone(brief_text(self.student.get_daily_brief()))

    def test_group_reschedules_per_student_and_sends_once(self):
        self.set_day(1, lesson(subgroup=1))
        self.set_day(2, lesson(subgroup=2))
        r = self.head.group_add_homework("инфа", "Задачи")
        self.assertTrue(r["due_differs"])
        self.assertTrue(r["schedule_fresh"])
        b = self.student
        self.store.link_telegram(b.account_id, 42, fmt(NOW))
        self.set_day(2)
        self.set_day(4, lesson("12:40", "14:15", subgroup=2))
        self.clock.return_value += 86400
        b.now = dt.datetime(2026, 12, 23, 12, 40)
        self.store.purge_posts(fmt(b.now))
        self.assertEqual(b.starosta_news()[0]["due"], "2026-12-25 12:40")
        self.head.now = b.now
        current = self.head._group_recs()
        self.assertEqual(current[0].show["due"], "2026-12-25 12:40")
        tg = Mock()
        self.assertEqual(tick(self.store, tg, b.now, brief=False), 0)
        self.assertFalse(list(b.post_notifications(set())))
        b.now += dt.timedelta(days=1)
        [(key, text)] = list(b.post_notifications(set()))
        self.assertIn("25.12", text)
        self.assertFalse(list(b.post_notifications({key})))
        self.assertEqual(tick(self.store, tg, b.now, brief=False), 1)
        self.assertEqual(tick(self.store, tg, b.now, brief=False), 0)
        self.assertIn("25.12", tg.send.call_args.args[1])

    def test_explicit_reminder_and_fixed_deadline(self):
        self.set_day(2, lesson())
        r = self.head.group_add_homework("инфа", "Сдать", due="wednesday", remind_at="17:00")
        self.assertEqual(r["due"], "2026-12-23 10:25")
        b = self.student
        b.now = NOW.replace(hour=16, minute=59)
        self.assertFalse(list(b.post_notifications(set())))
        b.now += dt.timedelta(minutes=1)
        self.assertEqual(len(list(b.post_notifications(set()))), 1)

    def test_failed_or_mixed_sources_are_not_fresh(self):
        self.set_day(0, lesson())
        self.assertTrue(self.student.get_schedule()["schedule_fresh"])
        self.fetch.side_effect = TimeoutError()
        with self.assertLogs("tpu_schedule"):
            rooms = self.student.find_room(subject="инфа")
        self.assertFalse(rooms["schedule_fresh"])
        self.clock.return_value += 86400
        with self.assertLogs("tpu_schedule"):
            stale = self.student.get_schedule()
        self.assertFalse(stale["schedule_fresh"])
        self.assertIn("копию", stale["schedule_notice"])

    def test_no_network_during_training_or_for_unrelated_group(self):
        self.head.live_schedule = False
        self.head.group_add_homework("инфа", "Тест")
        self.head.get_daily_brief()
        self.student.profile["group"] = "8К51"
        self.student.get_teacher("инфа")
        self.student.add_homework_reminder("инфа")
        self.fetch.assert_not_called()
