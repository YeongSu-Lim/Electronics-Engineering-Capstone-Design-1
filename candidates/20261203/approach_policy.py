"""2026-11-27 - 현재 접근 근거를 검증하며 짧은 관측 누락과 위험 경계의 판단 단절을 보완함."""
from collections import deque
from dataclasses import replace
import math
from observation_guard import ObservationGuard
from two_wheeler_evidence import TwoWheelerEvidence
from axis_approach import AxisApproachEvidence


class ApproachPolicy:
    def __init__(self, config):
        self.observation_guard = ObservationGuard(config)
        self.two_wheeler_evidence = TwoWheelerEvidence(config)
        self.axis_evidence = AxisApproachEvidence(config)
        self.required = config.APPROACH_CONFIRM_SAMPLES
        self.min_span = config.APPROACH_CONFIRM_SECONDS
        self.max_gap = config.TTC_MAX_GAP_SECONDS
        self.danger = config.THRESHOLD_DANGER
        self.caution = config.THRESHOLD_CAUTION
        self.window = getattr(config, 'APPROACH_EVIDENCE_WINDOW_SECONDS', .5)
        self.bridge = getattr(config, 'APPROACH_EVIDENCE_GAP_SECONDS', .2)
        self.release = getattr(config, 'APPROACH_DANGER_RELEASE_TTC', 2.5)
        self.smooth_limit = getattr(config, 'APPROACH_SMOOTH_LAG_TTC', 2.3)
        # 2026-12-02 - 두 축의 팽창이 검증된 차량에 한해 TTC 평활 지연 허용 상한을 별도로 설정함.
        self.dual_limit = getattr(config, 'APPROACH_DUAL_LAG_MAX_TTC', self.smooth_limit)
        self.low_span = getattr(config, 'APPROACH_LOW_TTC_MIN_SPAN_SECONDS', .1)
        if (not isinstance(self.required, int) or self.required < 2
                or not 0 <= self.min_span <= self.bridge <= self.window <= self.max_gap < math.inf
                or not 0 < self.danger <= self.smooth_limit <= self.release <= self.caution < math.inf
                or not self.smooth_limit <= self.dual_limit <= self.caution
                or not 0 < self.low_span <= self.window):
            raise ValueError('접근 확인 설정을 확인하세요.')
        self.reset()

    def reset(self, ident=None):
        if ident is None:
            self.evidence = {}
            self.samples = {}
            self.kinds = {}
            self.danger_at = {}
            self.interrupted = set()
            self.observation_guard.reset()
            self.two_wheeler_evidence.reset()
            self.axis_evidence.reset()
        else:
            for mapping in (self.evidence, self.samples, self.kinds, self.danger_at):
                mapping.pop(ident, None)
            self.interrupted.discard(ident)

    def finish_frame(self, observed, timestamp=None):
        # 2026-11-27 - 누락 프레임에는 출력 없이 차량의 유효 접근 이력만 제한 시간 동안 보존함.
        for ident, (_, last, _) in list(self.evidence.items()):
            if (timestamp is not None and (timestamp < last or timestamp-last > self.bridge)
                    or ident not in observed and (timestamp is None or self.kinds.get(ident) != 'vehicle')):
                self.reset(ident)
            elif ident not in observed:
                self.interrupted.add(ident)

    def apply(self, target, timestamp, debug):
        ident = target.track_id
        kind = 'vehicle' if target.label in ('car', 'truck', 'bus', 'motorcycle', 'bicycle') else target.label
        vehicle = kind == 'vehicle'
        previous = self.evidence.get(ident)
        if (self.kinds.get(ident, kind) != kind or debug.get('observation_reset', False)
                or previous and not 0 < timestamp-previous[1] <= (self.bridge if vehicle else self.max_gap)):
            self.reset(ident)
        diag = dict(ttc_state=target.state, ttc_reason=target.reason,
                    approach_samples=0, approach_span_s=0., approach_confirmed=False,
                    approach_recovered=False, approach_hysteresis=False,
                    approach_smooth_lag=False)
        raw = debug.get('raw_ttc_s')
        smooth = debug.get('smoothed_ttc_s')
        valid = (debug.get('raw_valid', False) and not debug.get('ttc_held', False)
                 and all(isinstance(v, (int, float)) and math.isfinite(v) and v > 0
                         for v in (raw, smooth))
                 and max(raw, smooth) <= self.caution)
        if not valid:
            # 2026-11-27 - 일시적인 근거 부족은 출력에서 제외하고 장기 공백 및 비접근 근거는 초기화함.
            soft = target.reason in ('NO_RECENT_EXPANSION', 'GROWTH_FILTER', 'APPROACH_GATE_FAILED', 'WARMUP')
            if not vehicle or not soft or debug.get('ttc_held', False):
                self.reset(ident)
            elif ident in self.evidence:
                self.interrupted.add(ident)
            return replace(target, state='SAFE'), diag
        # 2026-11-26 - 수평 잘림이 없고 현재 폭 접근을 검증한 경우에만 별도 경로의 위험 후보를 허용함.
        if (debug.get('clip_guard_applied', False) and not debug.get('clip_evidence_valid', True)
                and not (debug.get('axis_valid', False) and debug.get('decision_source') == 'AXIS'
                         and not debug.get('clip_horizontal', False))):
            self.reset(ident)
            return replace(target, state='CAUTION', reason=debug.get('clip_reason', 'CLIP_UNCERTAIN')), diag
        previous = self.evidence.get(ident)
        first, count = (previous[0], previous[2]+1) if previous else (timestamp, 1)
        history = self.samples.setdefault(ident, deque(maxlen=60))
        history.append((timestamp, raw))
        while history and timestamp-history[0][0] > self.window:
            history.popleft()
        if vehicle:
            first, count = history[0][0], len(history)
        self.evidence[ident] = (first, timestamp, count)
        self.kinds[ident] = kind
        span = timestamp-first
        confirmed = count >= self.required and span+1e-9 >= self.min_span
        confirmed = confirmed or (target.state == 'DANGER' and not debug.get('clip_guard_applied', False))
        imminent = max(raw, smooth) <= self.danger
        # 2026-11-27 - 서로 다른 시각의 낮은 TTC가 반복될 때만 평활값의 제한된 지연을 보완함.
        lows = [t for t, value in history if value <= self.danger]
        lag = (vehicle and confirmed and raw <= self.danger and smooth <= self.smooth_limit
               and len(lows) >= 2 and lows[-1]-lows[0]+1e-9 >= self.low_span)
        # 2026-11-27 - 현재 접근 근거가 유효한 직전 위험 객체에만 별도 해제 경계를 적용함.
        last_danger = self.danger_at.get(ident)
        hysteresis = (vehicle and confirmed and last_danger is not None
                      and 0 < timestamp-last_danger <= self.bridge
                      and max(raw, smooth) <= self.release)
        # 2026-12-02 - 잘리지 않은 차량의 두 축 팽창과 하단 이동 및 반복된 낮은 TTC가 겹칠 때 첫 위험 판정을 보완함.
        dual_lag = (vehicle and confirmed and raw <= self.danger
                    and self.smooth_limit < smooth <= self.dual_limit
                    and len(lows) >= 2 and lows[-1]-lows[0]+1e-9 >= self.low_span
                    and debug.get('fast_growth_valid') and debug.get('fast_evidence_axis') == 'BOTH_AXES'
                    and debug.get('bottom_motion_pass') and not debug.get('clip_horizontal')
                    and not debug.get('clip_vertical') and not debug.get('observation_reset'))
        state = 'DANGER' if confirmed and (imminent or lag or dual_lag or hysteresis) else 'CAUTION'
        if state == 'DANGER':
            self.danger_at[ident] = timestamp
        else:
            self.danger_at.pop(ident, None)
        diag.update(approach_samples=count, approach_span_s=span, approach_confirmed=confirmed,
                    approach_recovered=bool(previous and ident in self.interrupted),
                    approach_hysteresis=bool(state == 'DANGER' and not imminent and not lag and not dual_lag and hysteresis),
                    approach_smooth_lag=bool(state == 'DANGER' and not imminent and (lag or dual_lag)))
        self.interrupted.discard(ident)
        reason = ('APPROACH_DANGER_DUAL_LAG' if dual_lag else
                  'APPROACH_DANGER_HYSTERESIS' if diag['approach_hysteresis'] else
                  'APPROACH_DANGER_SMOOTH_LAG' if diag['approach_smooth_lag'] else
                  'APPROACH_CONFIRMED_DANGER' if state == 'DANGER' else
                  'APPROACH_PENDING' if not confirmed else 'APPROACH_ARMED')
        return replace(target, state=state, reason=reason), diag
