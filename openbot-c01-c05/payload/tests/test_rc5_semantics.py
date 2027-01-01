import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'runtime'))
import c05_semantics as sem


def sui_plan(**mmc_over):
    mmc = {'max_chase_level': 0.5880, 'min_remaining_r_ratio': 1.5, 'destination_level': 0.59}
    mmc.update(mmc_over)
    return {
        'entry_policy': {'region_low': 0.5763, 'region_high': 0.5805, 'intended_entry_price': 0.5775,
                         'missed_move_cancel': mmc},
        'stops_and_targets': {'invalidation_level': 0.5675, 'stop_level': 0.5675, 'target_levels': [0.5829, 0.5965]},
        'sizing_and_costs': {'order_type': 'limit', 'assumed_maker_bps': 2.0, 'assumed_taker_bps': 5.0,
                             'reference_notional_usd': 1000.0, 'max_dollar_risk_usd': 30.0},
    }


class DestinationSemantics(unittest.TestCase):
    def test_explicit_destination_not_tp1_or_furthest(self):
        d = sem.resolve_destination(sui_plan())
        self.assertEqual((d['status'], d['price']), ('ok', 0.59))

    def test_multiple_targets_without_designation_is_ambiguous(self):
        p = sui_plan(); del p['entry_policy']['missed_move_cancel']['destination_level']
        self.assertEqual(sem.resolve_destination(p)['status'], 'ambiguous')

    def test_single_target_unambiguous_and_ref_forms(self):
        p = sui_plan(); p['stops_and_targets']['target_levels'] = [0.59]
        del p['entry_policy']['missed_move_cancel']['destination_level']
        self.assertEqual(sem.resolve_destination(p)['price'], 0.59)
        p = sui_plan(destination_ref='target:1'); del p['entry_policy']['missed_move_cancel']['destination_level']
        self.assertEqual(sem.resolve_destination(p)['price'], 0.5965)
        p = sui_plan(destination_ref='primary_destination'); del p['entry_policy']['missed_move_cancel']['destination_level']
        self.assertEqual(sem.resolve_destination(p)['status'], 'ambiguous')


class RemainingOpportunity(unittest.TestCase):
    def test_resting_basis_uses_resting_price_and_maker_fee_not_tp1(self):
        p = sui_plan(destination_level=0.5965)
        ro = sem.remaining_opportunity(p, direction='long', current_price=0.5790)  # above resting 0.5775
        self.assertEqual(ro['basis'], 'resting_entry')
        self.assertAlmostEqual(ro['entry_price'], 0.5775)
        self.assertEqual(ro['costs']['entry_role'], 'maker')
        self.assertGreater(ro['r'], 1.5)  # (0.5965-0.5775)/0.01 = 1.9 gross

    def test_immediate_basis_when_marketable(self):
        p = sui_plan(destination_level=0.5965)
        ro = sem.remaining_opportunity(p, direction='long', current_price=0.5770)  # at/below limit => fills now
        self.assertEqual(ro['basis'], 'current_price')
        self.assertEqual(ro['costs']['entry_role'], 'taker')

    def test_resting_pullback_attractive_while_immediate_is_not(self):
        p = sui_plan(destination_level=0.5965)
        resting = sem.remaining_opportunity(p, direction='long', current_price=0.5900)
        forced_now = sem.remaining_opportunity({**p, 'entry_policy': {**p['entry_policy'], 'missed_move_cancel':
                                               {**p['entry_policy']['missed_move_cancel'], 'reference_price': 'current_price'}}},
                                               direction='long', current_price=0.5900)
        self.assertGreater(resting['r'], 1.5)
        self.assertLess(forced_now['r'], 1.5)

    def test_risk_uses_executable_stop_not_invalidation(self):
        p = sui_plan(destination_level=0.5965)
        p['stops_and_targets']['stop_level'] = 0.5655  # wider executable stop below invalidation
        wide = sem.remaining_opportunity(p, direction='long', current_price=0.5790)
        p['stops_and_targets']['stop_level'] = 0.5675
        tight = sem.remaining_opportunity(p, direction='long', current_price=0.5790)
        self.assertEqual(wide['stop_source'], 'stop_level')
        self.assertLess(wide['r'], tight['r'])

    def test_short_mirror(self):
        p = {'entry_policy': {'region_low': 99.0, 'region_high': 101.0, 'limit_price': 100.0,
                              'missed_move_cancel': {'destination_level': 94.0, 'min_remaining_r_ratio': 1.0}},
             'stops_and_targets': {'stop_level': 102.0, 'target_levels': [97.0, 94.0]},
             'sizing_and_costs': {'order_type': 'limit'}}
        ro = sem.remaining_opportunity(p, direction='short', current_price=99.5)
        self.assertEqual(ro['basis'], 'resting_entry')  # short sells limit at 100 above market 99.5
        self.assertGreater(ro['r'], 2.5)
        self.assertLess(ro['r'], 3.0)

    def test_unknown_never_cancels(self):
        p = sui_plan(); del p['entry_policy']['missed_move_cancel']['destination_level']
        g = sem.evaluate_missed_move_guard(p, direction='long', current_price=0.5790)
        self.assertIsNot(g['breached'], True)

    def test_open_position_uses_current_price_and_exit_cost_only(self):
        p = sui_plan(destination_level=0.5965)
        ro = sem.remaining_opportunity(p, direction='long', current_price=0.5800, open_position={'stop_level': 0.5700})
        self.assertEqual(ro['basis'], 'open_position')
        self.assertEqual(ro['stop_price'], 0.5700)


