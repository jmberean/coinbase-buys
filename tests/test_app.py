"""Mac app: order math and the dollar/percentage entry modes (Tk, no bot run)."""

import sys
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from order_math import even_percents, percents_from_amounts, split_total, validate_total  # noqa: E402


class OrderMathTests(unittest.TestCase):

    def test_split_total_is_exact_to_the_cent(self):
        third = D(100) / 3
        for total, pcts in [(D('10'), [D('33.33'), D('33.33'), D('33.34')]),
                            (D('100'), [D('50'), D('25'), D('25')]),
                            (D('7.01'), [third, third, third])]:
            amounts = split_total(total, pcts)
            self.assertEqual(sum(amounts), total)
            self.assertTrue(all(a == a.quantize(D('0.01')) for a in amounts))

    def test_split_total_gives_leftover_cents_to_largest_remainders(self):
        self.assertEqual(split_total(D('10'), [D('33.33'), D('33.33'), D('33.34')]),
                         [D('3.33'), D('3.33'), D('3.34')])
        self.assertEqual(split_total(D('1.00'), [D('50'), D('50')]), [D('0.50'), D('0.50')])

    def test_even_percents_sum_to_100(self):
        self.assertEqual(even_percents(3), [D('33.34'), D('33.33'), D('33.33')])
        self.assertEqual(even_percents(4), [D('25')] * 4)
        for n in range(1, 13):
            self.assertEqual(sum(even_percents(n)), D('100'))

    def test_percents_from_amounts(self):
        self.assertEqual(percents_from_amounts([D('5'), D('5')]), [D('50'), D('50')])
        pcts = percents_from_amounts([D('1'), D('1'), D('1')])
        self.assertEqual(sum(pcts), D('100'))

    def test_validate_total(self):
        self.assertEqual(validate_total("$1,250.50"), (D('1250.50'), None))
        self.assertIsNotNone(validate_total("0.50")[1])
        self.assertIsNotNone(validate_total("abc")[1])
        self.assertIsNotNone(validate_total("1.234")[1])


