# 2026-11-10 - 접근 확인 정책과 후보 필터를 연결하고 타겟별 좌우 정보를 보존함.
"""전체 객체의 판정 중 이번 프레임에 경보할 주요 타겟 하나를 선정한다."""
from dataclasses import dataclass
import math


@dataclass(frozen=True)
class Target:
    track_id: int
    label: str
    box: tuple
    ttc: float
    state: str
    reason: str = ""
    # TTC 계산 결과와 최종 MAIN 후보 자격을 분리한다.
    # False여도 객체/TTC는 버리지 않고 화면·CSV에는 남긴다.
    main_eligible: bool = True
    main_filter_reason: str = "PASS"
    side: str = "UNKNOWN"  # 2026-11-10 - 현재 객체의 카메라 기준 좌우 정보를 저장함.


class TargetSelector:
    def __init__(self, switch_ratio=0.20, confirm_seconds=0.30, candidate_filter=None, risk_policy=None):
        # 최적값이 아닌 조정 시작값. 비율 0.20 = TTC가 20% 이상 짧아야 도전.
        if not 0 <= switch_ratio < 1 or not math.isfinite(confirm_seconds) or confirm_seconds < 0:
            raise ValueError("타겟 전환 설정값을 확인하세요.")
        self.switch_ratio = switch_ratio
        self.confirm_seconds = confirm_seconds
        self.candidate_filter = candidate_filter
        self.risk_policy = risk_policy
        self.reset()

    def reset(self):
        self.current_id = None
        self.pending_id = None
        self.pending_since = None
        self.last_time = None
        if self.candidate_filter is not None:
            self.candidate_filter.reset()
        if self.risk_policy is not None:
            self.risk_policy.reset()

    # 아래 메서드는 MAIN 후보 필터를 main.py와 느슨하게 연결하는 얇은 위임층이다.
    # candidate_filter=None이면 기존 동작을 그대로 유지한다.
    def begin_frame(self, timestamp):
        if self.last_time is not None and timestamp < self.last_time:
            self.reset()
        if self.candidate_filter is not None:
            self.candidate_filter.begin_frame(timestamp)

    def observe_track(self, track_id, box, timestamp):
        if self.candidate_filter is not None:
            self.candidate_filter.observe_track(track_id, box, timestamp)

    def reset_track(self, track_id, timestamp=None):
        # 2026-11-17 - 동일 ID의 관측 단절 시 접근 근거와 후보 선택 이력을 함께 초기화함.
        if self.risk_policy is not None:
            self.risk_policy.reset(track_id)
        if self.candidate_filter is not None:
            self.candidate_filter.reset(track_id, timestamp)
        if self.current_id == track_id:
            self.current_id = None
        if self.pending_id == track_id:
            self.pending_id = None
            self.pending_since = None

    def invalidate_filter_ttc(self, track_id):
        if self.risk_policy is not None:
            self.risk_policy.reset(track_id)
        if self.candidate_filter is not None:
            self.candidate_filter.invalidate_ttc(track_id)

    def prepare_target(self, target, timestamp, ttc_valid=True, debug=None):
        policy_diag = {}
        if self.risk_policy is not None:
            target, policy_diag = self.risk_policy.apply(target, timestamp, debug or {})
        if self.candidate_filter is None:
            return target, {**policy_diag, "main_eligible": True,
                            "main_filter_reason": "FILTER_DISABLED"}
        target, filter_diag = self.candidate_filter.apply(target, timestamp, ttc_valid=ttc_valid)
        return target, {**policy_diag, **filter_diag}

    def finish_frame(self, observed_track_ids, timestamp):
        if self.risk_policy is not None:
            # 2026-11-27 - 프레임 시각을 전달하여 누락 객체의 접근 근거 보존 시간을 제한함.
            self.risk_policy.finish_frame(observed_track_ids, timestamp)
            self.risk_policy.observation_guard.finish_frame(observed_track_ids, timestamp)
        if self.candidate_filter is not None:
            self.candidate_filter.finish_frame(observed_track_ids, timestamp)

    def _choose(self, target):
        self.current_id = target.track_id if target else None
        self.pending_id = None
        self.pending_since = None
        return target

    def select(self, targets, timestamp):
        if not math.isfinite(timestamp):
            raise ValueError("선정 시간은 유한수여야 합니다.")
        if self.last_time is not None and timestamp < self.last_time:
            self.reset()
        self.last_time = timestamp
        levels = {"CAUTION": 1, "DANGER": 2}
        # 현재 프레임에서 관측되고 경보 조건을 만족하며 MAIN filter까지 통과한 객체만 후보.
        # SAFE/관측 누락/계산 불가/필터 차단 객체를 억지로 주요 타겟으로 만들지 않는다.
        candidates = {
            t.track_id: t for t in targets
            if t.main_eligible and t.state in levels and math.isfinite(t.ttc) and t.ttc > 0
        }
        if not candidates:
            return self._choose(None)

        # 1순위 위험 등급, 2순위 TTC. 완전 동률은 ID로 결정해 재현성을 확보한다.
        best = min(candidates.values(), key=lambda t: (-levels[t.state], t.ttc, t.track_id))
        current = candidates.get(self.current_id)
        if current is None or levels[best.state] > levels[current.state]:
            # 기존 타겟이 사라지거나 더 높은 위험 등급이 나타나면 즉시 전환한다.
            return self._choose(best)
        if best.track_id == current.track_id:
            return self._choose(current)

        # 같은 등급끼리만 전환 유예를 적용한다. 작은 TTC 차이로 깜빡임을 줄인다.
        if best.ttc >= current.ttc or best.ttc > current.ttc * (1 - self.switch_ratio):
            return self._choose(current)
        if self.pending_id != best.track_id:
            self.pending_id = best.track_id
            self.pending_since = timestamp
        if timestamp - self.pending_since >= self.confirm_seconds:
            return self._choose(best)
        return current