class MissedMoveGuard(unittest.TestCase):
    def test_resting_order_not_cancelled_when_price_runs_but_destination_unreached(self):
        p = sui_plan(destination_level=0.5965, max_chase_level=0.5990)
        g = sem.evaluate_missed_move_guard(p, direction='long', current_price=0.5880)
        self.assertFalse(g['breached'])

    def test_destination_reached_before_fill_is_missed_move(self):
        p = sui_plan(destination_level=0.5965, max_chase_level=0.6100)
        g = sem.evaluate_missed_move_guard(p, direction='long', current_price=0.5970)
        self.assertTrue(g['breached']); self.assertEqual(g['reason'], 'destination_reached_before_fill')

    def test_chase_boundary(self):
        g = sem.evaluate_missed_move_guard(sui_plan(destination_level=0.5965), direction='long', current_price=0.5890)
        self.assertTrue(g['breached']); self.assertEqual(g['reason'], 'max_chase_level_breached')

    def test_marketable_entry_below_min_r_is_missed(self):
        p = sui_plan(destination_level=0.5965, max_chase_level=0.6)
        p['entry_policy']['limit_price'] = 0.5900  # marketable limit well above current => immediate fill at current
        g = sem.evaluate_missed_move_guard(p, direction='long', current_price=0.5880)
        self.assertTrue(g['breached']); self.assertTrue(g['reason'].startswith('remaining_r_below_guard:current_price'))


class Consistency(unittest.TestCase):
    def codes(self, p, d='long'):
        return {i['code'] for i in sem.check_plan_consistency(p, direction=d) if i['severity'] == 'error'}

    def test_sui_inconsistent_requirement_detected_with_repair_hint(self):
        issues = sem.check_plan_consistency(sui_plan(), direction='long')
        codes = {i['code'] for i in issues}
        self.assertIn('min_remaining_r_unreachable_at_intended_entry', codes)
        hint = [i for i in issues if i['code'] == 'min_remaining_r_unreachable_at_intended_entry'][0]['repair_hint']
        self.assertIn('do not silently change the destination', hint)

    def test_sui_repaired_with_further_destination_passes(self):
        self.assertEqual(self.codes(sui_plan(destination_level=0.5965)), set())

    def test_valid_conditional_pullback_not_rejected(self):
        # far-away entry that has not developed yet is not an error
        self.assertEqual(self.codes(sui_plan(destination_level=0.5965)), set())

    def test_geometry_errors(self):
        p = sui_plan(destination_level=0.5965)
        p['stops_and_targets']['stop_level'] = 0.5900  # above long entry
        self.assertIn('stop_not_beyond_entry', self.codes(p))
        p = sui_plan(destination_level=0.5965); p['stops_and_targets']['target_levels'] = [0.5965, 0.5829]
        self.assertIn('targets_not_monotonic', self.codes(p))
        p = sui_plan(destination_level=0.5965); p['entry_policy']['intended_entry_price'] = 0.6
        self.assertIn('intended_entry_outside_core_region', self.codes(p))
        p = sui_plan(destination_level=0.5965); p['stops_and_targets']['target_allocations'] = [0.7, 0.7]
        self.assertIn('bad_target_allocations', self.codes(p))

    def test_ambiguous_destination_flagged(self):
        p = sui_plan(); del p['entry_policy']['missed_move_cancel']['destination_level']
        self.assertIn('destination_ambiguous', self.codes(p))

    def test_short_geometry(self):
        p = {'entry_policy': {'region_low': 99.0, 'region_high': 101.0, 'limit_price': 100.0,
                              'missed_move_cancel': {'destination_level': 94.0, 'min_remaining_r_ratio': 1.0, 'max_chase_level': 98.0}},
             'stops_and_targets': {'stop_level': 98.0, 'target_levels': [97.0, 94.0]},
             'sizing_and_costs': {'order_type': 'limit'}}
        self.assertIn('stop_not_beyond_entry', self.codes(p, 'short'))

    def test_risk_notional_consistency(self):
        p = sui_plan(destination_level=0.5965); p['sizing_and_costs']['max_dollar_risk_usd'] = 5.0
        self.assertIn('modeled_stop_loss_exceeds_max_dollar_risk', self.codes(p))


