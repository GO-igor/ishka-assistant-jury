import base64
import datetime as dt
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import tpu_schedule as tpu
from backend import Backend
from notify import brief_text

FIRST = dt.date(2026, 12, 21)
NOW = dt.datetime(2026, 12, 21, 7, 30)
EMPTY = '<td class="cell"></td>'


def table():
    headers = "".join(f"<th>{n}.12.26<br>день</th>" for n in range(21, 27))
    return f"""
    <title>Расписание группы 8К64 / ИШИТР</title>
    <div id="raspisanie-table"><table>
    <thead><tr><th>Время</th>{headers}</tr></thead><tbody>
    <tr><td title="08:30 - 10:05"></td>
    <td class="cell"><div><span title="Иностранный язык (английский)">ИЯ (английский)</span> (<b>ПР</b>)</div>
    <div><a href="/user_1">Пичугова И. Л.</a><a href="/sooruzhenie_11">10</a><a href="/pomeschenie_1">202</a></div>
    <hr><div><a href="/user_2">Аксёнова Н. В.</a><a href="/sooruzhenie_11">10</a><a href="/pomeschenie_2">201/6</a></div></td>
    <td class="free-day" rowspan="2">Нерабочий праздничный день</td>{EMPTY * 4}</tr>
    <tr><td title="10:25 - 12:00"></td>
    <td class="cell"><div><span title="Новый курс">Новый курс</span> (<b>ЛК</b>)</div>
    <div><a href="/sooruzhenie_1">ГК</a><a href="/pomeschenie_3">234</a></div>
    <hr><div><span title="Математика (адаптационный курс)">Математика (А)</span> (<b>ПР</b>)</div></td>
    <td class="cell"><div><span title="Информатика 1.2">Информатика 1.2</span> (<b>ЛБ</b>) подгруппа 2</div></td>
    {EMPTY * 3}</tr></tbody></table></div>"""


class TPUScheduleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache = patch.object(tpu, "CACHE", Path(tmp.name) / "test.sqlite")
        cache.start()
        self.addCleanup(cache.stop)
        fetch = patch.object(tpu, "fetch_week", return_value=tpu.parse_week(table(), FIRST))
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)
        self.backend = Backend(
            NOW, {"group": "8k64", "english_teacher": "Аксёнова Н. В.", "subgroup": 1}
        )

    def test_academic_year(self):
        for day, path in [
            ("2026-08-31", "2026/1"),
            ("2026-12-27", "2026/17"),
            ("2026-12-28", "2026/18"),
            ("2027-01-03", "2026/18"),
            ("2027-01-04", "2026/19"),
            ("2027-08-30", "2027/1"),
        ]:
            with self.subTest(day=day):
                self.assertEqual(
                    tpu.week_url(dt.date.fromisoformat(day)),
                    f"https://ro-rasp.tpu.ru/gruppa_45259/{path}/view.html",
                )

    def test_rejects_wrong_group_dates_and_missing_cells(self):
        for broken in [
            table().replace("8К64", "8К51"),
            table().replace("21.12.26", "14.12.26"),
            table().replace(EMPTY, "", 1),
            "<html>Ошибка</html>",
        ]:
            with self.assertRaises(ValueError):
                tpu.parse_week(broken, FIRST)

    def test_page_subjects(self):
        value = base64.b64encode("".join(chr(ord(c) ^ ord("x")) for c in "Сети").encode()).decode()
        html = (
            '<meta name="encrypt" content="page"><meta name="csrf-token" content="form">' + table()
        )
        html = html.replace(
            '<span title="Новый курс">Новый курс</span>', f'<span data-encrypt="{value}"></span>'
        )
        with patch.object(tpu, "_read", return_value='{"content":"x"}'):
            self.assertEqual(tpu.parse_week(html, FIRST, object())[0]["lessons"][2]["name"], "Сети")

    def test_schedule_and_brief_share_profile_and_walk(self):
        s = self.backend.call("get_schedule", {"day": "today"})
        self.assertEqual(
            [x["subject"] for x in s["lessons"]], ["Иностранный язык (английский)", "Новый курс"]
        )
        self.assertEqual(s["lessons"][0]["room"], "201/6")
        self.assertEqual(s["week"], "нечётная")
        brief = self.backend.get_daily_brief()
        self.assertEqual(brief["lessons"][1]["walk_from_prev_minutes"], 17)
        self.assertIn("Новый курс", brief_text(brief))
        self.assertTrue(self.backend.get_schedule("tomorrow")["holiday"])
        self.assertEqual(self.backend.get_schedule("wednesday")["lessons"], [])
        self.assertEqual(self.backend.get_schedule("sunday")["lessons"], [])
        other = Backend(NOW, {"group": "8К64", "subgroup": 2, "adaptation": True})
        self.assertEqual(len(other.get_schedule()["lessons"]), 4)
        self.assertEqual(other.get_schedule("wednesday")["lessons"][0]["subgroup"], 2)
        self.fetch.assert_called_once_with(FIRST)

    def test_no_contact_for_other_groups_offline_and_invalid_dates(self):
        self.assertIn("schedule_notice", Backend(NOW, {"group": "8К51"}).get_schedule())
        self.assertEqual(self.backend.get_schedule("31.02.2027"), {"error": "bad_date"})
        self.backend.live_schedule = False
        self.assertNotIn("schedule_notice", self.backend.get_schedule())
        self.fetch.assert_not_called()

    def test_concurrent_requests(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            result = list(pool.map(tpu.schedule_for, [FIRST] * 10))
        self.assertTrue(all(d and not stale for d, stale in result))
        self.fetch.assert_called_once()

    def test_expiry_retry_budget_and_last_good_week(self):
        with patch.object(tpu.time, "time", return_value=100000) as now:
            first = self.backend.get_schedule()
            now.return_value += 86399
            self.assertEqual(self.backend.get_schedule(), first)
            self.fetch.assert_called_once()
            now.return_value += 1
            self.fetch.side_effect = TimeoutError()
            with self.assertLogs("tpu_schedule"):
                stale = self.backend.get_daily_brief()
            self.assertIn("сохранённую копию", brief_text(stale))
            self.assertEqual(self.backend.get_schedule()["lessons"], first["lessons"])
            self.assertEqual(self.fetch.call_count, 2)
            with self.assertLogs("tpu_schedule"):
                missing = self.backend.get_schedule("2026-12-28")
            self.assertIn("возможны изменения", missing["schedule_notice"])
            self.assertNotEqual(missing["lessons"], first["lessons"])
            self.backend.get_schedule("2026-12-28")
            self.assertEqual(self.fetch.call_count, 3)
            now.return_value += 86400
            self.fetch.side_effect = None
            self.assertEqual(self.backend.get_schedule(), first)
            self.assertEqual(self.fetch.call_count, 4)