class AppModeTests(unittest.TestCase):
    """Drives the real window (hidden) without starting the bot."""

    @classmethod
    def setUpClass(cls):
        import tkinter as tk
        try:
            cls.root = tk.Tk()
        except tk.TclError as e:
            raise unittest.SkipTest(f"No display for Tk: {e}")
        cls.root.withdraw()

    @classmethod
    def tearDownClass(cls):
        cls.root.destroy()

    def setUp(self):
        import buy_app
        self.buy_app = buy_app
        state = {"rows": [["BTC", "6.00"], ["ETH", "4.00"]], "test_mode": True, "mode": "usd", "total": ""}
        for w in self.root.winfo_children():
            w.destroy()
        with mock.patch.object(buy_app, "load_initial_state", return_value=state), \
             mock.patch.object(buy_app.BuyApp, "fetch_balance"):
            self.app = buy_app.BuyApp(self.root)

    def set_values(self, *values):
        for row, v in zip(self.app.rows, values):
            row.set_value(v)
        self.app.refresh()

    def switch(self, mode):
        self.app.mode.set(mode)
        self.app.on_mode_change()

    def test_dollar_mode(self):
        amounts, errors = self.app.parse_order()
        self.assertEqual(errors, [])
        self.assertEqual(amounts, {'BTC-USD': D('6.00'), 'ETH-USD': D('4.00')})
        self.assertEqual(self.app.buy_btn['text'], "Test buy $10.00")

    def test_switching_to_percent_converts_and_back(self):
        self.switch("pct")
        self.assertEqual([r.values()[1] for r in self.app.rows], ["60", "40"])
        self.assertEqual(self.app.total_entry.get(), "10.00")
        self.assertEqual(self.app.rows[0].preview['text'], "= $6.00")
        self.assertEqual(self.app.parse_order(), ({'BTC-USD': D('6.00'), 'ETH-USD': D('4.00')}, []))
        self.switch("usd")
        self.assertEqual([r.values()[1] for r in self.app.rows], ["6.00", "4.00"])

    def test_percent_mode_uses_total(self):
        self.switch("pct")
        self.app.total_entry.delete(0, "end")
        self.app.total_entry.insert(0, "50")
        self.set_values("70", "30")
        self.assertEqual(self.app.parse_order(), ({'BTC-USD': D('35.00'), 'ETH-USD': D('15.00')}, []))
        self.assertEqual(self.app.buy_btn['text'], "Test buy $50.00")
        self.assertEqual(self.app.total_label['text'], "100% of 100%")

    def test_percentages_must_total_100(self):
        self.switch("pct")
        self.set_values("50", "40")
        amounts, errors = self.app.parse_order()
        self.assertIn("add up to 90%", errors[0])
        self.assertFalse(self.app.buy_btn.enabled)

    def test_thirds_are_accepted_and_spend_the_whole_total(self):
        self.app.add_row("SOL", "1.00")
        self.switch("pct")
        self.app.total_entry.delete(0, "end")
        self.app.total_entry.insert(0, "10")
        self.set_values("33.33", "33.33", "33.33")
        amounts, errors = self.app.parse_order()
        self.assertEqual(errors, [])
        self.assertEqual(sum(amounts.values()), D('10'))

    def test_split_evenly(self):
        self.app.add_row("SOL", "1.00")
        self.switch("pct")
        self.app.split_evenly()
        self.assertEqual([r.values()[1] for r in self.app.rows], ["33.34", "33.33", "33.33"])
        self.assertEqual(self.app.parse_order()[1], [])

    def test_percent_share_below_minimum_is_rejected(self):
        self.switch("pct")
        self.app.total_entry.delete(0, "end")
        self.app.total_entry.insert(0, "10")
        self.set_values("95", "5")
        amounts, errors = self.app.parse_order()
        self.assertIn("ETH: 5% of $10.00 is $0.50", errors[0])

    def test_one_dollar_is_below_the_working_minimum(self):
        self.set_values("1.00", "1.01")
        amounts, errors = self.app.parse_order()
        self.assertIn("BTC: minimum is $1.01 per coin", errors[0])
        self.set_values("1.01", "1.01")
        self.assertEqual(self.app.parse_order()[1], [])

    def test_double_click_does_not_stop_a_run_it_just_started(self):
        import time
        self.app.proc = mock.Mock(poll=mock.Mock(return_value=None))
        self.app.started_at = time.time()
        self.app.on_buy()                       # second click of a double-click
        self.app.proc.send_signal.assert_not_called()
        self.app.started_at = time.time() - 5
        self.app.on_buy()                       # a deliberate Stop later still works
        self.app.proc.send_signal.assert_called_once()
        self.app.proc = None

    def test_balance_is_shown_minus_fee(self):
        self.app.on_balance({"usd_available": "100.00", "maker_fee_rate": "0.004"})
        self.assertEqual(self.app.spendable, D('99.60'))
        self.assertEqual(self.app.balance_label['text'], "Available to buy: $99.60")
        self.assertIn("USD balance $100.00", self.app.balance_note['text'])

    def test_order_above_available_is_blocked(self):
        self.app.on_balance({"usd_available": "8.00", "maker_fee_rate": "0"})
        amounts, errors = self.app.parse_order()   # $6 + $4 = $10 > $8
        self.assertIn("more than the $8.00 available", errors[0])
        self.assertFalse(self.app.buy_btn.enabled)

    def test_use_all_switches_to_percent_and_fills_total(self):
        self.app.on_balance({"usd_available": "50.20", "maker_fee_rate": "0.004"})
        self.app.use_all()
        self.assertEqual(self.app.mode.get(), "pct")
        self.assertEqual(self.app.total_entry.get(), "50.00")
        amounts, errors = self.app.parse_order()
        self.assertEqual(errors, [])
        self.assertEqual(amounts, {'BTC-USD': D('30.00'), 'ETH-USD': D('20.00')})

    def test_percent_mode_starts_from_real_balance(self):
        self.switch("pct")
        self.app.on_balance({"usd_available": "30.00", "maker_fee_rate": None})
        self.assertEqual(self.app.total_entry.get(), "30.00")
        # later refreshes don't overwrite what the user typed
        self.app._set_total(D('12'))
        self.app.on_balance({"usd_available": "30.00", "maker_fee_rate": None})
        self.assertEqual(self.app.total_entry.get(), "12.00")

    def test_balance_error_does_not_block(self):
        self.app.on_balance({"error": "401 Client Error"})
        self.assertIsNone(self.app.spendable)
        self.assertEqual(self.app.parse_order()[1], [])
        self.assertIn("unknown", self.app.balance_label['text'])

    def test_order_file_contains_exact_amounts(self):
        self.switch("pct")
        self.app.total_entry.delete(0, "end")
        self.app.total_entry.insert(0, "25")
        self.set_values("80", "20")
        captured = {}

        class FakePopen:
            def __init__(self, cmd, **kw):
                captured['cmd'] = cmd
                captured['order'] = Path(cmd[cmd.index('--portfolio') + 1]).read_text()
                self.stdout = iter(())
                self.returncode = 0

            def wait(self):
                return 0

            def poll(self):
                return 0

        with mock.patch.object(self.buy_app.subprocess, "Popen", FakePopen), \
             mock.patch.object(self.buy_app, "save_state"):
            self.app.on_buy()
        self.assertIn("--dry-run", captured['cmd'])
        self.assertEqual(captured['order'], "amounts:\n  BTC-USD: 20.00\n  ETH-USD: 5.00\n")


if __name__ == '__main__':
    unittest.main()
