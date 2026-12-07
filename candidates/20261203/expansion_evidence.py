"""2026-11-18 - 빠른 접근과 한쪽 축의 박스 변형을 구분하기 위한 팽창 근거를 계산함."""
from collections import deque
import math
from statistics import median


class ExpansionEvidence:
    def __init__(self, config):
        self.window = float(getattr(config, 'FAST_GROWTH_WINDOW_SECONDS', .35))
        self.min_span = float(getattr(config, 'FAST_GROWTH_MIN_SPAN_SECONDS', .15))
        self.min_samples = int(getattr(config, 'FAST_GROWTH_MIN_SAMPLES', 4))
        self.min_r2 = float(getattr(config, 'FAST_GROWTH_MIN_R2', .8))
        self.max_step = float(getattr(config, 'TTC_SINGLE_STEP_RATIO', .35))
        self.balance = float(getattr(config, 'FAST_GROWTH_AXIS_BALANCE', .5))
        self.max_gap = float(getattr(config, 'TTC_MAX_GAP_SECONDS', .5))
        self.side_recheck = float(getattr(config, 'SIDE_CLIP_RECHECK_SECONDS', 0.))
        self.side_r2 = float(getattr(config, 'SIDE_CLIP_MIN_HEIGHT_R2', .9))
        if not (0 <= self.side_recheck <= self.window and .8 <= self.side_r2 <= 1):
            raise ValueError('측면 잘림 재검증 설정을 확인하세요.')
        if not (0 < self.min_span <= self.window <= self.max_gap
                and 3 <= self.min_samples <= 60 and 0 < self.min_r2 <= 1
                and 0 < self.balance <= 1 and 0 < self.max_step < math.inf):
            raise ValueError('빠른 팽창 검증 설정값을 확인하세요.')
        self.samples, self.last, self.full_evidence = {}, {}, {}

    def reset(self, ident=None):
        for store in (self.samples, self.last, self.full_evidence):
            if ident is None:
                store.clear()
            else:
                store.pop(ident, None)

    @staticmethod
    def _trend(points):
        slopes = [(b[1]-a[1])/(b[0]-a[0]) for i,a in enumerate(points)
                  for b in points[i+1:] if b[0]-a[0] >= .04]
        if not slopes:
            return 0., 0.
        slope = median(slopes)
        intercept = median([v-slope*t for t,v in points])
        mean = sum(v for _,v in points)/len(points)
        total = sum((v-mean)**2 for _,v in points)
        residual = sum((v-intercept-slope*t)**2 for t,v in points)
        return slope, max(0., 1.-residual/total) if total > 1e-9 else 0.

    def observe(self, ident, width, height, now, vertical_clipped=False, horizontal_clipped=False):
        diag = dict(fast_growth_valid=False, fast_growth_reason='FAST_WARMUP')
        if not all(math.isfinite(v) for v in (width,height,now)) or min(width,height) <= 0:
            self.reset(ident)
            return diag
        h = self.samples.setdefault(ident, deque(maxlen=60))
        if h and (now <= h[-1][0] or now-h[-1][0] > self.max_gap):
            h.clear()
            self.full_evidence.pop(ident, None)
        if h:
            step = math.sqrt(width*height/(h[-1][1]*h[-1][2]))
            if not 1./(1.+self.max_step) <= step <= 1.+self.max_step:
                h.clear()
                self.full_evidence.pop(ident, None)
        h.append((now,width,height))
        while len(h)>1 and now-h[0][0]>self.window:
            h.popleft()
        span = now-h[0][0]
        diag.update(fast_growth_samples=len(h), fast_growth_span_s=span)
        if len(h) >= self.min_samples and span+1e-9 >= self.min_span:
            sw,rw = self._trend([(t-h[0][0],w) for t,w,_ in h])
            sh,rh = self._trend([(t-h[0][0],v) for t,_,v in h])
            gw,gh = width/h[0][1]-1., height/h[0][2]-1.
            balanced = (min(gw,gh)>0 and min(gw,gh)/max(gw,gh)>=self.balance)
            recent_w = width > h[-2][1]
            recent_h = height >= h[-2][2]
            full_valid = (sw>0 and sh>0 and min(rw,rh)>=self.min_r2 and balanced
                          and recent_w and recent_h and not horizontal_clipped and not vertical_clipped)
            if full_valid:
                self.full_evidence[ident] = now
            # 2026-11-18 - 온전한 박스에서 확인한 접근 직후 상하가 잘리면 신뢰 가능한 폭 추세로 재검증함.
            witness = self.full_evidence.get(ident)
            width_valid = (vertical_clipped and not horizontal_clipped and recent_w
                           and sw>0 and rw>=self.min_r2 and gw>0
                           and witness is not None and 0<=now-witness<=self.window)
            # 2026-11-25 - 직전 양축 접근 증거가 있을 때만 측면 잘림을 현재 높이 추세로 재검증함.
            height_valid = (horizontal_clipped and not vertical_clipped and recent_h
                            and height > h[-2][2] and sh > 0 and rh >= self.side_r2 and gh > 0
                            and witness is not None and 0 <= now-witness <= self.side_recheck
                            and self.side_recheck > 0)
            valid = full_valid or width_valid or height_valid
            diag.update(fast_growth_valid=valid,
                        fast_growth_reason='FAST_EXPANSION_CONFIRMED' if valid else 'FAST_EXPANSION_UNSTABLE',
                        fast_width_r2=rw, fast_height_r2=rh,
                        fast_width_growth=gw, fast_height_growth=gh,
                        fast_ttc_s=(height/sh if height_valid else width/sw if width_valid else max(width/sw, height/sh)) if valid else None,
                        fast_evidence_axis=('HEIGHT_AFTER_SIDE_CLIP' if height_valid else
                                            'WIDTH_AFTER_CLIP' if width_valid else 'BOTH_AXES'),
                        fast_recent_growth=height_valid or (recent_w and (recent_h or width_valid)))
        self.last[ident] = diag
        return diag
