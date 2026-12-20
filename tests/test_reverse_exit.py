import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

from sim import engine as E, prompt as P
from web import live, markets


def replay(actions, bars, costs=None, *, allow_same_side_add=True):
    decisions = iter(actions)

    class Trader:
        def plan(self, _):
            return E.ZonePlan('震荡区间', 100, 90)

        def decide(self, _, state):
            return next(decisions, E.BarDecision('hold'))

    df = pd.DataFrame([(99, 100, 98, 99)] * 2 + bars,
                      columns=['open', 'high', 'low', 'close'])
    df['time'] = df.index * 900
    df['atr'] = 1.0
    runner = E.EpisodeRunner(
        Trader(), 'rev_test', use_ticks=False,
        costs=costs or E.ExecutionCosts(0, 0, 0),
        allow_same_side_add=allow_same_side_add,
    )
    runner.begin(df, 0)
    for j in range(1, len(df)):
        if runner.feed(df, j):
            break
    runner.finish_data_end()
    return runner


def buy_stop():
    return E.BarDecision('place_stop', 'buy', 100, 95, 105, 108)


def sell_stop():
    return E.BarDecision('place_stop', 'sell', 100, 105, 95, 92)


class ReverseExitTests(unittest.TestCase):
    def test_long_position_reverse_stop_sell_closes_without_reversing(self):
        # 多单 100 入场 / SL 95，持仓时下突破空单 98 -> 跌破 98 时直接在 98 反向平仓，不开空单
        runner = replay(
            [buy_stop(), E.BarDecision('place_stop', 'sell', 98, 101, 93, 90, reason='转弱破位')],
            [
                (99, 101, 98.5, 100),   # 成交多单 @ 100
                (100, 101, 99, 99.5),   # 决策：挂反向突破空单 @ 98
                (99.5, 99.8, 97, 97.5), # 触发 98 反向平仓
                (97.5, 98, 90, 91),     # 后续下跌不应触发任何新空单
            ],
        )
        ep = runner.ep
        self.assertTrue(runner.done)
        self.assertIsNone(runner.state.pending)
        self.assertEqual(ep.outcome, '反向平仓')
        self.assertAlmostEqual(ep.gross_R, -0.4)
        rev_step = ep.steps[3]
        self.assertTrue(rev_step['extra']['applied'])
        self.assertTrue(rev_step['extra']['reverse_exit'])
        self.assertEqual(rev_step['decision']['sl'], 0.0)
        self.assertEqual(rev_step['decision']['tp1'], 0.0)
        self.assertEqual(rev_step['decision']['tp2'], 0.0)
        # 确认只有一次 auto_exit，且没有第二次成交
        actions = [s['decision']['action'] for s in ep.steps if 'decision' in s]
        self.assertEqual(actions.count('filled'), 1)
        self.assertEqual(actions.count('auto_exit'), 1)
        self.assertEqual(ep.steps[-1]['extra']['exit'], 98.0)

    def test_long_reverse_stop_counterfactual_delta_R(self):
        # 不挂反向平仓单会在第 4 根触及原止损 95 (-1.0R)；挂 98 反向平仓只亏 -0.4R，delta_R = +0.6R
        runner = replay(
            [buy_stop(), E.BarDecision('place_stop', 'sell', 98, 101, 93, 90)],
            [
                (99, 101, 98.5, 100),
                (100, 101, 99, 99.5),
                (99.5, 99.8, 97, 97.5),
                (97.5, 98, 94, 94.5),
            ],
        )
        cf = runner.ep.steps[3]['extra']['counterfactual']
        self.assertAlmostEqual(cf['action_R'], -0.4)
        self.assertAlmostEqual(cf['hold_R'], -0.5)  # 仅走到第 3 根收盘 97.5 (-0.5R)
        self.assertAlmostEqual(cf['delta_R'], 0.1)

    def test_long_reverse_stop_gap_down_uses_open_price(self):
        # 跳空低开在 97（低于触发价 98、高于原止损 95）-> 按开盘价 97 成交，不能虚高按 98 成交
        runner = replay(
            [buy_stop(), E.BarDecision('place_stop', 'sell', 98, 101, 93, 90)],
            [
                (99, 101, 98.5, 100),
                (100, 101, 99, 99.5),
                (97.0, 97.5, 96.0, 96.5),
            ],
        )
        self.assertEqual(runner.ep.outcome, '反向平仓')
        self.assertEqual(runner.ep.steps[-1]['extra']['exit'], 97.0)
        self.assertAlmostEqual(runner.ep.gross_R, -0.6)

    def test_long_reverse_stop_below_original_sl_keeps_original_sl(self):
        # 反向突破单 93 比原止损 95 更远 -> 跌破 95 时先按原止损 95 出局，不放宽止损
        runner = replay(
            [buy_stop(), E.BarDecision('place_stop', 'sell', 93, 98, 88, 85)],
            [
                (99, 101, 98.5, 100),
                (100, 101, 99, 99.5),
                (99.5, 99.8, 92.0, 92.5),
            ],
        )
        self.assertEqual(runner.ep.outcome, '止损')
        self.assertEqual(runner.ep.steps[-1]['extra']['exit'], 95.0)
        self.assertAlmostEqual(runner.ep.gross_R, -1.0)

    def test_long_reverse_limit_sell_before_tp1_closes_full_position(self):
        # 多单持仓，上方阻力挂限价空单 103（低于 TP1=105）-> 涨到 103.5 时全仓在 103 反向平仓
        runner = replay(
            [buy_stop(), E.BarDecision('place_limit', 'sell', 103, 106, 98, 96)],
            [
                (99, 101, 98.5, 100),
                (100, 101.5, 99.5, 101),
                (101, 103.5, 100.5, 103),
            ],
        )
        self.assertEqual(runner.ep.outcome, '反向平仓')
        self.assertEqual(runner.ep.steps[-1]['extra']['exit'], 103.0)
        self.assertFalse(runner.ep.steps[-1]['extra']['half_closed'])
        self.assertAlmostEqual(runner.ep.gross_R, 0.6)

    def test_long_reverse_limit_sell_between_tp1_and_tp2(self):
        # 限价空单 107 介于 TP1(105) 与 TP2(108) 之间 -> 先 TP1 平半仓，再在 107 剩半仓反向平仓
        runner = replay(
            [buy_stop(), E.BarDecision('place_limit', 'sell', 107, 110, 102, 100)],
            [
                (99, 101, 98.5, 100),
                (100, 101.5, 99.5, 101),
                (101, 106, 100.5, 105.5),   # 触发 TP1=105 半仓
                (105.5, 107.5, 105, 107),   # 触发 107 反向平仓剩半仓
            ],
        )
        self.assertEqual(runner.ep.outcome, '反向平仓')
        self.assertTrue(runner.ep.steps[-1]['extra']['half_closed'])
        self.assertEqual(runner.ep.steps[-1]['extra']['exit'], 107.0)
        # 0.5 * (105-100)/5 + 0.5 * (107-100)/5 = 0.5 + 0.7 = 1.2R
        self.assertAlmostEqual(runner.ep.gross_R, 1.2)

    def test_short_position_reverse_stop_buy_and_limit_buy(self):
        # 空单 100 入场 / SL 105，持仓下突破多单 102 -> 涨到 102.5 时在 102 反向平仓，不开多单
        runner = replay(
            [sell_stop(), E.BarDecision('place_stop', 'buy', 102, 99, 107, 110)],
            [
                (101, 101.5, 99, 100),
                (100, 101, 99, 100.5),
                (100.5, 102.5, 100, 102),
            ],
        )
        self.assertEqual(runner.ep.outcome, '反向平仓')
        self.assertEqual(runner.ep.steps[-1]['extra']['exit'], 102.0)
        self.assertAlmostEqual(runner.ep.gross_R, -0.4)
        self.assertIsNone(runner.state.pending)

        # 空单 100 入场 / TP1 95，持仓下限价多单 97 -> 跌到 96.5 时在 97 反向平仓
        runner2 = replay(
            [sell_stop(), E.BarDecision('place_limit', 'buy', 97, 94, 102, 105)],
            [
                (101, 101.5, 99, 100),
                (100, 100.5, 98.5, 99),
                (99, 99.5, 96.5, 97),
            ],
        )
        self.assertEqual(runner2.ep.outcome, '反向平仓')
        self.assertEqual(runner2.ep.steps[-1]['extra']['exit'], 97.0)
        self.assertAlmostEqual(runner2.ep.gross_R, 0.6)

    def test_same_side_order_while_in_position_merges_equal_units(self):
        # 持多单时同向突破单触发 -> 等额合并，均价重算，原止损止盈共享
        runner = replay(
            [buy_stop(), E.BarDecision('place_stop', 'buy', 102, 97, 107, 110)],
            [
                (99, 101, 98.5, 100),
                (100, 101, 99, 100.5),
                (100.5, 103, 99, 102),
            ],
        )
        step = runner.ep.steps[3]
        self.assertTrue(step['extra']['applied'])
        self.assertFalse(step['extra']['reverse_exit'])
        self.assertIsNone(runner.state.pending)
        pos = runner.state.position
        self.assertEqual(pos.units, 2.0)
        self.assertAlmostEqual(pos.entry, 101.0)
        self.assertEqual((pos.sl, pos.tp1, pos.tp2), (95.0, 105.0, 108.0))
        self.assertAlmostEqual(runner.state.risk, 6.0)

    def test_same_side_add_can_be_disabled(self):
        runner = replay(
            [buy_stop(), E.BarDecision('place_stop', 'buy', 102, 97, 107, 110)],
            [
                (99, 101, 98.5, 100),
                (100, 101, 99, 100.5),
                (100.5, 103, 99, 102),
            ],
            allow_same_side_add=False,
        )
        step = runner.ep.steps[3]
        self.assertFalse(step['extra']['applied'])
        self.assertIn('同向加仓功能已关闭', step['decision']['reason'])
        self.assertIsNone(runner.state.pending)
        self.assertEqual(runner.state.position.units, 1.0)

    def test_disabling_add_keeps_reverse_exit_available(self):
        runner = replay(
            [buy_stop(), E.BarDecision('place_stop', 'sell', 98, 101, 93, 90)],
            [
                (99, 101, 98.5, 100),
                (100, 101, 99, 99.5),
                (99.5, 99.8, 97, 97.5),
            ],
            allow_same_side_add=False,
        )
        self.assertEqual(runner.ep.outcome, '反向平仓')
        self.assertEqual(runner.ep.steps[-1]['extra']['exit'], 98.0)

    def test_merged_add_keeps_shared_targets_and_scales_r_correctly(self):
        runner = replay(
            [buy_stop(), E.BarDecision('place_stop', 'buy', 102, 97, 107, 110)],
            [
                (99, 101, 98.5, 100),
                (100, 101, 99, 100.5),
                (100.5, 103, 99, 102),
                (102, 106, 100, 105.5),
                (105.5, 109, 104, 108),
            ],
        )
        self.assertEqual(runner.ep.outcome, '止盈')
        self.assertEqual(runner.ep.steps[-1]['extra']['exit'], 108.0)
        self.assertTrue(runner.ep.steps[-1]['extra']['half_closed'])
        self.assertAlmostEqual(runner.ep.gross_R, 11.0 / 12.0)
        self.assertAlmostEqual(runner.ep.net_R, 11.0 / 12.0)

    def test_add_is_rejected_after_tp1_half_closed(self):
        state = E.EpisodeState(
            position=E.Position(
                'buy', 100, 95, 105, 108,
                half_closed=True, initial_risk=5,
            ),
            risk=5,
        )
        dec = E.BarDecision('place_stop', 'buy', 106, 101, 110, 115, reason='继续走强')
        E._apply_decision(dec, state)
        self.assertIsNone(state.pending)
        self.assertIn('不再同向加仓', dec.reason)

    def test_tp1_clears_unfilled_same_side_add(self):
        runner = replay(
            [buy_stop(), E.BarDecision('place_stop', 'buy', 102, 97, 107, 110)],
            [
                (99, 101, 98.5, 100),
                (100, 101, 99, 100.5),
                (100, 106, 100, 105.5),
            ],
        )
        self.assertTrue(runner.state.position.half_closed)
        self.assertEqual(runner.state.position.units, 1.0)
        self.assertIsNone(runner.state.pending)

    def test_cancel_clears_reverse_exit_order(self):
        # 挂反向平仓单后撤单，再跌破 98 不再平仓，直到收盘超时平仓
        runner = replay(
            [buy_stop(), E.BarDecision('place_stop', 'sell', 98, 101, 93, 90), E.BarDecision('cancel')],
            [
                (99, 101, 98.5, 100),
                (100, 101, 99, 99.5),
                (99.5, 100.5, 99, 100),
                (100, 100.5, 97, 98.5),
            ],
        )
        self.assertEqual(runner.ep.outcome, '数据结束平仓')
        self.assertIsNone(runner.state.pending)
        self.assertAlmostEqual(runner.ep.gross_R, -0.3)

    def test_state_to_text_shows_reverse_exit_order(self):
        st = E.EpisodeState(
            pending=E.Order('stop', 'sell', 3691.5, 0.0, 0.0, 0.0),
            position=E.Position('buy', 3695.1, 3678.5, 3715.0, 3750.0, initial_risk=16.6),
            risk=16.6,
        )
        txt = P.state_to_text(st)
        self.assertIn('持仓: buy', txt)
        self.assertIn('已挂反向平仓单: stop sell 触发价3691.50', txt)

    def test_state_to_text_shows_same_side_add_and_units(self):
        st = E.EpisodeState(
            pending=E.Order('stop', 'buy', 3702.0, 3678.5, 3715.0, 3750.0),
            position=E.Position(
                'buy', 3695.1, 3678.5, 3715.0, 3750.0,
                initial_risk=16.6, units=2.0,
            ),
            risk=15.1,
        )
        txt = P.state_to_text(st)
        self.assertIn('合并批次=2', txt)
        self.assertIn('已挂同向加仓单: stop buy 入场3702.00', txt)

    def test_feishu_notifies_on_reverse_exit_order_half_exit_and_full_close(self):
        sent = []
        hook = 'https://open.feishu.cn/open-apis/bot/v2/hook/test-token'

        def fake_send(url, text):
            sent.append((url, text))
            return {'ok': True}

        class SyncThread:
            def __init__(self, target=None, args=(), kwargs=None, **_):
                self._target, self._args, self._kwargs = target, args, kwargs or {}

            def start(self):
                self._target(*self._args, **self._kwargs)

        eng = live.LiveEngine(symbol='XAUTUSDT', interval='15m', settings_path=None, heat_cache=None)
        eng.feishu_webhook_url = hook
        with patch.object(live, '_send_feishu_text', side_effect=fake_send), \
             patch.object(live.threading, 'Thread', SyncThread):
            # 1. 挂反向平仓单通知
            runner = replay(
                [buy_stop(), E.BarDecision('place_stop', 'sell', 98, 101, 93, 90, reason='破位保护')],
                [(99, 101, 98.5, 100), (100, 101, 99, 99.5)],
            )
            # 模拟停在刚挂反向单那一刻
            runner.done = False
            eng.runner = runner
            eng._notify_order(None)
            self.assertEqual(len(sent), 1)
            self.assertIn('【模拟反向平仓挂单】', sent[-1][1])
            self.assertIn('平仓触发价：98', sent[-1][1])

            # 2. TP1 半仓止盈通知
            runner_half = replay(
                [buy_stop()],
                [(99, 101, 98.5, 100), (100, 106, 99.5, 105.5)],
            )
            runner_half.done = False
            eng.runner = runner_half
            eng._notify_exit(False, False, 105.5)
            self.assertEqual(len(sent), 2)
            self.assertIn('【模拟半仓止盈提醒】', sent[-1][1])
            self.assertIn('TP1 平半仓：105', sent[-1][1])

            # 3. 整单反向平仓通知
            runner_close = replay(
                [buy_stop(), E.BarDecision('place_stop', 'sell', 98, 101, 93, 90)],
                [(99, 101, 98.5, 100), (100, 101, 99, 99.5), (99.5, 99.8, 97, 97.5)],
            )
            eng.runner = runner_close
            eng._notify_exit(False, False, 97.5)
            self.assertEqual(len(sent), 3)
            self.assertIn('【模拟平仓提醒】', sent[-1][1])
            self.assertIn('反向平仓', sent[-1][1])
            self.assertIn('平仓：98.0', sent[-1][1])
            self.assertIn('-0.40R', sent[-1][1])


