"""Point-in-time empirical scoring; abstains when estimates cannot be supported."""
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from math import sqrt
from statistics import mean, stdev
from .contracts import SignalV1


def _wilson(successes, count, z=1.96):
    p = successes / count
    d = 1 + z*z/count
    return (p + z*z/(2*count) - z*sqrt((p*(1-p)+z*z/(4*count))/count))/d


def _pearson(a, b):
    if len(a) < 10:
        return None
    am, bm = mean(a), mean(b)
    den = sqrt(sum((v-am)**2 for v in a) * sum((v-bm)**2 for v in b))
    return sum((x-am)*(y-bm) for x, y in zip(a, b)) / den if den else None


class Engine:
    def __init__(self, store, settings):
        self.store, self.settings = store, settings

    def evaluate(self, now=None):
        now = now or datetime.now(timezone.utc)
        history = self.store.history(now)
        by_strategy = defaultdict(list)
        for row in history:
            if row['sample'] in ('live', 'out_of_sample'):
                by_strategy[row['strategy']].append(row)
        active = [SignalV1.model_validate(s) for s in self.store.active(now)]
        candidates, excluded = [], []
        for s in active:
            reasons = []
            context = self.store.market_context(s.symbol, now)
            if context and now - datetime.fromisoformat(context['observed_at'].replace('Z', '+00:00')) > timedelta(days=5):
                context = None
            liquidity = s.liquidity_usd or (context['liquidity_usd'] if context else None)
            regime = s.market_regime or (context['market_regime'] if context else None)
            rows = by_strategy[s.strategy][:500]
            if regime:
                rows = [r for r in rows if __import__('json').loads(r['payload']).get('market_regime') == regime]

            # Bootstrap (paper trading only, see config.py's bootstrap_mode):
            # a strategy with no track record yet trades on its own
            # self-reported edge/confidence instead of being excluded
            # outright, so real outcomes can accumulate for it. The instant
            # it has min_samples matured outcomes it falls through to the
            # fully statistically-calibrated path below like any other
            # strategy, whether or not bootstrap_mode is still on.
            bootstrapping = self.settings.bootstrap_mode and self.settings.trading_mode == 'paper' \
                and len(rows) < self.settings.min_samples
            # Only fully elapsed, independently observed outcomes are eligible.
            if not bootstrapping and len(rows) < self.settings.min_samples:
                reasons.append('insufficient_out_of_sample_history')
            if not self.store.available(s.strategy):
                reasons.append('strategy_unavailable')
            if s.action not in ('buy', 'sell'):
                reasons.append('non_entry_action')
            if s.estimated_cost is None or s.risk is None or s.risk <= 0:
                reasons.append('missing_cost_or_risk')
            if bootstrapping and s.expected_return is None:
                reasons.append('missing_cost_or_risk')
            if liquidity is None or liquidity < self.settings.min_liquidity_usd:
                reasons.append('unknown_or_low_liquidity')
            if reasons:
                excluded.append({'signal_id': s.signal_id, 'reasons': reasons})
                continue
            if bootstrapping:
                avg = s.expected_return
                lower_edge = avg - s.estimated_cost
                hit_bound = calibrated = s.confidence
                sample_count = len(rows)
                if calibrated < self.settings.min_confidence:
                    excluded.append({'signal_id': s.signal_id, 'reasons': ['below_calibrated_confidence_threshold']})
                    continue
                if lower_edge <= 0:
                    excluded.append({'signal_id': s.signal_id, 'reasons': ['nonpositive_conservative_net_edge']})
                    continue
            else:
                directional = [(1 if r['action'] == 'buy' else -1) * r['realized_return'] for r in rows if r['action'] in ('buy', 'sell')]
                if len(directional) < self.settings.min_samples:
                    excluded.append({'signal_id': s.signal_id, 'reasons': ['insufficient_directional_history']})
                    continue
                # Empirical mean, standard error and Wilson hit-rate bound; an
                # uncalibrated strategy confidence never becomes a probability.
                avg = mean(directional)
                sd = stdev(directional)
                se = sd / sqrt(len(directional))
                lower_edge = avg - 1.96 * se - s.estimated_cost
                hit_bound = _wilson(sum(v > 0 for v in directional), len(directional))
                # Calibration bins use historical emitted confidence and outcomes.
                bucket = [r for r in rows if abs(__import__('json').loads(r['payload'])['confidence'] - s.confidence) <= .1]
                if len(bucket) < self.settings.min_samples:
                    excluded.append({'signal_id': s.signal_id, 'reasons': ['uncalibrated_confidence_bin']})
                    continue
                calibrated = _wilson(sum((1 if r['action']=='buy' else -1)*r['realized_return'] > 0 for r in bucket), len(bucket))
                if calibrated < self.settings.min_confidence or hit_bound < self.settings.min_confidence:
                    excluded.append({'signal_id': s.signal_id, 'reasons': ['below_calibrated_confidence_threshold']})
                    continue
                if lower_edge <= 0:
                    excluded.append({'signal_id': s.signal_id, 'reasons': ['nonpositive_conservative_net_edge']})
                    continue
                sample_count = len(directional)
            horizon_vol = s.risk * sqrt(s.horizon_days / 252)
            if horizon_vol <= 0:
                excluded.append({'signal_id': s.signal_id, 'reasons': ['invalid_horizon_volatility']})
                continue
            freshness = max(0, 1 - (now-s.emitted_at).total_seconds() / (s.expires_at-s.emitted_at).total_seconds())
            score = lower_edge / horizon_vol * calibrated * freshness
            if score < self.settings.min_sharpe:
                excluded.append({'signal_id': s.signal_id, 'reasons': ['below_score_threshold']})
                continue
            candidates.append({'signal_id': s.signal_id, 'symbol': s.symbol, 'direction': s.action,
                'strategy': s.strategy, 'horizon_days': s.horizon_days, 'score': score,
                'calibrated_confidence_lower_bound': calibrated,
                'reliability_lower_bound': hit_bound, 'empirical_mean_return': avg,
                'conservative_net_edge': lower_edge, 'estimated_cost': s.estimated_cost,
                'liquidity_usd': liquidity, 'freshness': freshness,
                'expires_at': s.expires_at.isoformat(), 'market_regime': regime,
                'expected_return_claim': s.expected_return,
                'provenance': s.provenance, 'sample_count': sample_count,
                'bootstrap': bootstrapping})
        # Correlation uses matched historical symbol/date outcomes. Missing
        # overlap is treated conservatively as correlation unknown.
        vectors = defaultdict(dict)
        for strategy, rows in by_strategy.items():
            for row in rows:
                key = (row['symbol'], row['emitted_at'][:10])
                vectors[strategy][key] = (1 if row['action']=='buy' else -1)*row['realized_return']
        def correlated(a, b):
            common = sorted(vectors[a].keys() & vectors[b].keys())
            corr = _pearson([vectors[a][k] for k in common], [vectors[b][k] for k in common])
            return corr is None or abs(corr) >= self.settings.correlation_threshold
        groups = defaultdict(list)
        for c in candidates:
            groups[c['symbol']].append(c)
        opportunities = []
        all_conflicts = []
        for symbol, items in groups.items():
            buys = [c for c in items if c['direction']=='buy']
            sells = [c for c in items if c['direction']=='sell']
            conflicts = [{'signal_id': c['signal_id'], 'direction': c['direction'], 'strategy': c['strategy']}
                         for c in items] if buys and sells else []
            if conflicts:
                all_conflicts.append({'symbol': symbol, 'signals': conflicts, 'resolution': 'suppressed'})
                excluded.extend({'signal_id': c['signal_id'], 'reasons': ['contradictory_directions']} for c in items)
                continue
            # One representative from each correlation cluster; never sum
            # scores or confidence as if simultaneous strategies were independent.
            selected = []
            for c in sorted(items, key=lambda v: -v['score']):
                if any(correlated(c['strategy'], other['strategy']) for other in selected):
                    excluded.append({'signal_id': c['signal_id'], 'reasons': ['correlated_confirmation_not_counted']})
                else:
                    selected.append(c)
            leader = selected[0]
            opportunities.append({'symbol': symbol, 'direction': leader['direction'],
                'score': leader['score'], 'combined_confidence_lower_bound': leader['calibrated_confidence_lower_bound'],
                'bootstrap': leader['bootstrap'],
                'expires_at': min(c['expires_at'] for c in selected), 'contributions': selected,
                'conflicts': conflicts, 'explanation': 'Ranked by conservative observed net edge, horizon volatility, calibrated hit-rate bound and freshness; no capital decision.'})
        opportunities.sort(key=lambda x: (-x['score'], x['symbol']))
        result = {'contract_version': '1', 'as_of': now.isoformat(), 'opportunities': opportunities,
                  'excluded': excluded, 'conflicts': all_conflicts, 'method': 'matured live/out_of_sample outcomes; 95% mean and Wilson lower bounds'}
        self.store.save_snapshot(now, result)
        return result

    def evaluation(self, now=None):
        now = now or datetime.now(timezone.utc)
        rows = self.store.history(now)
        result = {}
        for strategy in sorted({r['strategy'] for r in rows}):
            sample = [r for r in rows if r['strategy'] == strategy and r['sample'] in ('live', 'out_of_sample')]
            vals = [(1 if r['action'] == 'buy' else -1) * r['realized_return'] for r in sample]
            recent, prior = vals[:100], vals[100:200]
            recent_hit = sum(v > 0 for v in recent)
            prior_hit = sum(v > 0 for v in prior)
            # A degradation alert requires disjoint rolling windows with a
            # material, statistically separated hit-rate change.
            degraded = (len(recent) >= 30 and len(prior) >= 30 and
                        _wilson(recent_hit, len(recent), z=-1.96) <
                        _wilson(prior_hit, len(prior)))
            result[strategy] = {
                'sample_count': len(vals),
                'out_of_sample_count': sum(r['sample'] == 'out_of_sample' for r in sample),
                'rolling_mean': mean(recent) if recent else None,
                'hit_rate': sum(v > 0 for v in vals) / len(vals) if vals else None,
                'hit_rate_lower_bound': _wilson(sum(v > 0 for v in vals), len(vals)) if vals else None,
                'prior_mean': mean(prior) if prior else None,
                'confidence_degradation_detected': degraded,
            }
        return {'as_of': now.isoformat(), 'strategies': result}