class ScenarioEconomics(unittest.TestCase):
    def test_weighted_partials_and_usd(self):
        e = sem.scenario_economics(direction='long', entry=100.0, stop=99.0, targets_=[101.0, 103.0],
                                   allocations=[0.5, 0.5], notional_usd=1000.0, entry_role='maker')
        self.assertAlmostEqual(e['gross_r'], 2.0)
        self.assertLess(e['net_r'], e['gross_r'])
        self.assertAlmostEqual(e['legs'][0]['gross_r'], 1.0)
        self.assertGreater(e['loss_at_stop_usd'], 10.0)

    def test_short_equals_long_mirror(self):
        a = sem.scenario_economics(direction='long', entry=100.0, stop=99.0, targets_=[102.0])
        b = sem.scenario_economics(direction='short', entry=100.0, stop=101.0, targets_=[98.0])
        self.assertAlmostEqual(a['gross_r'], b['gross_r'])


class Repricing(unittest.TestCase):
    def plan(self):
        p = sui_plan(destination_level=0.5965, max_chase_level=0.5880, min_remaining_r_ratio=1.0)
        p['entry_policy'].update(limit_price=0.5775, allow_elastic_repricing=True,
                                 elastic_tolerance={'bps': 10, 'rationale': 'x'})
        return p

    def test_explicit_limit_can_reprice_within_bound(self):
        r = sem.propose_reprice(
            self.plan(), direction='long', current_price=0.5810, working_limit=0.5775,
            tick_size=0.0001, best_bid=0.5809, best_ask=0.5811, bbo_fresh=True,
        )
        self.assertEqual(r['action'], 'reprice')
        self.assertLessEqual(r['new_limit'], r['bound'])
        self.assertLessEqual(r['bound'], 0.5880)
        self.assertLess(r['new_limit'], 0.5811)  # strictly passive below best_ask
        self.assertGreater(r['new_limit'], 0.5775)
        self.assertLessEqual(r['new_loss_usd'], r['max_dollar_risk_usd'] + 1e-6)

    def test_never_beyond_bound_reassess_instead(self):
        r = sem.propose_reprice(
            self.plan(), direction='long', current_price=0.5870, working_limit=0.5811,
            tick_size=0.0001, best_bid=0.5869, best_ask=0.5871, bbo_fresh=True,
        )
        self.assertIn(r['action'], ('reassess', 'hold'))
        if r['action'] == 'reprice':
            self.assertLessEqual(r['new_limit'], r['bound'])

    def test_not_authorized_holds(self):
        p = self.plan(); p['entry_policy']['allow_elastic_repricing'] = False
        self.assertEqual(sem.propose_reprice(p, direction='long', current_price=0.5810, working_limit=0.5775)['action'], 'hold')

    def test_short_reprice_downward_only_toward_bound(self):
        p = {'entry_policy': {'region_low': 99.0, 'region_high': 101.0, 'limit_price': 101.0, 'allow_elastic_repricing': True,
                              'elastic_tolerance': {'bps': 50, 'rationale': 'x'},
                              'missed_move_cancel': {'destination_level': 90.0, 'min_remaining_r_ratio': 1.0, 'max_chase_level': 97.0}},
             'stops_and_targets': {'stop_level': 104.0, 'target_levels': [90.0]}, 'sizing_and_costs': {'order_type': 'limit'}}
        r = sem.propose_reprice(
            p, direction='short', current_price=98.7, working_limit=101.0,
            tick_size=0.01, best_bid=98.68, best_ask=98.72, bbo_fresh=True,
        )
        self.assertEqual(r['action'], 'reprice')
        self.assertGreaterEqual(r['new_limit'], r['bound'])
        self.assertGreater(r['new_limit'], 98.68)  # strictly passive above best_bid


if __name__ == '__main__':
    unittest.main()