class HeatAiAutoOffTests(unittest.TestCase):
    def test_pyramid_add_setting_persists_and_is_exposed_to_frontend(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / '.live_settings.json'
            eng = live.LiveEngine(symbol='XAUTUSDT', interval='15m', settings_path=cfg_path,
                                  heat_cache=None, source='binance_spot')
            self.assertTrue(eng.get_config()['pyramid_add'])
            self.assertTrue(eng._save_settings())
            res = eng.set_config({'pyramid_add': False})
            self.assertTrue(res['ok'])
            self.assertIn('同向加仓', res['changed'])
            self.assertFalse(res['config']['pyramid_add'])
            saved = json.loads(cfg_path.read_text(encoding='utf-8'))
            self.assertFalse(saved['pyramid_add'])

            restored = live.LiveEngine(symbol='XAUTUSDT', interval='15m', settings_path=cfg_path,
                                       heat_cache=None, source='binance_spot')
            self.assertFalse(restored.pyramid_add_enabled)
            self.assertFalse(restored.get_config()['pyramid_add'])

    def test_disabling_pyramid_add_cancels_pending_same_side_order(self):
        eng = live.LiveEngine(symbol='XAUTUSDT', interval='15m', settings_path=None, heat_cache=None)
        runner = replay(
            [buy_stop(), E.BarDecision('place_stop', 'buy', 102, 97, 107, 110)],
            [
                (99, 101, 98.5, 100),
                (100, 101, 99, 100.5),
            ],
        )
        self.assertEqual(runner.state.position.units, 1.0)
        self.assertIsNotNone(runner.state.pending)
        self.assertEqual(runner.state.pending.side, 'buy')
        runner.done = False
        eng.runner = runner
        eng.price = 100.5
        res = eng.set_config({'pyramid_add': False})
        self.assertTrue(res['ok'])
        self.assertIsNone(runner.state.pending)
        self.assertFalse(runner.allow_same_side_add)
        self.assertEqual(runner.state.position.units, 1.0)

    def test_multi_market_pyramid_add_setting_is_shared_and_persisted(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            single = root / '.live_settings.json'
            multi = root / '.multi_settings.json'
            single.write_text(json.dumps({
                'source': 'binance_spot', 'symbol': 'BTCUSDT',
                'interval': '15m', 'heat_ai': False,
            }), encoding='utf-8')
            with patch.object(live, 'LIVE_EP_DIR', root / 'episodes'), \
                 patch.object(live, 'LIVE_CARDS_DIR', root / 'cards'), \
                 patch.object(live.LiveEngine, 'start', Mock()), \
                 patch.object(live.LiveEngine, 'stop', Mock()):
                mgr = markets.MarketManager(multi, single_settings_path=single)
                self.assertTrue(mgr.engines['m1'].get_config()['pyramid_add'])
                result = mgr.set_config({'pyramid_add': False})
                self.assertTrue(result['ok'])
                self.assertFalse(result['config']['pyramid_add'])
                self.assertFalse(mgr.engines['m1'].pyramid_add_enabled)
                self.assertFalse(mgr.shared['pyramid_add'])
                saved = json.loads(multi.read_text(encoding='utf-8'))
                self.assertFalse(saved['pyramid_add'])

                restored = markets.MarketManager(multi, single_settings_path=single)
                self.assertFalse(restored.engines['m1'].pyramid_add_enabled)
                self.assertFalse(restored.engines['m1'].get_config()['pyramid_add'])

    def test_single_market_leaving_binance_turns_off_heat_ai(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / '.live_settings.json'
            eng = live.LiveEngine(symbol='XAUTUSDT', interval='15m', settings_path=cfg_path,
                                  heat_cache=None, source='binance_spot')
            self.assertTrue(eng.heat_ai_on)

            # 币安现货 -> 币安合约：仍属币安，保持开启
            with patch.object(live.F, 'price', return_value=100.0):
                res = eng.set_config({'source': 'binance'})
            self.assertTrue(res['ok'])
            self.assertTrue(eng.heat_ai_on)
            self.assertTrue(res['config']['heat_ai'])

            # 币安 -> TradingView：离开币安，自动关闭并存盘
            res2 = eng.set_config({'source': 'tradingview'})
            self.assertTrue(res2['ok'])
            self.assertFalse(eng.heat_ai_on)
            self.assertFalse(res2['config']['heat_ai'])
            saved = json.loads(cfg_path.read_text(encoding='utf-8'))
            self.assertFalse(saved['heat_ai'])

            # TradingView -> 币安现货：切回币安，自动重新打开并存盘
            res3 = eng.set_config({'source': 'binance_spot'})
            self.assertTrue(res3['ok'])
            self.assertTrue(eng.heat_ai_on)
            self.assertTrue(res3['config']['heat_ai'])
            saved = json.loads(cfg_path.read_text(encoding='utf-8'))
            self.assertTrue(saved['heat_ai'])

    def test_multi_market_leaving_binance_turns_off_heat_ai_and_rolls_back_on_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            single = root / '.live_settings.json'
            multi = root / '.multi_settings.json'
            single.write_text(json.dumps({'source': 'binance_spot', 'symbol': 'XAUTUSDT',
                                          'interval': '15m', 'heat_ai': True}), encoding='utf-8')
            with patch.object(live, 'LIVE_EP_DIR', root / 'episodes'), \
                 patch.object(live, 'LIVE_CARDS_DIR', root / 'cards'), \
                 patch.object(live.LiveEngine, 'start', Mock()), \
                 patch.object(live.LiveEngine, 'stop', Mock()):
                mgr = markets.MarketManager(multi, single_settings_path=single)
                self.assertTrue(mgr.engines['m1'].heat_ai_on)

                # 存盘失败时回滚，不误关 heat_ai
                with patch.object(mgr, '_save', side_effect=OSError('disk full')):
                    fail = mgr.set_config({'source': 'tradingview'})
                self.assertFalse(fail['ok'])
                self.assertTrue(mgr.engines['m1'].heat_ai_on)
                self.assertTrue(mgr.shared['heat_ai'])

                # 正常切到 MT5 -> 自动关闭并持久化
                ok = mgr.set_config({'source': 'mt5'})
                self.assertTrue(ok['ok'])
                self.assertFalse(mgr.engines['m1'].heat_ai_on)
                self.assertFalse(mgr.shared['heat_ai'])
                self.assertFalse(ok['config']['heat_ai'])
                saved = json.loads(multi.read_text(encoding='utf-8'))
                self.assertFalse(saved['heat_ai'])

                # 从 MT5 切回币安现货 -> 自动重新打开并持久化
                ok2 = mgr.set_config({'source': 'binance_spot'})
                self.assertTrue(ok2['ok'])
                self.assertTrue(mgr.engines['m1'].heat_ai_on)
                self.assertTrue(mgr.shared['heat_ai'])
                self.assertTrue(ok2['config']['heat_ai'])
                saved = json.loads(multi.read_text(encoding='utf-8'))
                self.assertTrue(saved['heat_ai'])


if __name__ == '__main__':
    unittest.main()
