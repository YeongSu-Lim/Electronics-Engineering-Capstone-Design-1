"""2026-11-25 - 이륜차 크기 관측을 제한된 시간 동안 보존하고 현재 프레임에서만 접근을 검증함."""
import math
from statistics import median
from types import SimpleNamespace
from expansion_evidence import ExpansionEvidence
from detection_postprocess import iou


class TwoWheelerEvidence:
    def __init__(self, config):
        settings = SimpleNamespace(**{k: getattr(config, k) for k in dir(config) if k.isupper()})
        settings.FAST_GROWTH_WINDOW_SECONDS = getattr(config, 'TWO_WHEELER_WINDOW_SECONDS', .85)
        settings.TTC_MAX_GAP_SECONDS = getattr(config, 'TWO_WHEELER_MAX_GAP_SECONDS', .85)
        settings.FAST_GROWTH_MIN_SAMPLES = getattr(config, 'TWO_WHEELER_MIN_SAMPLES', 6)
        settings.FAST_GROWTH_MIN_SPAN_SECONDS = getattr(config, 'TWO_WHEELER_MIN_SPAN_SECONDS', .25)
        settings.SIDE_CLIP_RECHECK_SECONDS = 0.
        if not (0 < settings.TTC_MAX_GAP_SECONDS <= 1.):
            raise ValueError('이륜차 관측 보존 시간은 1초 이하여야 합니다.')
        self.expansion = ExpansionEvidence(settings)
        self.min_height = float(config.MIN_TRACK_HEIGHT)
        self.warning_height = float(config.MIN_BOX_HEIGHT)
        self.previous = {}

    def reset(self, ident=None):
        self.expansion.reset(ident)
        if ident is None:
            self.previous.clear()
        else:
            self.previous.pop(ident, None)

    def prune(self, now):
        for ident, (last, _) in list(self.previous.items()):
            if not 0 <= now-last <= self.expansion.max_gap:
                self.reset(ident)

    def observe(self, ident, cls, box, now, vertical=False, horizontal=False):
        self.prune(now)
        if cls not in (1, 3) or not all(math.isfinite(v) for v in (*box, now)):
            self.reset(ident)
            return {}
        x1, y1, x2, y2 = box
        w, h = x2-x1, y2-y1
        if min(w, h) <= 0 or h < self.min_height or vertical or horizontal:
            self.reset(ident)
            return {}
        previous = self.previous.get(ident)
        if previous:
            last, old = previous
            ow, oh = old[2]-old[0], old[3]-old[1]
            shape = (w/h)/(ow/oh)
            distance = math.hypot(x1+x2-old[0]-old[2], y1+y2-old[1]-old[3])/2/max(math.hypot(w,h), math.hypot(ow,oh))
            # 2026-11-25 - 위치나 형상이 불일치하면 같은 ID여도 이전 접근 근거를 폐기함.
            if now <= last or not 1/1.4 <= shape <= 1.4 or (iou(box, old) < .1 and distance > .5):
                self.reset(ident)
        self.previous[ident] = (now, box)
        result = self.expansion.observe(ident, w, h, now)
        result['growth_window_source'] = 'TWO_WHEELER'
        if cls == 3 and h >= self.warning_height and not result.get('fast_growth_valid'):
            reinforced = self._motorcycle_trend(ident, now)
            if reinforced:
                return reinforced
        return result

    def _motorcycle_trend(self, ident, now):
        # 2026-12-03 - 잘리지 않은 오토바이의 폭 추세와 세 구간의 높이 중앙값으로 일시적인 높이 흔들림을 구분함.
        pts = [(t, w, h) for t, w, h in self.expansion.samples[ident] if now - t <= .5]
        if len(pts) < 6 or pts[-1][0] - pts[0][0] < .25:
            return None
        if any(b[0] - a[0] > .12 for a, b in zip(pts, pts[1:])):
            return None
        parts = (pts[:len(pts)//3], pts[len(pts)//3:2*len(pts)//3], pts[2*len(pts)//3:])
        centers = [tuple(median(row[i] for row in part) for i in range(3)) for part in parts]
        if any(b[i] < 1.08 * a[i] for a, b in zip(centers, centers[1:]) for i in (1, 2)):
            return None
        t0 = pts[0][0]
        sw, rw = self.expansion._trend([(t-t0, w) for t,w,h in pts])
        sh, rh = self.expansion._trend([(t-t0, h) for t,w,h in pts])
        _, w, h = pts[-1]
        # 2026-12-03 - 현재 폭 증가와 최근 높이를 재확인하고 양축 중 더 긴 TTC를 기존 위험 판단에 전달함.
        if (sw <= 0 or sh <= 0 or rw < .90 or w <= pts[-2][1] or h < centers[-1][2]
                or min(w/pts[0][1], h/pts[0][2]) < 1.25):
            return None
        return dict(fast_growth_valid=True, fast_growth_reason='MOTORCYCLE_TREND_CONFIRMED',
                    growth_window_source='MOTORCYCLE_TREND', fast_evidence_axis='WIDTH_WITH_HEIGHT_TREND',
                    fast_ttc_s=max(w/sw, h/sh), fast_recent_growth=True,
                    fast_growth_samples=len(pts), fast_growth_span_s=now-t0,
                    fast_width_r2=rw, fast_height_r2=rh,
                    fast_width_growth=w/pts[0][1]-1, fast_height_growth=h/pts[0][2]-1)
