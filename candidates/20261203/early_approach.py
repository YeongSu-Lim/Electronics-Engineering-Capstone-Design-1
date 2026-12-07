"""2026-11-18 - 기존 TTC 판단을 보존하고 원거리부터 쌓은 팽창 근거를 추가 판단에 사용함."""
from collections import deque
import math
from statistics import median
from types import SimpleNamespace
import config
from expansion_evidence import ExpansionEvidence
from track_continuity import TrackContinuity
from ttc_legacy import TTCCalculator as LegacyCalculator


class EarlyApproachCalculator(LegacyCalculator):
    mode = 'approach'

    def __init__(self, history_frames=5):
        super().__init__(history_frames)
        self.reference = LegacyCalculator(history_frames)
        self.expansion = ExpansionEvidence(config)
        self.continuity = TrackContinuity(config)
        self.confirmed_at = {}
        # 2026-11-22 - 짧은 구간의 박스 흔들림을 보완하도록 더 긴 구간에서도 동일한 양축 품질 기준을 검증함.
        sustained_config = SimpleNamespace(**{k:getattr(config,k) for k in dir(config) if k.isupper()})
        sustained_config.FAST_GROWTH_WINDOW_SECONDS = getattr(config, 'SUSTAINED_GROWTH_WINDOW_SECONDS', .5)
        sustained_config.FAST_GROWTH_MIN_SPAN_SECONDS = .25
        sustained_config.FAST_GROWTH_MIN_SAMPLES = 6
        self.sustained_expansion = ExpansionEvidence(sustained_config)

    def reset(self, track_id=None):
        super().reset(track_id)
        if hasattr(self, 'reference'):
            if hasattr(self, 'confirmed_at'):
                if track_id is None: self.confirmed_at.clear()
                else: self.confirmed_at.pop(track_id, None)
            self.reference.reset(track_id)
            self.expansion.reset(track_id)
            if hasattr(self, "sustained_expansion"):
                self.sustained_expansion.reset(track_id)
            if track_id is None and hasattr(self, "continuity"):
                self.continuity.reset()

    def mark_missing(self, track_id):
        # 2026-11-18 - 누락 시 경고 연속 근거를 끊고 관측 시각을 갱신하지 않은 크기 이력만 보존함.
        super().mark_missing(track_id)
        self.reference.mark_missing(track_id)
        self.confirmed_at.pop(track_id, None)

    def update_and_get_fsm(self, track_id, current_w, current_h, current_y2, timestamp=None,
                           warning_eligible=True, vertical_clipped=False, horizontal_clipped=False,
                           external_evidence=None):
        now = self.expire_tracks(timestamp)
        if not all(math.isfinite(v) for v in (current_w,current_h,current_y2)) or min(current_w,current_h)<=0:
            self.reset(track_id)
            return math.inf, 'SAFE'
        if current_h < config.MIN_TRACK_HEIGHT:
            self.reset(track_id)
            return math.inf, 'SAFE'
        ident = track_id
        size = math.sqrt(current_w)*math.sqrt(current_h)
        history = self.history.setdefault(ident, deque(maxlen=self.history_frames))
        previous = history[-1] if history else None
        if previous and now <= previous[0]:
            self.reset(ident)
            history = self.history.setdefault(ident, deque(maxlen=self.history_frames))
            previous = None
        history.append((now,size,current_y2))
        self.ttc_history.setdefault(ident, deque(maxlen=3))
        self.danger_streak.setdefault(ident, 0)

        # 2026-11-18 - 기존 경보 후보 조건을 만족하는 박스만 참조 계산기에 전달하여 원래 판단을 재현함.
        if warning_eligible:
            base_ttc, base_state = self.reference.update_and_get_fsm(ident,current_w,current_h,current_y2,timestamp)
            base_debug = dict(self.reference.last_debug.get(ident, {}))
            base_reason = self.reference.last_reason.get(ident, 'WARMUP')
        else:
            self.reference.reset(ident)
            base_ttc, base_state, base_debug, base_reason = math.inf, 'SAFE', {}, 'OBSERVING_SMALL'

        evidence = self.expansion.observe(ident,current_w,current_h,now,vertical_clipped,horizontal_clipped)
        sustained = self.sustained_expansion.observe(ident,current_w,current_h,now,vertical_clipped,horizontal_clipped)
        evidence['growth_window_source'] = 'FAST'
        if not evidence['fast_growth_valid'] and sustained['fast_growth_valid'] and not vertical_clipped and not horizontal_clipped:
            evidence = dict(sustained, growth_window_source='SUSTAINED')
        # 2026-11-25 - 현재 이륜차 관측에서 재검증된 장기 근거만 보조 경로에 사용함.
        if (not evidence['fast_growth_valid'] and external_evidence
                and external_evidence.get('fast_growth_valid') and not vertical_clipped and not horizontal_clipped):
            evidence = dict(external_evidence)
        # 2026-11-26 - 높이가 잘렸거나 재연결 직후 변형된 경우 검증된 현재 폭으로 별도 TTC를 계산함.
        axis_selected = bool(external_evidence and external_evidence.get('growth_window_source') == 'AXIS'
                             and external_evidence.get('fast_growth_valid') and not horizontal_clipped)
        if axis_selected:
            evidence = dict(external_evidence)
        bottom_pass = len(history)>1 and current_y2-history[0][2] > 0
        raw = evidence.get('fast_ttc_s')
        # 2026-11-18 - 상하 잘림 직후에는 하단 좌표 대신 직전 온전한 박스와 현재 폭의 접근 근거를 사용함.
        width_after_clip = evidence.get('fast_evidence_axis') in ('WIDTH_AFTER_CLIP', 'WIDTH_VERTICAL', 'WIDTH_RELINK_RECOVERY')
        valid = (evidence['fast_growth_valid'] and (bottom_pass or width_after_clip)
                 and raw is not None and math.isfinite(raw) and raw>0)
        early_state, early_ttc = 'SAFE', math.inf
        early_debug = {}
        if valid:
            self.ttc_history[ident].append(raw)
            early_ttc = median(self.ttc_history[ident])
            imminent = max(raw,early_ttc) <= self.danger_threshold
            self.danger_streak[ident] = self.danger_streak[ident]+1 if imminent else 0
            # 2026-11-25 - 직전 위험 객체의 측면 잘림 재검증에는 중복 확인 대기를 추가하지 않도록 함.
            confirmed_at = self.confirmed_at.get(ident)
            if (imminent and evidence.get('fast_evidence_axis') == 'HEIGHT_AFTER_SIDE_CLIP'
                    and confirmed_at is not None and 0 <= now-confirmed_at <= getattr(config, 'SIDE_CLIP_RECHECK_SECONDS', 0.)):
                self.danger_streak[ident] = max(self.danger_streak[ident], self.required_streak)
            # 2026-11-26 - 동일 이륜차의 짧은 재연결은 과거 접근 확인과 현재 폭 재검증이 모두 있을 때만 확인 대기를 재사용함.
            if imminent and axis_selected and evidence.get('axis_recovery_confirmed', False):
                self.danger_streak[ident] = max(self.danger_streak[ident], self.required_streak)
            early_state = ('DANGER' if self.danger_streak[ident]>=self.required_streak else 'CAUTION') if imminent else (
                'CAUTION' if max(raw,early_ttc)<=self.caution_threshold else 'SAFE')
            early_debug = dict(size_px=size, raw_valid=True, raw_ttc_s=raw,
                               smoothed_ttc_s=early_ttc, danger_streak=self.danger_streak[ident],
                               observation_valid=True, ttc_held=False,
                               bottom_motion_pass=bottom_pass, evidence_age_s=0.)
        else:
            self.ttc_history[ident].clear()
            self.danger_streak[ident] = 0

        # 2026-11-18 - 추가 근거가 기존 판단보다 높은 등급일 때만 조기 접근 결과를 채택함.
        rank = {'SAFE':0,'CAUTION':1,'DANGER':2}
        # 2026-11-26 - 세로 크기가 불완전한 경우 검증된 폭 TTC를 우선하여 기존 면적 TTC와 혼합 채택하지 않도록 함.
        choose_early = axis_selected or rank[early_state] > rank[base_state]
        state, ttc = (early_state,early_ttc) if choose_early else (base_state,base_ttc)
        reason = ('EARLY_DANGER_CONFIRMED' if early_state=='DANGER' else 'EARLY_APPROACH_PENDING') if choose_early else base_reason
        diag = early_debug if choose_early else base_debug
        diag.update(evidence, decision_source='AXIS' if axis_selected else 'EARLY' if choose_early else 'LEGACY',
                    legacy_state=base_state, legacy_ttc_s=base_ttc, legacy_reason=base_reason,
                    early_state=early_state, early_ttc_s=early_ttc,
                    early_bottom_bypass=valid and width_after_clip and not bottom_pass)
        self.last_debug[ident] = diag
        self.last_reason[ident] = reason
        if state == 'DANGER' and not vertical_clipped and not horizontal_clipped:
            self.confirmed_at[ident] = now
        return ttc,state
