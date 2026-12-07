"""MAIN 후보용 화면 측면 진입 필터 (V3).

핵심 원칙
- 기존 TTC 계산/FSM(CAUTION/DANGER)은 그대로 사용한다.
- 일반 위치에서 처음 등장한 객체에는 추가 hard gate를 걸지 않는다.
- 좌/우 화면 끝에서 처음 등장한 객체만 MAIN 후보에서 추가 검증한다.
- edge 객체의 복귀 조건에 'edge에서 완전히 떨어졌는가'를 사용하지 않는다.
- 좌우 clipping 영향이 큰 bbox width/전체 면적 대신 최근 bbox height 증가 추세를
  접근 근거로 사용한다.
- 동시에 최근 center_x의 횡이동량이 크면 SIDE_PASS로 보고 MAIN 후보에서 제외한다.
- edge_released와 TTC trend는 CSV 진단값으로만 남기며 MAIN 허용/차단의 필수 조건이 아니다.

이 모듈은 탐지/추적/TTC를 삭제하지 않는다. Target.main_eligible만 결정한다.
"""
from collections import deque
from dataclasses import dataclass, field, replace
import math
from statistics import median


@dataclass
class _TrackGateState:
    first_seen_s: float
    last_seen_s: float
    edge_entry: bool
    edge_side: str
    centers: deque = field(default_factory=lambda: deque(maxlen=60))
    heights: deque = field(default_factory=lambda: deque(maxlen=60))
    ttc_samples: deque = field(default_factory=deque)

    # 아래 edge release 정보는 V3에서는 진단 전용이다.
    edge_release_streak: int = 0
    edge_released: bool = False
    edge_release_s: float = None
    side_pass_until_s: float = None
    rebase_until_s: float = None


