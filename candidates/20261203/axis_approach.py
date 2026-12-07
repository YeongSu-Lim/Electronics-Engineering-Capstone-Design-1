"""2026-11-26 - 세로 잘림과 짧은 이륜차 박스 변형에서 현재 폭의 접근 근거를 검증함."""
from collections import deque
import math
from expansion_evidence import ExpansionEvidence


class AxisApproachEvidence:
    def __init__(self, config):
        self.enabled = bool(getattr(config, 'AXIS_APPROACH_ENABLED', False))
        self.window = float(getattr(config, 'AXIS_WINDOW_SECONDS', .5))
        self.span = float(getattr(config, 'AXIS_MIN_SPAN_SECONDS', .25))
        self.samples = int(getattr(config, 'AXIS_MIN_SAMPLES', 6))
        self.r2 = float(getattr(config, 'AXIS_MIN_R2', .9))
        self.growth = float(getattr(config, 'AXIS_MIN_GROWTH', .12))
        self.width = float(getattr(config, 'AXIS_MIN_WIDTH', 80.))
        self.recovery = float(getattr(config, 'AXIS_RECOVERY_SECONDS', .3))
        self.caution = float(config.THRESHOLD_CAUTION)
        if not (0 < self.span <= self.window <= .5 and 0 < self.recovery <= self.window
                and 4 <= self.samples <= 30 and .8 <= self.r2 <= 1
                and 0 < self.growth < 1 and 0 < self.width < config.WINDOW_WIDTH):
            raise ValueError('폭 접근 검증 설정을 확인하세요.')
        self.reset()

    def reset(self, ident=None):
        if ident is None:
            self.history, self.previous, self.witness, self.deformed = {}, {}, {}, {}
        else:
            for store in (self.history, self.previous, self.witness, self.deformed):
                store.pop(ident, None)

    def observe(self, ident, cls, box, now, vertical, horizontal, relinked=False):
        for key, (last, _, _) in list(self.previous.items()):
            if not 0 <= now-last <= self.window:
                self.reset(key)
        diag = dict(axis_valid=False, axis_reason='AXIS_DISABLED', axis_mode='',
                    axis_ttc_s=None, axis_samples=0, axis_span_s=0., axis_width_r2=None)
        if not self.enabled:
            return {}, diag
        if cls not in (1, 2, 3, 5, 7) or not all(math.isfinite(v) for v in (*box, now)):
            self.reset(ident)
            diag['axis_reason'] = 'AXIS_CLASS_OR_INPUT'
            return {}, diag
        x1, y1, x2, y2 = box
        w, h = x2-x1, y2-y1
        previous = self.previous.get(ident)
        if min(w, h) <= 0 or horizontal:
            self.reset(ident)
            diag['axis_reason'] = 'AXIS_HORIZONTAL_CLIP' if horizontal else 'AXIS_INVALID_BOX'
            return {}, diag
        group = 'TWO_WHEELER' if cls in (1, 3) else 'VEHICLE'
        if previous:
            last, old, old_group = previous
            ow, oh = old[2]-old[0], old[3]-old[1]
            distance = math.hypot(x1+x2-old[0]-old[2], y1+y2-old[1]-old[3])/2/max(math.hypot(w,h),math.hypot(ow,oh))
            if now <= last or old_group != group or distance > .5 or not 1/1.5 <= w/ow <= 1.5:
                self.reset(ident)
                previous = None
        self.previous[ident] = (now, box, group)
        hist = self.history.setdefault(ident, deque(maxlen=30))
        while hist and now-hist[0][0] > self.window:
            hist.popleft()
        witness = self.witness.get(ident)
        # 2026-11-26 - 양축 접근 직후 축소된 이륜차 박스에서는 경고를 중단하고 짧은 재검증용 이력만 남김.
        recent_witness = witness is not None and 0 <= now-witness <= self.recovery
        if hist and cls in (1, 3) and recent_witness and not vertical:
            _, pw, ph = hist[-1]
            if (w < pw and h < ph) or (h < ph*.85 and w <= pw):
                self.deformed[ident] = now
                diag['axis_reason'] = 'AXIS_DEFORMED_NO_WARNING'
                return {}, diag
        hist.append((now, w, h))
        span = now-hist[0][0]
        diag.update(axis_samples=len(hist), axis_span_s=span, axis_reason='AXIS_WARMUP')
        if len(hist) < self.samples or span+1e-9 < self.span:
            return {}, diag
        sw, rw = ExpansionEvidence._trend([(t-hist[0][0], a) for t,a,_ in hist])
        sh, rh = ExpansionEvidence._trend([(t-hist[0][0], b) for t,_,b in hist])
        gw, gh = w/hist[0][1]-1, h/hist[0][2]-1
        width_valid = sw > 0 and rw >= self.r2 and gw >= self.growth and w > hist[-2][1] and w >= self.width
        diag['axis_width_r2'] = rw
        full = (not vertical and sw > 0 and sh > 0 and min(rw,rh) >= self.r2
                and min(gw,gh) > 0 and min(gw,gh)/max(gw,gh) >= .5
                and w > hist[-2][1] and h >= hist[-2][2]
                and max(w/sw,h/sh) <= self.caution)
        # 2026-11-26 - 복구 중인 관측으로 원래 접근 근거의 유효 시간을 연장하지 않도록 함.
        damaged = ident in self.deformed and 0 <= now-self.deformed[ident] <= self.recovery
        if full and not damaged:
            self.witness[ident] = now
        recovering = (cls in (1,3) and relinked and not vertical and damaged and recent_witness
                      and h >= hist[-2][2]*.9)
        valid = width_valid and (vertical or recovering)
        mode = 'WIDTH_VERTICAL' if vertical else 'WIDTH_RELINK_RECOVERY' if recovering else ''
        diag.update(axis_valid=valid, axis_mode=mode,
                    axis_reason='AXIS_CONFIRMED' if valid else 'AXIS_UNCONFIRMED',
                    axis_ttc_s=w/sw if valid else None)
        if not valid:
            return {}, diag
        return dict(fast_growth_valid=True, fast_growth_reason='AXIS_CONFIRMED',
                    fast_ttc_s=w/sw, fast_evidence_axis=mode, fast_growth_samples=len(hist),
                    fast_growth_span_s=span, fast_width_r2=rw, fast_height_r2=rh,
                    fast_width_growth=gw, fast_height_growth=gh, fast_recent_growth=True,
                    growth_window_source='AXIS', axis_recovery_confirmed=recovering), diag
