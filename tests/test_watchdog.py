#!/usr/bin/env python3
"""watchdog 探针防抖单测：15 秒复测判死、连续 2 轮才开 Issue、恢复迟滞。
纯逻辑测试，不联网、不调 gh/git。运行：python3 -m unittest discover -s tests -p 'test_*.py'
"""
import importlib.util
import json
import os
import tempfile
import unittest

_spec = importlib.util.spec_from_file_location(
    'watchdog', os.path.join(os.path.dirname(__file__), '..', 'scripts', 'watchdog.py'))
wd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wd)

CLEAN = {'consecutive_bad': 0, 'consecutive_good': 0, 'last_problem_keys': []}


class RetestTest(unittest.TestCase):
    def test_alive_first_no_wait(self):
        slept = []
        dead, _ = wd.strict_dead_confirmed(
            'u', sleep=slept.append, checker=lambda u: (False, 'status=200'))
        self.assertFalse(dead)
        self.assertEqual(slept, [])

    def test_dead_then_alive_is_jitter(self):
        slept, calls = [], []
        seq = iter([(True, 'status=0'), (False, 'status=200')])
        dead, why = wd.strict_dead_confirmed(
            'u', sleep=slept.append, checker=lambda u: (calls.append(u), next(seq))[1])
        self.assertFalse(dead)
        self.assertEqual(slept, [15])
        self.assertEqual(len(calls), 2)
        self.assertIn('抖动', why)

    def test_dead_twice_is_dead(self):
        slept = []
        dead, why = wd.strict_dead_confirmed(
            'u', sleep=slept.append, checker=lambda u: (True, 'status=503'))
        self.assertTrue(dead)
        self.assertEqual(slept, [15])
        self.assertIn('两测都死', why)


class DecideTest(unittest.TestCase):
    def test_first_bad_round_holds_no_issue(self):
        action, st = wd.decide_issue(CLEAN, True, False, {'接口不通：xunlei'})
        self.assertEqual(action, 'hold_bad')
        self.assertEqual(st['consecutive_bad'], 1)
        self.assertEqual(st['last_problem_keys'], ['接口不通：xunlei'])

    def test_second_consecutive_bad_opens(self):
        _, st = wd.decide_issue(CLEAN, True, False, {'a'})
        action, st = wd.decide_issue(st, True, False, {'a'})
        self.assertEqual(action, 'open_or_comment')
        self.assertEqual(st['consecutive_bad'], 2)

    def test_bad_with_open_issue_comments_immediately_and_caps(self):
        action, st = wd.decide_issue(CLEAN, True, True, {'a'})
        self.assertEqual(action, 'open_or_comment')
        action2, st2 = wd.decide_issue(
            {'consecutive_bad': 2, 'consecutive_good': 0, 'last_problem_keys': ['a']},
            True, True, {'a'})
        self.assertEqual(action2, 'open_or_comment')
        self.assertEqual(st2['consecutive_bad'], 2)  # 封顶，状态稳定不再空提交

    def test_good_round_breaks_bad_streak(self):
        _, st = wd.decide_issue(CLEAN, True, False, {'a'})
        action, st = wd.decide_issue(st, False, False)
        self.assertEqual(action, 'none')
        self.assertEqual(st, CLEAN)
        action, _ = wd.decide_issue(st, True, False, {'a'})
        self.assertEqual(action, 'hold_bad')  # 重新从第 1 轮数

    def test_recovery_hysteresis_two_good_rounds_to_close(self):
        st = {'consecutive_bad': 2, 'consecutive_good': 0, 'last_problem_keys': ['a']}
        action, st = wd.decide_issue(st, False, True)
        self.assertEqual(action, 'hold_good')
        self.assertEqual(st['consecutive_good'], 1)
        action, st = wd.decide_issue(st, False, True)
        self.assertEqual(action, 'close')
        self.assertEqual(st, CLEAN)

    def test_relapse_resets_recovery_count(self):
        st = {'consecutive_bad': 0, 'consecutive_good': 1, 'last_problem_keys': ['a']}
        action, st = wd.decide_issue(st, True, True, {'a'})
        self.assertEqual(action, 'open_or_comment')
        self.assertEqual(st['consecutive_good'], 0)
        action, st = wd.decide_issue(st, False, True)
        self.assertEqual(action, 'hold_good')  # 恢复重新从第 1 轮数


class StateFileTest(unittest.TestCase):
    def setUp(self):
        self._old = wd.STATE_FILE
        self._tmp = tempfile.mkdtemp()
        wd.STATE_FILE = os.path.join(self._tmp, '.watchdog', 'state.json')

    def tearDown(self):
        wd.STATE_FILE = self._old

    def test_missing_and_corrupt_state_default_clean(self):
        self.assertEqual(wd.load_state(), CLEAN)
        os.makedirs(os.path.dirname(wd.STATE_FILE))
        with open(wd.STATE_FILE, 'w') as f:
            f.write('{not json')
        self.assertEqual(wd.load_state(), CLEAN)

    def test_roundtrip(self):
        os.makedirs(os.path.dirname(wd.STATE_FILE))
        st = {'consecutive_bad': 1, 'consecutive_good': 0, 'last_problem_keys': ['a']}
        with open(wd.STATE_FILE, 'w', encoding='utf-8') as f:
            json.dump(st, f)
        self.assertEqual(wd.load_state(), st)


if __name__ == '__main__':
    unittest.main()
