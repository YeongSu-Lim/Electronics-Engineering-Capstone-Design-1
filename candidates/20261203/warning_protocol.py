"""2026-11-10 - 카메라 기준 좌우와 Pi의 monotonic 관측 시각을 포함한 위험 패킷을 구성함."""
from dataclasses import dataclass
import math


def camera_side(box, width):
    if (len(box) != 4 or not math.isfinite(width) or width <= 0
            or not all(math.isfinite(v) for v in box)
            or box[2] <= box[0] or box[3] <= box[1]):
        return 'UNKNOWN'
    return 'LEFT' if (box[0] + box[2]) / 2 < width / 2 else 'RIGHT'


@dataclass(frozen=True)
class WarningPacket:
    state: str = 'SAFE'
    distance: float = 0.
    speed: float = 0.
    ttc: float = 99.9
    track_id: int = -1
    side: str = 'UNKNOWN'
    observed_at: float = 0.

    def encode(self):
        return (f'{self.state},{self.distance:.2f},{self.speed:.2f},{self.ttc:.3f},'
                f'{self.track_id},{self.side},{self.observed_at:.6f}')

    def app_payload(self, battery, ap_status):
        # 2026-11-10 - 앱의 기존 필드 순서를 보존하고 6번과 7번 필드에 객체 ID와 방향을 추가함.
        return (f'{self.state},{self.distance:.2f},{self.speed:.2f},{self.ttc:.3f},'
                f'{battery},{ap_status},{self.track_id},{self.side}')


def packet_for_target(target, timestamp, debug=None):
    if not math.isfinite(timestamp):
        raise ValueError('관측 시각은 유한수여야 합니다.')
    if (target is None or target.state != 'DANGER' or not target.main_eligible
            or not math.isfinite(target.ttc) or target.ttc <= 0 or target.track_id < 0):
        return WarningPacket(observed_at=timestamp)
    debug = debug or {}
    def positive_value(*keys):
        for key in keys:
            v = debug.get(key)
            if isinstance(v, (float, int)) and math.isfinite(v) and v >= 0:
                return v
        return 0.  # 2026-11-10 - 거리와 속도 미계산 시 기존 프로토콜의 자리 표시 값 0을 반환함.
    side = target.side if target.side in ('LEFT', 'RIGHT') else 'UNKNOWN'
    return WarningPacket('DANGER', positive_value('distance_m', 'dist_m'),
                         positive_value('speed_kmh', 'rel_speed_kmh'),
                         target.ttc, target.track_id, side, timestamp)


def decode_packet(text):
    try:
        state, distance, speed, ttc, ident, side, stamp = text.strip().split(',')
        packet = WarningPacket(state, float(distance), float(speed), float(ttc),
                               int(ident), side, float(stamp))
        if (state not in ('SAFE', 'DANGER')
                or not all(math.isfinite(v) for v in (packet.distance, packet.speed, packet.ttc, packet.observed_at))
                or min(packet.distance, packet.speed, packet.ttc, packet.observed_at) < 0):
            return None
        if state == 'SAFE':
            return WarningPacket(observed_at=packet.observed_at)
        if packet.track_id < 0 or packet.ttc <= 0 or side not in ('LEFT', 'RIGHT', 'UNKNOWN'):
            return None
        return packet
    except (ValueError, TypeError, AttributeError):
        return None


class WarningReceiver:
    """2026-11-10 - 최신 프레임을 우선하고 관측 중단과 경고 해제 시 과거 위험의 재출력을 방지함."""
    def __init__(self, timeout=.5):
        if not 0 < timeout < math.inf:
            raise ValueError('BLE freshness timeout must be positive')
        self.timeout = timeout
        self.reset()

    def reset(self):
        self.packet = None

    def ingest(self, text, now, started_at=0.):
        packet = decode_packet(text)
        if (packet is None or not started_at <= packet.observed_at <= now
                or now - packet.observed_at > self.timeout
                or (self.packet and packet.observed_at <= self.packet.observed_at)):
            return False
        self.packet = packet
        return True

    def current(self, now, alive=True, started_at=0.):
        if not alive:
            self.reset()
            return WarningPacket(state='OFF', observed_at=now)
        if self.packet and self.packet.observed_at < started_at:
            self.reset()
        if self.packet and 0 <= now - self.packet.observed_at <= self.timeout:
            return self.packet
        return WarningPacket(observed_at=now)
