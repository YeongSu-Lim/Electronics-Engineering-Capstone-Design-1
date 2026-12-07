"""2026-11-17 - 잘린 박스의 접근 근거와 동일 ID의 관측 연속성을 검증함."""
from collections import deque
import math

from detection_postprocess import iou


class ObservationGuard:
    def __init__(self, config):
        self.width = float(config.WINDOW_WIDTH)
        self.height = float(config.WINDOW_HEIGHT)
        self.max_gap = float(config.TTC_MAX_GAP_SECONDS)
        self.ttl = max(self.max_gap, float(getattr(config, 'MAIN_FILTER_TRACK_TTL_SECONDS', 1.2)))
        # 2026-11-17 - 기존 설정 파일 교체 없이 관측 품질 검증의 초기 기준을 적용함.
        self.margin = float(getattr(config, 'OBS_CLIP_MARGIN_PX', 2.0))
        self.window = float(getattr(config, 'OBS_CLIP_WINDOW_SECONDS', .4))
        self.min_span = float(getattr(config, 'OBS_CLIP_MIN_SPAN_SECONDS', .25))
        self.min_samples = int(getattr(config, 'OBS_CLIP_MIN_SAMPLES', 5))
        self.min_r2 = float(getattr(config, 'OBS_CLIP_MIN_R2', .8))
        self.min_growth = float(getattr(config, 'OBS_CLIP_MIN_GROWTH_RATIO', .03))
        self.aspect_jump = float(getattr(config, 'OBS_RESET_ASPECT_RATIO', 1.6))
        self.size_jump = float(getattr(config, 'OBS_RESET_SIZE_RATIO', 1.5))
        # 2026-11-25 - 설정된 객체 클래스에 잘림 검증을 적용하여 높이만 증가하는 오경고를 억제함.
        self.clip_classes = frozenset(getattr(config, 'OBS_CLIP_GUARD_CLASSES', (0,)))
        if not (0 < self.min_span <= self.window <= self.max_gap <= self.ttl
                and 3 <= self.min_samples <= 60 and 0 < self.min_r2 <= 1
                and 0 < self.min_growth < 1 and self.aspect_jump > 1 and self.size_jump > 1
                and 0 <= self.margin < min(self.width, self.height) / 2):
            raise ValueError('관측 품질 검증 설정 범위를 확인하세요.')
        if not all(math.isfinite(v) for v in (self.width, self.height, self.max_gap,
                self.ttl, self.margin, self.window, self.min_span, self.min_r2,
                self.min_growth, self.aspect_jump, self.size_jump)):
            raise ValueError('관측 품질 검증 설정값은 유한수여야 합니다.')
        self.reset()

    def reset(self, ident=None):
        if ident is None:
            self.previous = {}
            self.widths = {}
        else:
            self.previous.pop(ident, None)
            self.widths.pop(ident, None)

    def finish_frame(self, observed, timestamp):
        for ident, (last, _) in list(self.previous.items()):
            if timestamp < last or timestamp - last > self.ttl:
                self.reset(ident)
            elif ident not in observed:
                # 2026-11-17 - 검출 누락을 가로 크기의 연속 증가 근거로 연결하지 않도록 함.
                self.widths.pop(ident, None)

    def observe(self, ident, box, timestamp, class_id=0):
        x1, y1, x2, y2 = box
        w, h = x2 - x1, y2 - y1
        diag = dict(observation_reset=False, observation_reset_reason='',
                    observation_iou=None, observation_aspect_ratio=None,
                    observation_size_ratio=None, clip_vertical=False,
                    clip_horizontal=False, clip_guard_applied=False, clip_evidence_valid=True,
                    clip_reason='FULL_VERTICAL_EXTENT', clip_samples=0,
                    clip_span_s=0., clip_width_r2=None, clip_width_growth=None)
        if not all(math.isfinite(v) for v in (*box, timestamp)) or min(w, h) <= 0:
            self.reset(ident)
            diag.update(clip_evidence_valid=False, clip_reason='INVALID_BOX')
            return diag
        previous = self.previous.get(ident)
        reason = ''
        if previous:
            last, old = previous
            ow, oh = old[2] - old[0], old[3] - old[1]
            overlap = iou(box, old)
            shape = max((w/h)/(ow/oh), (ow/oh)/(w/h))
            scale = math.sqrt((w*h)/(ow*oh))
            scale = max(scale, 1/scale)
            distance = math.hypot((x1+x2-old[0]-old[2])/2,
                                  (y1+y2-old[1]-old[3])/2) / max(math.hypot(ow, oh), math.hypot(w, h))
            diag.update(observation_iou=overlap, observation_aspect_ratio=shape,
                        observation_size_ratio=scale)
            if not 0 < timestamp-last <= self.max_gap:
                reason = 'OBS_TIME_DISCONTINUITY'
            elif overlap < .1 and distance > .5:
                reason = 'OBS_POSITION_JUMP'
            elif shape > self.aspect_jump and overlap < .7:
                reason = 'OBS_SHAPE_JUMP'
            elif scale > self.size_jump and overlap < .5:
                reason = 'OBS_SIZE_JUMP'
        if reason:
            self.widths.pop(ident, None)
            diag.update(observation_reset=True, observation_reset_reason=reason)
        self.previous[ident] = (timestamp, box)
        vertical = y1 <= self.margin or y2 >= self.height - 1 - self.margin
        horizontal = x1 <= self.margin or x2 >= self.width - 1 - self.margin
        diag.update(clip_vertical=vertical, clip_horizontal=horizontal,
                    clip_guard_applied=vertical and class_id in self.clip_classes)
        widths = self.widths.setdefault(ident, deque(maxlen=60))
        if horizontal:
            widths.clear()
        else:
            widths.append((timestamp, w))
        while widths and timestamp - widths[0][0] > self.window:
            widths.popleft()
        if not vertical:
            return diag
        # 2026-11-17 - 상하 잘림 시 높이 대신 잘리지 않은 가로 크기의 지속 증가를 추가로 확인함.
        diag.update(clip_evidence_valid=False, clip_reason='CLIP_WIDTH_WARMUP',
                    clip_samples=len(widths),
                    clip_span_s=timestamp-widths[0][0] if widths else 0.)
        if horizontal:
            diag['clip_reason'] = 'CLIP_BOTH_AXES'
            return diag
        if len(widths) < self.min_samples or diag['clip_span_s'] + 1e-9 < self.min_span:
            return diag
        xs = [t-widths[0][0] for t, _ in widths]
        ys = [value for _, value in widths]
        mx, my = sum(xs)/len(xs), sum(ys)/len(ys)
        variance = sum((x-mx)**2 for x in xs)
        slope = sum((x-mx)*(y-my) for x, y in zip(xs, ys))/variance
        total = sum((y-my)**2 for y in ys)
        residual = sum((y-(my+slope*(x-mx)))**2 for x, y in zip(xs, ys))
        quality = max(0., 1-residual/total) if total > 1e-9 else 0.
        growth = ys[-1]/ys[0]-1
        valid = (slope > 0 and quality >= self.min_r2 and growth >= self.min_growth
                 and ys[-1] > ys[-2])
        diag.update(clip_evidence_valid=valid, clip_width_r2=quality,
                    clip_width_growth=growth,
                    clip_reason='CLIP_WIDTH_CONFIRMED' if valid else 'CLIP_WIDTH_UNSTABLE')
        return diag
