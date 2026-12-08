from types import SimpleNamespace
import unittest
from unittest import mock

import main
from execution import broker_connector as bc

ALL_STATUSES = [getattr(bc, name) for name in dir(bc) if name.startswith("STATUS_")]


def order(status, reason=""):
    return SimpleNamespace(
        status=status, ticket=123, filled_volume=0.03, requested_volume=0.03, reason=reason,
    )


class OrderNotificationTest(unittest.TestCase):

    def note(self, status, reason=""):
        return main._order_notification(order(status, reason), "EURUSD", "buy", "breakout")

    def test_every_status_has_a_defined_notification(self):
        self.assertEqual(len(ALL_STATUSES), 5)
        for status in ALL_STATUSES:
            with self.subTest(status=status):
                key, text, critical = self.note(status)
                self.assertIn("123", key)
                self.assertIn("ticket 123", text)

    def test_only_a_verified_position_is_a_normal_opening(self):
        key, text, critical = self.note(bc.STATUS_OPENED)
        self.assertTrue(text.startswith("Aperto EURUSD BUY [breakout]"))
        self.assertFalse(critical)
        for status in (bc.STATUS_UNVERIFIED, bc.STATUS_UNPROTECTED, bc.STATUS_EMERGENCY_CLOSED):
            with self.subTest(status=status):
                key, text, critical = self.note(status)
                self.assertFalse(text.startswith("Aperto"))
                self.assertTrue(critical)

    def test_unprotected_is_critical_and_says_the_position_may_be_open(self):
        key, text, critical = self.note(bc.STATUS_UNPROTECTED, "stop_loss_not_applied")
        self.assertEqual(key, "unprotected_123")
        self.assertIn("CRITICO", text)
        self.assertIn("SENZA protezione", text)
        self.assertIn("stop_loss_not_applied", text)

    def test_unverified_says_execution_is_not_verified(self):
        key, text, critical = self.note(bc.STATUS_UNVERIFIED, "position_not_visible_after_fill")
        self.assertEqual(key, "unverified_123")
        self.assertIn("non ancora verificata", text)

    def test_emergency_close_keeps_its_alert(self):
        key, text, critical = self.note(bc.STATUS_EMERGENCY_CLOSED, "fill_risk_over_limit")
        self.assertEqual(key, "emergency_123")
        self.assertIn("richiusa d'emergenza", text)

    def test_unknown_status_is_never_reported_as_an_opening(self):
        key, text, critical = self.note("qualcosa_di_nuovo")
        self.assertTrue(critical)
        self.assertIn("sconosciuto", text)

    def test_unprotected_alert_is_also_a_critical_log(self):
        with mock.patch.object(main, "send_alert") as alert, mock.patch.object(main.logger, "critical") as critical:
            main._notify_order(order(bc.STATUS_UNPROTECTED), "EURUSD", "sell", "trend_following")
        alert.assert_called_once()
        critical.assert_called_once()

    def test_no_ticket_rejected_is_a_normal_failure(self):
        result = bc.OrderResult(bc.STATUS_REJECTED, reason="order_check_10019_No money")
        with mock.patch.object(main, "send_alert") as alert:
            main._notify_order_without_ticket(result, "EURUSD", "breakout")
        key, text = alert.call_args.args
        self.assertEqual(key, "order_failed_EURUSD")
        self.assertIn("Ordine non aperto", text)

    def test_no_ticket_but_not_rejected_is_critical(self):
        for status in (bc.STATUS_UNVERIFIED, bc.STATUS_OPENED, bc.STATUS_UNPROTECTED):
            with self.subTest(status=status):
                result = bc.OrderResult(status, ticket=0, reason="position_not_visible_after_fill")
                with mock.patch.object(main, "send_alert") as alert, mock.patch.object(main.logger, "critical") as critical:
                    main._notify_order_without_ticket(result, "EURUSD", "breakout")
                key, text = alert.call_args.args
                self.assertEqual(key, "order_no_ticket_EURUSD")
                self.assertNotIn("Ordine non aperto", text)
                critical.assert_called_once()

    def test_real_order_result_goes_through_the_notification(self):
        result = bc.OrderResult(bc.STATUS_UNPROTECTED, ticket=77, requested_volume=0.02, reason="stop_loss_not_applied")
        key, text, critical = main._order_notification(result, "GBPUSD", "sell", "trend_following")
        self.assertEqual(key, "unprotected_77")
        self.assertIn("0.02 lotti", text)
        self.assertTrue(critical)

    def test_failing_alert_does_not_stop_the_trade_from_being_recorded(self):
        with mock.patch.object(main, "send_alert", side_effect=RuntimeError("disco pieno")):
            main._notify_order(order(bc.STATUS_OPENED), "EURUSD", "buy", "breakout")


if __name__ == "__main__":
    unittest.main()
