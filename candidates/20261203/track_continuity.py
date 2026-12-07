"""2026-11-22 - 짧은 누락 뒤 재등록된 객체를 보수적으로 연결하고 원본 추적 ID를 보존함."""
from collections import deque
import math
from detection_postprocess import iou


class TrackContinuity:
    def __init__(self, config):
        self.gap = float(getattr(config, 'TRACK_RELINK_MAX_GAP_SECONDS', .45))
        self.min_iou = float(getattr(config, 'TRACK_RELINK_MIN_IOU', .45))
        self.margin = float(getattr(config, 'TRACK_RELINK_SCORE_MARGIN', .15))
        self.two_wheeler = bool(getattr(config, 'TRACK_RELINK_TWO_WHEELER', False))
        if not (0 < self.gap <= float(config.TTC_MAX_GAP_SECONDS)
                and 0 < self.min_iou <= 1 and 0 <= self.margin <= 1):
            raise ValueError('추적 재연결 시간 및 점수 기준을 확인하세요.')
        self.deformed_enabled = bool(getattr(config, 'TRACK_RELINK_DEFORMED_ENABLED', False))
        self.deformed_gap = float(getattr(config, 'TRACK_RELINK_DEFORMED_GAP', .25))
        if not 0 < self.deformed_gap <= self.gap:
            raise ValueError('변형 박스 재연결 시간 범위를 확인하세요.')
        self.reset()

    def reset(self):
        self.tracks = {}
        self.aliases = {}
        self.last_time = None

    @staticmethod
    def valid(box):
        return len(box) == 4 and all(math.isfinite(v) for v in box) and box[2]>box[0] and box[3]>box[1]

    def resolve(self, rows, now):
        # 2026-11-22 - 현재 관측이 없는 프레임에서는 박스나 위험 상태를 생성하지 않도록 함.
        if self.last_time is not None and now <= self.last_time:
            self.reset()
        self.last_time = now
        self.tracks = {k:v for k,v in self.tracks.items() if 0 <= now-v[-1][0] <= self.gap}
        self.aliases = {k:v for k,v in self.aliases.items() if v in self.tracks}
        current = {int(ident):(cls,tuple(box)) for ident,cls,box in rows
                   if ident is not None and int(ident)>=0 and cls is not None and self.valid(box)}
        mapping, used = {}, set()
        # 2026-11-22 - 원래 ID가 다시 등장한 경우 우선권을 부여하여 동시 객체의 중복 연결을 차단함.
        for raw in sorted(current, key=lambda k: (k not in self.tracks, k)):
            logical = self.aliases.get(raw, raw)
            if logical in self.tracks and logical not in used:
                mapping[raw] = logical
                used.add(logical)
        scores = {}
        for raw,(cls,box) in current.items():
            if raw in mapping:
                continue
            for logical,hist in self.tracks.items():
                compatible = cls == hist[-1][1] or (self.two_wheeler and cls in (1, 3) and hist[-1][1] in (1, 3))
                if logical in used or len(hist)<2 or not compatible:
                    continue
                last,old_cls,old = hist[-1]
                dt = last-hist[-2][0]
                ahead = min(now-last, .25)
                predicted = tuple(old[j]+(old[j]-hist[-2][2][j])*ahead/dt for j in range(4)) if dt>0 else old
                predicted_valid = self.valid(predicted)
                if not predicted_valid:
                    predicted = old
                w,h = box[2]-box[0],box[3]-box[1]
                ow,oh = old[2]-old[0],old[3]-old[1]
                scale = math.sqrt(w*h/(ow*oh))
                shape = (w/h)/(ow/oh)
                distance = math.hypot((box[0]+box[2]-predicted[0]-predicted[2])/2,
                                      (box[1]+box[3]-predicted[1]-predicted[3])/2)/max(math.hypot(w,h),math.hypot(ow,oh))
                overlap = iou(box,predicted)
                if predicted_valid and 1/1.6 <= scale <= 1.6 and 1/1.4 <= shape <= 1.4 and distance<=.35 and overlap>=self.min_iou:
                    scores[raw,logical] = overlap
                # 2026-11-26 - 이륜차의 한 축이 급감해 예측 박스가 붕괴한 경우에만 직전 실제 박스로 재연결을 검증함.
                if (self.deformed_enabled and cls in (1,3) and old_cls in (1,3)
                        and len(hist) >= 4 and 0 < now-last <= self.deformed_gap):
                    prior = [b for t,c,b in list(hist)[:-1] if last-t <= .3 and c in (1,3)]
                    max_h = max((b[3]-b[1] for b in prior), default=oh)
                    max_w = max((b[2]-b[0] for b in prior), default=ow)
                    collapsed = oh < .75*max_h and .8*max_w <= ow <= 1.2*max_w
                    actual_distance = math.hypot((box[0]+box[2]-old[0]-old[2])/2,
                        (box[1]+box[3]-old[1]-old[3])/2)/max(math.hypot(w,h),math.hypot(ow,oh))
                    actual_overlap = iou(box,old)
                    if (collapsed and actual_distance <= .3 and actual_overlap >= .2
                            and 1/1.6 <= scale <= 1.6 and 1/1.4 <= shape <= 1.4):
                        scores[raw,logical] = max(scores.get((raw,logical), 0), actual_overlap)
        # 2026-11-22 - 양쪽 후보의 점수 차이가 충분한 일대일 대응만 허용하여 교차 객체의 혼동을 억제함.
        for (raw,logical),score in sorted(scores.items(), key=lambda item:-item[1]):
            alternatives = [v for (r,l),v in scores.items() if (r==raw or l==logical) and (r,l)!=(raw,logical)]
            if raw not in mapping and logical not in used and (not alternatives or score-max(alternatives)>=self.margin):
                mapping[raw] = logical
                used.add(logical)
        for raw,(cls,box) in current.items():
            logical = mapping.get(raw,raw)
            # 2026-11-22 - 별칭과 원본 ID가 동시에 관측되면 별칭을 해제하여 서로 다른 객체로 처리함.
            self.aliases[raw] = logical
            mapping[raw] = logical
            self.tracks.setdefault(logical,deque(maxlen=8)).append((now,cls,box))
        return mapping
