import json
import unittest
from datetime import date, timedelta

from sweep import history, model, scanner

from .test_scanner import Base

GB = 1024**3
TODAY = date(2026, 12, 6)


def day(n):
    return TODAY - timedelta(days=n)


class History(Base):
    def fill(self, sizes):
        """sizes: {дней назад: размер}"""
        for ago, size in sizes.items():
            history.record_total(self.paths, size, day(ago))

    def test_no_history_no_text(self):
        self.assertEqual(history.trend_text(self.paths, TODAY), "")
        self.assertEqual(history.fast_growth_text(self.paths, TODAY), "")

    def test_one_point_is_not_a_trend(self):
        self.fill({0: GB})
        self.assertEqual(history.trend_text(self.paths, TODAY), "")

    def test_same_day_overwrites(self):
        history.record_total(self.paths, 1, TODAY)
        history.record_total(self.paths, 5, TODAY)
        self.assertEqual(history.load(self.paths)["totals"], {TODAY.isoformat(): 5})

    def test_trend_counts_growth_not_cleaning(self):
        self.fill({10: 1 * GB, 5: 4 * GB, 4: 0, 0: 2 * GB})
        history.record_freed(self.paths, 4 * GB, day(4))
        text = history.trend_text(self.paths, TODAY)
        self.assertIn("+5,0 ГБ набежало", text)   # 3 + 2, спад до нуля не вычитается
        self.assertIn("очищено 4,0 ГБ", text)

    def test_short_history_names_real_span(self):
        self.fill({3: GB, 0: 2 * GB})
        self.assertTrue(history.trend_text(self.paths, TODAY).startswith("за 3 дн."))

    def test_long_history_says_30_days(self):
        self.fill({30: GB, 0: 2 * GB})
        self.assertTrue(history.trend_text(self.paths, TODAY).startswith("за 30 дней"))

    def test_peak_survives_clean_and_recheck(self):
        history.record_total(self.paths, 5 * GB, day(1))
        history.record_total(self.paths, 0, day(1))
        self.assertEqual(history.load(self.paths)["totals"][day(1).isoformat()], 5 * GB)

    def test_write_is_atomic_and_leaves_no_temp(self):
        history.record_total(self.paths, 1, TODAY)
        self.assertEqual([p.name for p in history.history_file(self.paths).parent.iterdir()],
                         ["history.json"])

    def test_garbage_and_future_dates_are_pruned(self):
        history.history_file(self.paths).parent.mkdir(parents=True)
        history.history_file(self.paths).write_text(json.dumps(
            {"totals": {"мусор": 1, day(-3).isoformat(): 2}, "freed": {"x": 1}}))
        history.record_total(self.paths, 1, TODAY)
        data = history.load(self.paths)
        self.assertEqual(list(data["totals"]), [TODAY.isoformat()])
        self.assertEqual(data["freed"], {})

    def test_infinity_is_ignored(self):
        history.history_file(self.paths).parent.mkdir(parents=True)
        history.history_file(self.paths).write_text(
            f'{{"totals": {{"{day(1).isoformat()}": Infinity, "{TODAY.isoformat()}": 5}}, '
            '"declined": {"a": Infinity}}')
        self.assertEqual(history.trend_text(self.paths, TODAY), "")
        self.assertEqual(history.declined_keys(self.paths), set())

    def test_declined_garbage_is_replaced(self):
        history.history_file(self.paths).parent.mkdir(parents=True)
        history.history_file(self.paths).write_text('{"declined": {"a": "много", "b": 3}}')
        history.record_decision(self.paths, {"a"}, set())
        self.assertEqual(history.load(self.paths)["declined"], {"b": 3, "a": 1})

    def test_gap_in_data_does_not_inflate_week(self):
        sizes = {ago: (40 - ago) * GB // 20 for ago in range(28, 20, -1)}
        sizes.update({0: sizes[21] + 3 * GB})  # две недели молчания, потом сразу +3 ГБ
        self.fill(sizes)
        self.assertEqual(history.fast_growth_text(self.paths, TODAY), "")

    def test_exactly_30_days_and_14_days_edges(self):
        self.fill({29: GB, 0: 2 * GB})
        self.assertTrue(history.trend_text(self.paths, TODAY).startswith("за 29 дн."))

    def test_base_shorter_than_week_is_quiet(self):
        self.fill({14: 0, 8: 0, 0: 5 * GB})
        self.assertEqual(history.fast_growth_text(self.paths, TODAY), "")

    def test_old_records_are_dropped(self):
        self.fill({200: GB})
        history.record_total(self.paths, GB, TODAY)
        self.assertEqual(list(history.load(self.paths)["totals"]), [TODAY.isoformat()])

    def test_fast_growth_needs_enough_history(self):
        self.fill({6: 0, 0: 5 * GB})
        self.assertEqual(history.fast_growth_text(self.paths, TODAY), "")

    def test_fast_growth_detected(self):
        sizes = {ago: (28 - ago) * GB // 10 for ago in range(28, 7, -1)}  # 0,7 ГБ в неделю
        sizes.update({7: sizes[8], 0: sizes[8] + 3 * GB})
        self.fill(sizes)
        text = history.fast_growth_text(self.paths, TODAY)
        self.assertIn("быстрее обычного", text)
        self.assertIn("+3,0 ГБ за неделю", text)

    def test_normal_growth_is_quiet(self):
        sizes = {ago: (28 - ago) * GB // 10 for ago in range(28, -1, -1)}
        self.fill(sizes)
        self.assertEqual(history.fast_growth_text(self.paths, TODAY), "")

    def test_small_growth_is_quiet_even_if_relatively_big(self):
        sizes = {ago: 0 for ago in range(28, 7, -1)}
        sizes[0] = 500 * 1024**2
        self.fill(sizes)
        self.assertEqual(history.fast_growth_text(self.paths, TODAY), "")

    def test_broken_file_is_ignored(self):
        history.history_file(self.paths).parent.mkdir(parents=True)
        for text in ("{не json", "[]", json.dumps({"totals": "x", "declined": [1]}),
                     json.dumps({"totals": {"вчера": 1, TODAY.isoformat(): -5, "2026-12-05": True}})):
            history.history_file(self.paths).write_text(text)
            self.assertEqual(history.trend_text(self.paths, TODAY), "")
            self.assertEqual(history.declined_keys(self.paths), set())

    def test_unwritable_folder_does_not_fail(self):
        self.paths.log.parent.parent.mkdir(parents=True)
        self.paths.log.parent.write_text("файл вместо папки")
        history.record_total(self.paths, 1, TODAY)
        history.record_freed(self.paths, 1, TODAY)
        history.record_decision(self.paths, {"a"}, set())


class Decisions(Base):
    def test_two_unchecks_stop_auto_check(self):
        history.record_decision(self.paths, {"yay", "pip"}, {"pip"})
        self.assertEqual(history.declined_keys(self.paths), set())
        history.record_decision(self.paths, {"yay", "pip"}, {"pip"})
        self.assertEqual(history.declined_keys(self.paths), {"yay"})

    def test_keeping_it_once_resets(self):
        for _ in range(3):
            history.record_decision(self.paths, {"yay"}, set())
        history.record_decision(self.paths, {"yay"}, {"yay"})
        self.assertEqual(history.declined_keys(self.paths), set())

    def test_skip_in_snapshot(self):
        snapshot = model.Snapshot([scanner.Item("a", "A", checked=True),
                                   scanner.Item("b", "B", checked=True)],
                                  steps={"a": object(), "b": object()})
        self.assertEqual(snapshot.default_checked(), {"a", "b"})
        self.assertEqual(snapshot.default_checked({"a"}), {"b"})


if __name__ == "__main__":
    unittest.main()