class MainCandidateFilter:
    """기존 TTC 경고는 유지하고, edge-born 객체의 MAIN 자격만 추가로 검증한다."""

    WARNING_STATES = {"CAUTION", "DANGER"}

    def __init__(self, config_module):
        self.enabled = bool(getattr(config_module, "MAIN_FILTER_ENABLED", True))
        self.width = float(config_module.WINDOW_WIDTH)
        self.height = float(config_module.WINDOW_HEIGHT)

        # TTC trend는 hard gate가 아니라 사후 분석/CSV 진단 전용이다.
        self.trend_diagnostics = bool(
            getattr(config_module, "MAIN_TTC_TREND_DIAGNOSTICS_ENABLED", True)
        )
        self.trend_window = float(getattr(config_module, "MAIN_TTC_TREND_WINDOW_SECONDS", 0.40))
        self.trend_max_samples = int(getattr(config_module, "MAIN_TTC_TREND_MAX_SAMPLES", 12))
        self.trend_min_samples = int(getattr(config_module, "MAIN_TTC_TREND_MIN_SAMPLES", 6))
        self.trend_min_span = float(getattr(config_module, "MAIN_TTC_TREND_MIN_SPAN_SECONDS", 0.18))
        self.trend_min_slope = float(getattr(config_module, "MAIN_TTC_TREND_MIN_SLOPE_S_PER_S", 0.25))
        self.trend_min_drop_ratio = float(getattr(config_module, "MAIN_TTC_TREND_MIN_DROP_RATIO", 0.05))

        self.edge_enabled = bool(getattr(config_module, "MAIN_EDGE_FILTER_ENABLED", True))
        self.edge_margin = float(getattr(config_module, "MAIN_EDGE_MARGIN_PX", 5))

        # V3: 원래 edge 방향인지 여부와 상관없이 최근 center_x 횡이동 절대량이
        # 이 기준 이상이면 SIDE_PASS 후보로 본다.
        self.lateral_min_px = float(getattr(
            config_module, "MAIN_EDGE_LATERAL_MIN_PX",
            getattr(config_module, "MAIN_EDGE_OUTWARD_MIN_PX", 20)
        ))
        self.edge_motion_window = float(getattr(config_module, "MAIN_EDGE_MOTION_WINDOW_SECONDS", 0.40))
        self.side_pass_hold = float(getattr(config_module, "MAIN_EDGE_SIDE_PASS_HOLD_SECONDS", 0.50))

        # V3에서는 MAIN gate에 사용하지 않고 로그 진단만 한다.
        self.edge_release_margin = float(getattr(config_module, "MAIN_EDGE_RELEASE_MARGIN_PX", 20))
        self.edge_release_samples = int(getattr(config_module, "MAIN_EDGE_RELEASE_MIN_SAMPLES", 3))
        self.close_height_ratio = float(getattr(config_module, "MAIN_EDGE_CLOSE_HEIGHT_RATIO", 2.0 / 3.0))

        # 좌우 clipping 영향이 작은 bbox height의 최근 추세로 실제 접근 근거를 확인한다.
        self.approach_window = float(getattr(config_module, "MAIN_EDGE_APPROACH_WINDOW_SECONDS", 0.35))
        self.approach_min_samples = int(getattr(config_module, "MAIN_EDGE_APPROACH_MIN_SAMPLES", 4))
        self.approach_min_span = float(getattr(config_module, "MAIN_EDGE_APPROACH_MIN_SPAN_SECONDS", 0.10))
        self.approach_min_growth_ratio = float(getattr(
            config_module, "MAIN_EDGE_APPROACH_MIN_HEIGHT_GROWTH_RATIO",
            getattr(config_module, "MAIN_EDGE_APPROACH_MIN_GROWTH_RATIO", 0.02)
        ))
        self.approach_min_slope = float(getattr(
            config_module, "MAIN_EDGE_APPROACH_MIN_HEIGHT_SLOPE_PX_S",
            getattr(config_module, "MAIN_EDGE_APPROACH_MIN_SLOPE_PX_S", 0.0)
        ))

        self.track_ttl = float(
            getattr(config_module, "MAIN_FILTER_TRACK_TTL_SECONDS",
                    getattr(config_module, "TTC_MAX_GAP_SECONDS", 0.5))
        )

        if not (self.width > 0 and self.height > 0):
            raise ValueError("MAIN 필터 화면 크기는 양수여야 합니다.")
        if not (0 <= self.edge_margin < self.width / 2):
            raise ValueError("MAIN_EDGE_MARGIN_PX 설정값을 확인하세요.")
        if not (0 < self.trend_min_span <= self.trend_window <= self.track_ttl):
            raise ValueError("MAIN TTC 진단 시간 설정값을 확인하세요.")
        if not (3 <= self.trend_min_samples <= self.trend_max_samples <= 120):
            raise ValueError("MAIN TTC 진단 샘플 수 설정값을 확인하세요.")
        if not (self.trend_min_slope >= 0 and 0 <= self.trend_min_drop_ratio < 1):
            raise ValueError("MAIN TTC 진단 감소 기준을 확인하세요.")
        if not (self.lateral_min_px >= 0 and self.edge_motion_window > 0
                and 0 <= self.side_pass_hold <= self.track_ttl
                and self.edge_margin <= self.edge_release_margin < self.width / 2
                and 1 <= self.edge_release_samples <= 30):
            raise ValueError("MAIN edge 이동/진단 기준을 확인하세요.")
        if not (0 < self.close_height_ratio <= 1.5):
            raise ValueError("MAIN_EDGE_CLOSE_HEIGHT_RATIO 설정값을 확인하세요.")
        if not (0 < self.approach_min_span <= self.approach_window <= self.track_ttl
                and 2 <= self.approach_min_samples <= 60
                and self.approach_min_slope >= 0
                and 0 <= self.approach_min_growth_ratio < 1):
            raise ValueError("MAIN edge height 접근 추세 설정값을 확인하세요.")
        if not all(math.isfinite(v) for v in (
            self.width, self.height, self.edge_margin, self.trend_window,
            self.trend_min_span, self.trend_min_slope, self.trend_min_drop_ratio,
            self.lateral_min_px, self.edge_motion_window, self.side_pass_hold, self.edge_release_margin,
            self.close_height_ratio, self.approach_window, self.approach_min_span,
            self.approach_min_growth_ratio, self.approach_min_slope, self.track_ttl,
        )):
            raise ValueError("MAIN 필터 설정값은 유한수여야 합니다.")

        self._tracks = {}
        self._last_frame_time = None

    def reset(self, track_id=None, timestamp=None):
        # 2026-11-17 - 관측 연결이 끊긴 객체의 가장자리 및 이동 이력을 개별 초기화함.
        if track_id is not None:
            state = self._tracks.get(int(track_id))
            if state is not None:
                state.centers.clear()
                state.heights.clear()
                state.ttc_samples.clear()
                state.edge_release_streak = 0
                state.edge_released = False
                state.edge_release_s = None
                # 2026-11-17 - 초기화로 측면 차단이 풀리지 않도록 출현 정보와 차단 유예를 보존하고 관찰 구간을 다시 확보함.
                if timestamp is not None:
                    state.rebase_until_s = float(timestamp) + max(self.approach_window, self.edge_motion_window)
            return
        self._tracks.clear()
        self._last_frame_time = None

    def begin_frame(self, timestamp):
        timestamp = float(timestamp)
        if not math.isfinite(timestamp):
            raise ValueError("MAIN 필터 timestamp는 유한수여야 합니다.")
        if self._last_frame_time is not None and timestamp < self._last_frame_time:
            self.reset()
        self._last_frame_time = timestamp
        self._expire(timestamp)

    def _expire(self, timestamp):
        expired = []
        for ident, state in list(self._tracks.items()):
            if timestamp - state.last_seen_s > self.track_ttl:
                expired.append(ident)
                del self._tracks[ident]
        return expired

    def _edge_side(self, x1, x2):
        left = x1 <= self.edge_margin
        # detection_postprocess는 최대 좌표를 width-1로 clamp할 수 있다.
        right = x2 >= self.width - self.edge_margin
        if left and right:
            return "BOTH"
        if left:
            return "LEFT"
        if right:
            return "RIGHT"
        return "NONE"

    @staticmethod
    def _prune_window(values, timestamp, window):
        while len(values) > 1 and timestamp - values[0][0] > window:
            values.popleft()

    def observe_track(self, track_id, box, timestamp):
        """ROI/최소 높이보다 먼저 호출해 최초 edge 출현을 보존한다."""
        if not self.enabled:
            return
        ident = int(track_id)
        timestamp = float(timestamp)
        x1, y1, x2, y2 = map(float, box)
        if not all(math.isfinite(v) for v in (timestamp, x1, y1, x2, y2)) or x2 <= x1 or y2 <= y1:
            return

        state = self._tracks.get(ident)
        if state is None:
            side = self._edge_side(x1, x2)
            state = _TrackGateState(
                first_seen_s=timestamp,
                last_seen_s=timestamp,
                edge_entry=side != "NONE",
                edge_side=side,
                ttc_samples=deque(maxlen=self.trend_max_samples),
            )
            self._tracks[ident] = state

        state.last_seen_s = timestamp
        cx = (x1 + x2) / 2.0
        bbox_height = y2 - y1

        if state.centers and timestamp == state.centers[-1][0]:
            state.centers[-1] = (timestamp, cx)
        else:
            state.centers.append((timestamp, cx))
        self._prune_window(state.centers, timestamp, self.edge_motion_window)

        if state.heights and timestamp == state.heights[-1][0]:
            state.heights[-1] = (timestamp, bbox_height)
        else:
            state.heights.append((timestamp, bbox_height))
        self._prune_window(state.heights, timestamp, self.approach_window)

        # V3: edge release는 MAIN gate에서 사용하지 않는다. 다만 이후 실험에서
        # 실제 위험/측면 객체와 상관이 있는지 분석할 수 있도록 진단값은 유지한다.
        if state.edge_side == "LEFT":
            released_now = x1 >= self.edge_release_margin
        elif state.edge_side == "RIGHT":
            released_now = x2 <= self.width - self.edge_release_margin
        elif state.edge_side == "BOTH":
            released_now = True
        else:
            released_now = True
        if not state.edge_released:
            state.edge_release_streak = state.edge_release_streak + 1 if released_now else 0
            if state.edge_release_streak >= self.edge_release_samples:
                state.edge_released = True
                state.edge_release_s = timestamp

    def invalidate_ttc(self, track_id):
        """TTC 진단 이력만 끊는다. height/motion 이력은 tracker 관측이 있는 한 유지한다."""
        if not self.enabled:
            return
        state = self._tracks.get(int(track_id))
        if state is not None:
            state.ttc_samples.clear()

    def finish_frame(self, observed_track_ids, timestamp):
        """tracker에서 사라진 ID는 연속 motion/height/TTC 추세를 끊고 birth 정보만 TTL까지 유지."""
        if not self.enabled:
            return
        observed = set(int(v) for v in observed_track_ids)
        for ident, state in self._tracks.items():
            if ident not in observed:
                state.ttc_samples.clear()
                state.centers.clear()
                state.heights.clear()
                state.edge_release_streak = 0
        self._expire(float(timestamp))

    def _append_ttc(self, state, timestamp, ttc, valid):
        if not self.trend_diagnostics:
            state.ttc_samples.clear()
            return
        if not valid or not math.isfinite(ttc) or ttc <= 0:
            state.ttc_samples.clear()
            return
        if state.ttc_samples and timestamp <= state.ttc_samples[-1][0]:
            if timestamp == state.ttc_samples[-1][0]:
                state.ttc_samples[-1] = (timestamp, ttc)
            else:
                state.ttc_samples.clear()
                state.ttc_samples.append((timestamp, ttc))
        else:
            state.ttc_samples.append((timestamp, ttc))
        self._prune_window(state.ttc_samples, timestamp, self.trend_window)

    def _trend_metrics(self, state):
        samples = list(state.ttc_samples)
        result = {
            "ttc_trend_samples": len(samples),
            "ttc_trend_span_s": None,
            "ttc_trend_slope": None,
            "ttc_trend_drop_ratio": None,
            "ttc_trend_pass": False,
            "ttc_trend_status": "DISABLED" if not self.trend_diagnostics else "WARMUP",
        }
        if not self.trend_diagnostics:
            return result
        if len(samples) < self.trend_min_samples:
            return result
        span = samples[-1][0] - samples[0][0]
        result["ttc_trend_span_s"] = span
        if span < self.trend_min_span:
            return result

        slopes = []
        for i, (ta, va) in enumerate(samples[:-1]):
            for tb, vb in samples[i + 1:]:
                dt = tb - ta
                if dt >= 0.03:
                    slopes.append((vb - va) / dt)
        if not slopes:
            return result
        slope = median(slopes)
        group = max(2, len(samples) // 3)
        early = median(v for _, v in samples[:group])
        late = median(v for _, v in samples[-group:])
        drop_ratio = (early - late) / early if early > 0 else 0.0
        passed = slope <= -self.trend_min_slope and drop_ratio >= self.trend_min_drop_ratio
        result.update(
            ttc_trend_slope=slope,
            ttc_trend_drop_ratio=drop_ratio,
            ttc_trend_pass=passed,
            ttc_trend_status="DECREASING" if passed else "NOT_DECREASING",
        )
        return result

    def _motion_metrics(self, state):
        centers = list(state.centers)
        result = {
            "center_dx_px": None,
            "center_abs_dx_px": None,
            "center_span_s": None,
            "edge_outward": False,          # 진단 전용
            "lateral_motion_large": False,  # V3 MAIN gate에 사용
        }
        if len(centers) < 2:
            return result
        span = centers[-1][0] - centers[0][0]
        dx = centers[-1][1] - centers[0][1]
        abs_dx = abs(dx)

        # 너무 짧은 두 관측의 detector jitter만으로 SIDE_PASS가 되지 않도록
        # height 접근 판정과 같은 최소 시간 구간이 쌓인 뒤에만 사용한다.
        lateral_large = span >= self.approach_min_span and abs_dx >= self.lateral_min_px

        outward = False
        if state.edge_side == "LEFT":
            outward = dx <= -self.lateral_min_px
        elif state.edge_side == "RIGHT":
            outward = dx >= self.lateral_min_px

        result.update(
            center_dx_px=dx,
            center_abs_dx_px=abs_dx,
            center_span_s=span,
            edge_outward=outward,
            lateral_motion_large=lateral_large,
        )
        return result

    def _height_growth_metrics(self, state):
        samples = list(state.heights)
        result = {
            "height_trend_samples": len(samples),
            "height_trend_span_s": None,
            "height_growth_slope_px_s": None,
            "height_growth_ratio": None,
            "height_growth_pass": False,
            "height_growth_status": "WARMUP",
        }
        if len(samples) < self.approach_min_samples:
            return result
        span = samples[-1][0] - samples[0][0]
        result["height_trend_span_s"] = span
        if span < self.approach_min_span:
            return result

        # 연속 프레임 하나하나의 증가를 강제하지 않고 Theil-Sen 형태의 robust slope와
        # 앞/뒤 중앙값 차이를 함께 사용해 전반적 증가만 본다.
        slopes = []
        for i, (ta, ha) in enumerate(samples[:-1]):
            for tb, hb in samples[i + 1:]:
                dt = tb - ta
                if dt >= 0.03:
                    slopes.append((hb - ha) / dt)
        if not slopes:
            return result

        slope = median(slopes)
        group = max(2, len(samples) // 3)
        early = median(h for _, h in samples[:group])
        late = median(h for _, h in samples[-group:])
        growth_ratio = (late - early) / early if early > 0 else 0.0
        passed = slope > self.approach_min_slope and growth_ratio >= self.approach_min_growth_ratio
        result.update(
            height_growth_slope_px_s=slope,
            height_growth_ratio=growth_ratio,
            height_growth_pass=passed,
            height_growth_status="GROWING" if passed else "NOT_GROWING",
        )
        return result

    def apply(self, target, timestamp, ttc_valid=True):
        """Target을 보존하면서 MAIN 후보 자격만 부여한다."""
        if not self.enabled:
            diag = {
                "main_eligible": True, "main_filter_reason": "FILTER_DISABLED",
                "first_seen_edge": False, "edge_side": "NONE", "edge_close": False,
                "height_ratio": None, "center_x": None, "center_dx_px": None,
                "center_abs_dx_px": None, "center_span_s": None,
                "edge_outward": False, "lateral_motion_large": False,
                "edge_released": True, "edge_release_streak": 0,
                "height_trend_samples": 0, "height_trend_span_s": None,
                "height_growth_slope_px_s": None, "height_growth_ratio": None,
                "height_growth_pass": False, "height_growth_status": "DISABLED",
                "ttc_trend_samples": 0, "ttc_trend_span_s": None,
                "ttc_trend_slope": None, "ttc_trend_drop_ratio": None,
                "ttc_trend_pass": False, "ttc_trend_status": "DISABLED",
            }
            return replace(target, main_eligible=True, main_filter_reason="FILTER_DISABLED"), diag

        ident = int(target.track_id)
        timestamp = float(timestamp)
        state = self._tracks.get(ident)
        if state is None:
            self.observe_track(ident, target.box, timestamp)
            state = self._tracks[ident]

        self._append_ttc(state, timestamp, float(target.ttc), bool(ttc_valid))
        trend = self._trend_metrics(state)          # 진단 전용
        motion = self._motion_metrics(state)
        height_trend = self._height_growth_metrics(state)

        x1, y1, x2, y2 = map(float, target.box)
        height_ratio = max(0.0, y2 - y1) / self.height
        center_x = (x1 + x2) / 2.0
        edge_close = state.edge_entry and height_ratio >= self.close_height_ratio
        single_edge_entry = self.edge_enabled and state.edge_side in ("LEFT", "RIGHT")

        # V3: edge_released는 순수 진단값이다. 이 값이 False여도 height 증가 + 작은
        # 횡이동을 만족하면 MAIN 후보로 복귀할 수 있다.
        edge_released = (not single_edge_entry or state.edge_released)

        # SIDE_PASS hysteresis: edge-born 객체에서 height 증가와 큰 횡이동이 한 번
        # 함께 확인되면 짧은 시간 동안 MAIN 재허용을 막는다. 다음 프레임의 rolling
        # window가 우연히 20px 아래로 내려갔다고 즉시 EDGE_APPROACH_CONFIRMED로
        # 되돌아가는 현상을 방지한다.
        if (single_edge_entry and height_trend["height_growth_pass"]
                and motion["lateral_motion_large"]):
            until = timestamp + self.side_pass_hold
            if state.side_pass_until_s is None or until > state.side_pass_until_s:
                state.side_pass_until_s = until

        side_pass_held = (single_edge_entry and state.side_pass_until_s is not None
                          and timestamp < state.side_pass_until_s)

        warning = target.state in self.WARNING_STATES and math.isfinite(target.ttc) and target.ttc > 0
        eligible = True
        reason = "NOT_WARNING"

        if warning:
            # 일반 객체는 기존 TTC FSM 결과를 그대로 MAIN 후보로 인정한다.
            if (single_edge_entry and state.rebase_until_s is not None
                    and timestamp < state.rebase_until_s):
                eligible = False
                reason = "EDGE_OBSERVATION_REBASE"
            elif not single_edge_entry:
                reason = "NORMAL_PASS" if state.edge_side != "BOTH" else "EDGE_BOTH_PASS"
            elif side_pass_held:
                eligible = False
                reason = "EDGE_SIDE_PASS"
            elif not height_trend["height_growth_pass"]:
                eligible = False
                reason = ("EDGE_HEIGHT_TREND_PENDING"
                          if height_trend["height_growth_status"] == "WARMUP"
                          else "EDGE_HEIGHT_NOT_GROWING")
            else:
                reason = "EDGE_APPROACH_CONFIRMED"

        diag = {
            "main_eligible": eligible,
            "main_filter_reason": reason,
            "first_seen_edge": state.edge_entry,
            "edge_side": state.edge_side,
            "edge_close": edge_close,
            "edge_released": edge_released,
            "edge_release_streak": state.edge_release_streak,
            "height_ratio": height_ratio,
            "center_x": center_x,
            **motion,
            **height_trend,
            **trend,
        }
        return replace(target, main_eligible=eligible, main_filter_reason=reason), diag
