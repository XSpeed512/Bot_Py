import unittest
from types import SimpleNamespace
from unittest import mock

import MetaTrader5 as mt5

import config
from execution import broker_connector as bc

MAGIC = config.MAGIC_NUMBER

EURUSD = SimpleNamespace(
    volume_min=0.01, volume_max=100.0, volume_step=0.01,
    trade_tick_size=0.00001, digits=5, point=0.00001,
    trade_stops_level=0, trade_freeze_level=0,
    filling_mode=2, trade_exemode=mt5.SYMBOL_TRADE_EXECUTION_MARKET,
)
TICK = SimpleNamespace(bid=1.1000, ask=1.1002, time=0)
RISK_PER_LOT_PER_PRICE = 100_000


def position(ticket=500, volume=0.10, price_open=1.1002, sl=1.0950, tp=1.1100, side=mt5.ORDER_TYPE_BUY):
    return SimpleNamespace(
        ticket=ticket, symbol="EURUSD", type=side, volume=volume,
        price_open=price_open, sl=sl, tp=tp, magic=MAGIC,
    )


def send_result(retcode=mt5.TRADE_RETCODE_DONE, order=500, deal=900, comment="ok"):
    return SimpleNamespace(retcode=retcode, order=order, deal=deal, comment=comment)


def fake_profit(order_type, symbol, volume, price_open, price_close):
    sign = 1 if order_type == mt5.ORDER_TYPE_BUY else -1
    return sign * (price_close - price_open) * volume * RISK_PER_LOT_PER_PRICE


class FakeMT5:
    """Terminale simulato: le posizioni cambiano in base agli ordini ricevuti."""

    def __init__(self, positions_after_send=None, send=None, check_retcode=0, positions_before=()):
        self.positions = list(positions_before)
        self.positions_after_send = positions_after_send
        self.send_result = send if send is not None else send_result()
        self.check_retcode = check_retcode
        self.sent = []

    def positions_get(self, ticket=None):
        if ticket is not None:
            return tuple(p for p in self.positions if p.ticket == ticket)
        return tuple(self.positions)

    def order_check(self, request):
        return SimpleNamespace(retcode=self.check_retcode, comment="check")

    def order_send(self, request):
        self.sent.append(request)
        if request["action"] == mt5.TRADE_ACTION_SLTP:
            for pos in self.positions:
                if pos.ticket == request["position"]:
                    pos.sl, pos.tp = request["sl"], request["tp"]
            return send_result()
        if request.get("position"):
            self.positions = [p for p in self.positions if p.ticket != request["position"]]
            return send_result()
        if self.positions_after_send is not None:
            self.positions = list(self.positions_after_send)
        return self.send_result


