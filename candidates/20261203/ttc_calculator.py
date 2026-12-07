"""시간 구간의 박스 팽창 추세를 사용하는 1차 실험 수정본.
SAFE는 현재 경보 근거 미충족이다. 충돌 경로/실제 안전을 판정하지 않는다.
"""
from collections import deque
import math
from statistics import median
import config
from ttc_legacy import TTCCalculator as LegacyTTCCalculator


class TTCCalculator(LegacyTTCCalculator):
    def __new__(cls, history_frames=5, mode=None):
        # 2026-11-18 - 기존 두 계산 모드를 보존하고 조기 접근 모드의 계산기를 분리하여 생성함.
        if (mode or getattr(config, 'TTC_MODE', 'legacy')) == 'approach':
            from early_approach import EarlyApproachCalculator
            return EarlyApproachCalculator(history_frames)
        return super().__new__(cls)

    def __init__(self, history_frames=5, mode=None):
        super().__init__(history_frames)
        self.mode = mode or getattr(config, 'TTC_MODE', 'legacy')
        if self.mode not in ('trend', 'legacy'):
            raise ValueError('TTC_MODE: trend 또는 legacy')
        self.window = float(getattr(config, 'TTC_TREND_WINDOW_SECONDS', .4))
        self.min_span = float(getattr(config, 'TTC_MIN_SPAN_SECONDS', .25))
        self.min_samples = int(getattr(config, 'TTC_MIN_SAMPLES', 6))
        self.min_quality = float(getattr(config, 'TTC_MIN_TREND_R2', .6))
        self.hold_seconds = float(getattr(config, 'TTC_UNCERTAIN_HOLD_SECONDS', .2))
        self.jump_ratio = float(getattr(config, 'TTC_SINGLE_STEP_RATIO', .35))
        self.track_height = float(getattr(config, 'MIN_TRACK_HEIGHT', 20))
        self.aspect_jump = float(getattr(config, 'TTC_MAX_ASPECT_RATIO_JUMP', 1.6))
        if not (0 < self.min_span <= self.window <= self.max_gap
                and 3 <= self.min_samples <= 60 and 0 < self.min_quality <= 1
                and 0 <= self.hold_seconds <= self.max_gap and self.jump_ratio > 0):
            raise ValueError('TTC 추세 설정 범위를 확인하세요.')
        if not all(math.isfinite(v) for v in (self.window, self.min_span,
                self.min_quality, self.hold_seconds, self.jump_ratio, self.track_height)):
            raise ValueError('TTC 설정값은 유한수여야 합니다.')
        self._warnings, self._pending_boxes, self._shapes, self._families = {}, {}, {}, {}

    def reset(self, track_id=None):
        super().reset(track_id)
        for name in ('_warnings', '_pending_boxes', '_shapes', '_families'):
            store = getattr(self, name, {})
            if track_id is None: store.clear()
            else: store.pop(track_id, None)

    def mark_missing(self, track_id):
        super().mark_missing(track_id)
        # 관측되지 않은 객체를 유지값으로 새 MAIN으로 만들지 않는다.
        self._warnings.pop(track_id, None)
        self._pending_boxes.pop(track_id, None)

    def _finish(self, ident, ttc, state, reason, **fields):
        self.last_reason[ident] = reason
        self.last_debug[ident].update(reason=reason, danger_streak=self.danger_streak[ident], **fields)
        return ttc, state

    def _uncertain(self, ident, now, reason, allow_hold=True):
        # 유지값의 시각은 갱신하지 않는다. 무효 관측만으로 무한 유지 불가.
        self.danger_streak[ident] = 0
        self.ttc_history[ident].clear()
        old = self._warnings.get(ident)
        if allow_hold and old and now-old[0] <= self.hold_seconds:
            return self._finish(ident, old[1], old[2], reason,
                                ttc_held=True, evidence_age_s=now-old[0])
        self._warnings.pop(ident, None)
        return self._finish(ident, math.inf, 'SAFE', reason, ttc_held=False)

    def update_and_get_fsm(self, track_id, current_w, current_h, current_y2, timestamp=None):
        if self.mode == 'legacy':
            return super().update_and_get_fsm(track_id,current_w,current_h,current_y2,timestamp)
        now = self.expire_tracks(timestamp)
        if not all(math.isfinite(x) for x in (current_w,current_h,current_y2)) or min(current_w,current_h)<=0:
            self.reset(track_id)
            return math.inf, 'SAFE'
        size = math.sqrt(current_w)*math.sqrt(current_h)
        shape = current_w/current_h
        if current_h < self.track_height:
            self.reset(track_id)
            return math.inf, 'SAFE'
        if track_id not in self.history:
            self.history[track_id] = deque(maxlen=60)
            self.ttc_history[track_id] = deque(maxlen=3)
            self.danger_streak[track_id] = 0
        h = self.history[track_id]
        previous = h[-1] if h else None
        self.last_debug[track_id] = dict(size_px=size, raw_valid=False,
            ttc_held=False, evidence_age_s=None, observation_valid=False)
        sample = (now,size,current_y2)
        if previous and now<=previous[0]:
            h.clear(); h.append(sample)
            self._shapes[track_id] = shape
            self._pending_boxes.pop(track_id,None)
            return self._uncertain(track_id,now,'NON_INCREASING_TIME',False)
        if previous:
            ratio = size/previous[1]
            aspect_ratio = shape/self._shapes.get(track_id,shape)
            # 구간 전체 20% 제한 대신, 단일 관측의 급변만 격리.
            jump = now-previous[0]<=.1 and not 1/(1+self.jump_ratio)<=ratio<=1+self.jump_ratio
            jump = jump or not 1/self.aspect_jump <= aspect_ratio <= self.aspect_jump
            self.last_debug[track_id].update(recent_delta_size_px=size-previous[1])
            if jump:
                pending = self._pending_boxes.get(track_id)
                if (pending and 0<now-pending[0][0]<=.15
                        and abs(math.log(size/pending[0][1]))<math.log(1.15)
                        and abs(math.log(shape/pending[1]))<math.log(1.2)):
                    h.clear(); h.append(pending[0]); h.append(sample)
                    self._shapes[track_id] = shape
                    self._pending_boxes.pop(track_id,None)
                    return self._uncertain(track_id,now,'BOX_REBASE',False)
                self._pending_boxes[track_id] = (sample,shape)
                return self._uncertain(track_id,now,'BOX_JUMP')
        self._pending_boxes.pop(track_id,None)
        self._shapes[track_id] = shape
        h.append(sample)
        while len(h)>1 and now-h[0][0]>self.window: h.popleft()
        span = now-h[0][0]
        self.last_debug[track_id].update(observation_valid=True,sample_count=len(h),
            window_dt_s=span,delta_size_px=size-h[0][1],delta_y2_px=current_y2-h[0][2],
            growth_ratio=size/h[0][1]-1)
        if len(h)<self.min_samples or span<self.min_span:
            return self._uncertain(track_id,now,'TREND_WARMUP',False)
        # 시간차가 너무 작은 쌍을 제외한 Theil–Sen slope. 최대60관측으로 유계.
        points = [(t-h[0][0],s) for t,s,_ in h]
        slopes = [(b[1]-a[1])/(b[0]-a[0]) for j,a in enumerate(points)
                  for b in points[j+1:] if b[0]-a[0]>=.05]
        slope = median(slopes)
        intercept = median([s-slope*t for t,s in points])
        mean_size = sum(s for _,s in points)/len(points)
        total = sum((s-mean_size)**2 for _,s in points)
        residual = sum((s-(intercept+slope*t))**2 for t,s in points)
        quality = max(0.,1-residual/total) if total>1e-9 else 0.
        self.last_debug[track_id].update(expansion_px_s=slope,trend_r2=quality,
            candidate_ttc_s=size/slope if slope>0 else None)
        if current_h < config.MIN_BOX_HEIGHT:
            return self._uncertain(track_id,now,'OBSERVING_SMALL',False)
        if slope<=0 and quality>=self.min_quality:
            return self._uncertain(track_id,now,'RECEDING_TREND',False)
        if slope<=0 or quality<self.min_quality:
            return self._uncertain(track_id,now,'UNSTABLE_TREND')
        raw = size/slope
        self.ttc_history[track_id].append(raw)
        smooth = median(self.ttc_history[track_id])
        self.last_debug[track_id].update(raw_valid=True,raw_ttc_s=raw,smoothed_ttc_s=smooth)
        if raw<=self.danger_threshold and smooth<=self.danger_threshold:
            self.danger_streak[track_id] += 1
            state = 'DANGER' if self.danger_streak[track_id]>=self.required_streak else 'CAUTION'
            reason = 'DANGER_CONFIRMED' if state=='DANGER' else 'DANGER_PENDING'
        else:
            self.danger_streak[track_id] = 0
            state = 'CAUTION' if max(raw,smooth)<=self.caution_threshold else 'SAFE'
            reason = 'CAUTION' if state=='CAUTION' else 'ABOVE_THRESHOLD'
        if state!='SAFE':
            self._warnings[track_id] = (now,smooth,state)
            return self._finish(track_id,smooth,state,reason,evidence_age_s=0.)
        self._warnings.pop(track_id,None)
        return self._finish(track_id,smooth,state,reason)