class BrokerTestCase(unittest.TestCase):

    def install(self, fake, info=EURUSD, tick=TICK):
        patches = [
            mock.patch("MetaTrader5.symbol_info", return_value=info),
            mock.patch("MetaTrader5.symbol_info_tick", return_value=tick),
            mock.patch("MetaTrader5.positions_get", side_effect=fake.positions_get),
            mock.patch("MetaTrader5.order_check", side_effect=fake.order_check),
            mock.patch("MetaTrader5.order_send", side_effect=fake.order_send),
            mock.patch(
                "MetaTrader5.history_deals_get",
                return_value=[SimpleNamespace(position_id=500)],
            ),
            mock.patch("MetaTrader5.order_calc_profit", side_effect=fake_profit),
            mock.patch("MetaTrader5.last_error", return_value=(-1, "offline")),
            mock.patch.object(bc.time, "sleep"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return fake

    def open(self, **kwargs):
        params = dict(volume=0.10, sl=1.0950, tp=1.1100, max_risk=60.0)
        params.update(kwargs)
        return bc.open_trade("EURUSD", "buy", **params)


class OpenTradeValidationTest(BrokerTestCase):

    def assert_rejected_without_sending(self, fake, result, reason):
        self.assertEqual(result.status, bc.STATUS_REJECTED)
        self.assertEqual(result.ticket, 0)
        self.assertIn(reason, result.reason)
        self.assertEqual(fake.sent, [])

    def test_missing_stop_loss_is_never_sent(self):
        fake = self.install(FakeMT5())
        self.assert_rejected_without_sending(fake, self.open(sl=0.0), "missing_stop_loss")

    def test_stop_on_wrong_side_is_never_sent(self):
        fake = self.install(FakeMT5())
        self.assert_rejected_without_sending(fake, self.open(sl=1.1050), "stop_loss_too_close")

    def test_stops_level_is_enforced(self):
        info = SimpleNamespace(**{**vars(EURUSD), "trade_stops_level": 600})
        fake = self.install(FakeMT5(), info=info)
        self.assert_rejected_without_sending(fake, self.open(), "stop_loss_too_close")

    def test_take_profit_on_wrong_side_is_never_sent(self):
        fake = self.install(FakeMT5())
        self.assert_rejected_without_sending(fake, self.open(tp=1.0900), "take_profit_too_close")

    def test_volume_below_minimum_is_never_sent(self):
        fake = self.install(FakeMT5())
        self.assert_rejected_without_sending(fake, self.open(volume=0.005), "volume_below_min")

    def test_invalid_market_data_is_never_sent(self):
        fake = self.install(FakeMT5(), tick=SimpleNamespace(bid=0.0, ask=0.0))
        self.assert_rejected_without_sending(fake, self.open(), "market_data_unavailable")

    def test_failed_order_check_is_never_sent(self):
        fake = self.install(FakeMT5(check_retcode=10019))
        self.assert_rejected_without_sending(fake, self.open(), "order_check_10019")

    def test_unavailable_positions_are_never_sent(self):
        fake = self.install(FakeMT5())
        with mock.patch("MetaTrader5.positions_get", return_value=None):
            self.assert_rejected_without_sending(fake, self.open(), "positions_unavailable")

    def test_request_is_normalized_to_symbol_steps(self):
        fake = self.install(FakeMT5(positions_after_send=[position(volume=0.07)]))
        self.open(volume=0.0799, sl=1.094999, tp=1.110004)
        request = fake.sent[0]
        self.assertEqual(request["volume"], 0.07)
        self.assertEqual(request["sl"], 1.0950)
        self.assertEqual(request["tp"], 1.1100)
        self.assertEqual(request["price"], TICK.ask)

    def test_filling_mode_follows_the_symbol(self):
        def mode(mask, exemode=mt5.SYMBOL_TRADE_EXECUTION_MARKET):
            return bc.select_filling_mode(
                SimpleNamespace(filling_mode=mask, trade_exemode=exemode)
            )
        self.assertEqual(mode(3), mt5.ORDER_FILLING_IOC)
        self.assertEqual(mode(2), mt5.ORDER_FILLING_IOC)
        self.assertEqual(mode(1), mt5.ORDER_FILLING_FOK)
        self.assertIsNone(mode(0))
        self.assertEqual(mode(0, mt5.SYMBOL_TRADE_EXECUTION_INSTANT), mt5.ORDER_FILLING_RETURN)


class OpenTradeExecutionTest(BrokerTestCase):

    def test_records_real_fill_not_requested_values(self):
        filled = position(volume=0.08, price_open=1.1003)
        self.install(FakeMT5(
            positions_after_send=[filled],
            send=send_result(retcode=mt5.TRADE_RETCODE_DONE_PARTIAL),
        ))
        result = self.open()
        self.assertEqual(result.status, bc.STATUS_OPENED)
        self.assertEqual(result.ticket, 500)
        self.assertEqual(result.fill_price, 1.1003)
        self.assertEqual(result.filled_volume, 0.08)
        self.assertEqual(result.requested_price, TICK.ask)
        self.assertEqual(result.requested_volume, 0.10)
        self.assertAlmostEqual(result.risk_amount, (1.1003 - 1.0950) * 0.08 * RISK_PER_LOT_PER_PRICE)
        self.assertAlmostEqual(result.spread, 0.0002)

    def test_ticket_comes_from_deal_position_id(self):
        self.install(FakeMT5(
            positions_after_send=[position(ticket=500)],
            send=send_result(order=111),
        ))
        self.assertEqual(self.open().ticket, 500)

    def test_broker_rejection_opens_nothing(self):
        self.install(FakeMT5(send=send_result(retcode=mt5.TRADE_RETCODE_NO_MONEY, comment="no money")))
        result = self.open()
        self.assertEqual(result.status, bc.STATUS_REJECTED)
        self.assertEqual(result.ticket, 0)
        self.assertIn("order_send_10019", result.reason)

    def test_missing_stop_is_applied_after_fill(self):
        fake = self.install(FakeMT5(positions_after_send=[position(sl=0.0, tp=0.0)]))
        result = self.open()
        self.assertEqual(result.status, bc.STATUS_OPENED)
        self.assertEqual(fake.positions[0].sl, 1.0950)
        self.assertEqual(fake.positions[0].tp, 1.1100)

    def test_stop_that_cannot_be_applied_closes_the_position(self):
        fake = self.install(FakeMT5(positions_after_send=[position(sl=0.0)]))
        real_send = fake.order_send

        def refuse_sltp(request):
            if request["action"] == mt5.TRADE_ACTION_SLTP:
                return send_result(retcode=mt5.TRADE_RETCODE_INVALID_STOPS)
            return real_send(request)

        with mock.patch("MetaTrader5.order_send", side_effect=refuse_sltp):
            result = self.open()

        self.assertEqual(result.status, bc.STATUS_EMERGENCY_CLOSED)
        self.assertEqual(result.reason, "stop_loss_not_applied")
        self.assertEqual(result.ticket, 500)
        self.assertEqual(fake.positions, [])

    def test_stop_looser_than_authorized_is_tightened(self):
        fake = self.install(FakeMT5(positions_after_send=[position(sl=1.0900)]))
        result = self.open()
        self.assertEqual(result.status, bc.STATUS_OPENED)
        self.assertEqual(fake.positions[0].sl, 1.0950)

    def test_stop_looser_than_authorized_that_stays_closes_the_position(self):
        fake = self.install(FakeMT5(positions_after_send=[position(sl=1.0900)]))
        real_send = fake.order_send

        def refuse_sltp(request):
            if request["action"] == mt5.TRADE_ACTION_SLTP:
                return send_result(retcode=mt5.TRADE_RETCODE_INVALID_STOPS)
            return real_send(request)

        with mock.patch("MetaTrader5.order_send", side_effect=refuse_sltp):
            result = self.open()
        self.assertEqual(result.status, bc.STATUS_EMERGENCY_CLOSED)
        self.assertEqual(fake.positions, [])

    def test_stop_tighter_than_requested_is_kept(self):
        fake = self.install(FakeMT5(positions_after_send=[position(sl=1.0960)]))
        self.assertEqual(self.open().status, bc.STATUS_OPENED)
        self.assertEqual(fake.positions[0].sl, 1.0960)

    def test_failed_emergency_close_is_reported_as_unprotected(self):
        self.install(FakeMT5(positions_after_send=[position(sl=0.0)]))

        def refuse_everything_after_open(request):
            if request["action"] == mt5.TRADE_ACTION_DEAL and not request.get("position"):
                return send_result()
            return send_result(retcode=mt5.TRADE_RETCODE_REJECT)

        fake_positions = [position(sl=0.0)]
        with mock.patch("MetaTrader5.order_send", side_effect=refuse_everything_after_open), \
             mock.patch(
                 "MetaTrader5.positions_get",
                 side_effect=lambda ticket=None: tuple(fake_positions),
             ):
            result = self.open()
        self.assertEqual(result.status, bc.STATUS_UNPROTECTED)
        self.assertEqual(result.ticket, 500)

    def test_slippage_beyond_tolerance_closes_the_position(self):
        # Rischio di 80 contro un massimo di 60 + 10%
        fake = self.install(FakeMT5(positions_after_send=[position(price_open=1.1030)]))
        result = self.open(sl=1.0950)
        self.assertEqual(result.status, bc.STATUS_EMERGENCY_CLOSED)
        self.assertIn("fill_risk_80.00_over_limit_66.00", result.reason)
        self.assertEqual(fake.positions, [])

    def test_slippage_within_tolerance_is_kept(self):
        # Rischio di 56 contro un massimo di 52.5 + 10% = 57.75
        fake = self.install(FakeMT5(positions_after_send=[position(price_open=1.1006)]))
        result = self.open(sl=1.0950, max_risk=52.5)
        self.assertEqual(result.status, bc.STATUS_OPENED)
        self.assertEqual(len(fake.positions), 1)

    def test_timeout_finds_the_position_that_was_opened(self):
        fake = self.install(FakeMT5(
            positions_after_send=[position(ticket=700)],
            send=send_result(retcode=mt5.TRADE_RETCODE_TIMEOUT),
        ))
        result = self.open()
        self.assertEqual(result.status, bc.STATUS_OPENED)
        self.assertEqual(result.ticket, 700)
        self.assertEqual(len(fake.sent), 1)  # Mai reinviato

    def test_timeout_ignores_positions_known_before_sending(self):
        existing = position(ticket=600)
        fake = self.install(FakeMT5(
            positions_before=[existing],
            send=send_result(retcode=mt5.TRADE_RETCODE_TIMEOUT),
        ))
        result = self.open()
        self.assertEqual(result.status, bc.STATUS_REJECTED)
        self.assertIn("order_outcome_unknown", result.reason)
        self.assertEqual(len(fake.sent), 1)

    def test_no_answer_from_terminal_is_not_a_failure_if_position_exists(self):
        fake = FakeMT5(positions_after_send=[position(ticket=700)])
        fake.send_result = None
        real_send = fake.order_send

        def no_answer(request):
            real_send(request)
            return None

        self.install(fake)
        with mock.patch("MetaTrader5.order_send", side_effect=no_answer):
            result = self.open()
        self.assertEqual(result.ticket, 700)

    def test_fill_without_visible_position_stays_tracked(self):
        self.install(FakeMT5())
        result = self.open()
        self.assertEqual(result.status, bc.STATUS_UNVERIFIED)
        self.assertEqual(result.ticket, 500)


class EmergencyCloseTest(BrokerTestCase):

    def test_partial_close_is_repeated_until_flat(self):
        fake = self.install(FakeMT5(positions_before=[position(volume=0.10)]))
        calls = []

        def partial(request):
            calls.append(request["volume"])
            pos = fake.positions[0]
            pos.volume = round(pos.volume - 0.05, 2)
            if pos.volume <= 0:
                fake.positions.clear()
            return send_result(retcode=mt5.TRADE_RETCODE_DONE_PARTIAL)

        with mock.patch("MetaTrader5.order_send", side_effect=partial):
            self.assertTrue(bc.emergency_close(500, "test"))
        self.assertEqual(calls, [0.10, 0.05])

    def test_unreadable_positions_are_not_reported_as_closed(self):
        self.install(FakeMT5())
        with mock.patch("MetaTrader5.positions_get", return_value=None):
            self.assertFalse(bc.emergency_close(500, "test"))


class FetchPositionsTest(unittest.TestCase):

    def test_distinguishes_no_positions_from_no_answer(self):
        with mock.patch("MetaTrader5.positions_get", return_value=()):
            self.assertEqual(bc.fetch_positions(), [])
        with mock.patch("MetaTrader5.positions_get", return_value=None):
            self.assertIsNone(bc.fetch_positions())
            self.assertEqual(bc.get_positions(), [])

    def test_other_magic_numbers_are_excluded(self):
        other = SimpleNamespace(magic=MAGIC + 1, symbol="EURUSD")
        with mock.patch("MetaTrader5.positions_get", return_value=(other, position())):
            self.assertEqual([p.ticket for p in bc.fetch_positions()], [500])


def deal(ticket, entry, volume, price, profit=0.0, commission=0.0, swap=0.0, fee=0.0,
         when=1000, reason=mt5.DEAL_REASON_EXPERT):
    return SimpleNamespace(
        ticket=ticket, entry=entry, volume=volume, price=price, profit=profit,
        commission=commission, swap=swap, fee=fee, time=when, time_msc=when * 1000,
        reason=reason, symbol="EURUSD",
    )


class SummarizePositionTest(unittest.TestCase):

    def summarize(self, deals):
        with mock.patch("MetaTrader5.history_deals_get", return_value=deals):
            return bc.summarize_position(500)

    def test_net_includes_costs_of_every_deal(self):
        summary = self.summarize([
            deal(1, mt5.DEAL_ENTRY_IN, 0.10, 1.1000, commission=-0.50),
            deal(2, mt5.DEAL_ENTRY_OUT, 0.10, 1.1050, profit=50.0, commission=-0.50,
                 swap=-1.25, fee=-0.10, when=2000, reason=mt5.DEAL_REASON_TP),
        ])
        self.assertTrue(summary.is_closed)
        self.assertAlmostEqual(summary.net_profit, 47.65)
        self.assertEqual(summary.gross_profit, 50.0)
        self.assertEqual(summary.commission, -1.0)
        self.assertEqual(summary.close_reason, mt5.DEAL_REASON_TP)
        self.assertEqual(summary.open_time, 1000)
        self.assertEqual(summary.close_time, 2000)

    def test_partial_closes_are_aggregated_with_average_exit(self):
        summary = self.summarize([
            deal(1, mt5.DEAL_ENTRY_IN, 0.10, 1.1000),
            deal(3, mt5.DEAL_ENTRY_OUT, 0.06, 1.1100, profit=60.0, when=3000,
                 reason=mt5.DEAL_REASON_SL),
            deal(2, mt5.DEAL_ENTRY_OUT, 0.04, 1.1050, profit=20.0, when=2000,
                 reason=mt5.DEAL_REASON_CLIENT),
        ])
        self.assertTrue(summary.is_closed)
        self.assertAlmostEqual(summary.avg_exit_price, 1.1080)
        self.assertAlmostEqual(summary.net_profit, 80.0)
        self.assertEqual(summary.close_reason, mt5.DEAL_REASON_SL)
        self.assertEqual(summary.close_time, 3000)

    def test_partial_close_only_is_not_closed(self):
        summary = self.summarize([
            deal(1, mt5.DEAL_ENTRY_IN, 0.10, 1.1000),
            deal(2, mt5.DEAL_ENTRY_OUT, 0.04, 1.1050, profit=20.0),
        ])
        self.assertFalse(summary.is_closed)

    def test_float_noise_on_volumes_still_closes(self):
        summary = self.summarize([
            deal(1, mt5.DEAL_ENTRY_IN, 0.3, 1.1000),
            deal(2, mt5.DEAL_ENTRY_OUT, 0.1, 1.1050),
            deal(3, mt5.DEAL_ENTRY_OUT, 0.1, 1.1050),
            deal(4, mt5.DEAL_ENTRY_OUT, 0.1, 1.1050),
        ])
        self.assertTrue(summary.is_closed)

    def test_missing_history_is_unknown(self):
        self.assertIsNone(self.summarize(None))
        self.assertIsNone(self.summarize(()))
        self.assertIsNone(self.summarize([deal(2, mt5.DEAL_ENTRY_OUT, 0.1, 1.1)]))


class ServerOffsetTest(unittest.TestCase):

    def estimate(self, tick_times, now):
        ticks = iter(SimpleNamespace(time=t) if t is not None else None for t in tick_times)
        with mock.patch("MetaTrader5.symbol_info_tick", side_effect=lambda s: next(ticks)), \
             mock.patch.object(bc.config, "SYMBOLS", ["A"] * len(tick_times)), \
             mock.patch.object(bc.time, "time", return_value=now):
            return bc.estimate_server_offset()

    def test_fresh_tick_gives_rounded_offset(self):
        self.assertEqual(self.estimate([1_000_000 + 7200 - 3], 1_000_000), 7200)

    def test_uses_the_most_recent_symbol(self):
        self.assertEqual(self.estimate([None, 900_000, 1_000_000 + 10800], 1_000_000), 10800)

    def test_stale_tick_is_rejected(self):
        self.assertIsNone(self.estimate([1_000_000 - 900], 1_000_000))

    def test_implausible_offset_is_rejected(self):
        self.assertIsNone(self.estimate([1_000_000 - 3 * 86400], 1_000_000))

    def test_no_ticks(self):
        self.assertIsNone(self.estimate([None], 1_000_000))


if __name__ == "__main__":
    unittest.main()
