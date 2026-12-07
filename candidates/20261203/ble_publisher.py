"""2026-11-10 - 현재 위험 객체의 ID와 TTC 및 좌우 정보를 공유 파일에 기록함."""
import math
from pathlib import Path
import threading
import time
from warning_protocol import packet_for_target


class BLEPublisher:
    def __init__(self, path='shared_ble_data.txt', persist_seconds=1.0, enabled=True, asynchronous=False, max_age=.5):
        if not math.isfinite(persist_seconds) or persist_seconds < 0:
            raise ValueError('BLE_PERSIST_SECONDS는 0 이상의 유한수여야 합니다.')
        self.path = Path(path)
        self.persist_seconds = persist_seconds
        self.enabled = enabled
        self.failed = False
        if not math.isfinite(max_age) or max_age <= 0:
            raise ValueError('BLE 파일 유효 시간은 양수여야 합니다.')
        self.asynchronous = bool(asynchronous and enabled)
        self.max_age = max_age
        self._condition = threading.Condition()
        self._pending = None
        self._closed = False
        self._completion = {}
        self._worker = None
        self.reset()
        if self.asynchronous:
            self._worker = threading.Thread(target=self._run, daemon=True, name='ble-file-writer')
            self._worker.start()

    def reset(self):
        self.last_target = None
        self.last_seen = None
        self.last_time = None

    def update(self, primary, timestamp):
        if not math.isfinite(timestamp):
            raise ValueError('BLE 시간은 유한수여야 합니다.')
        if self.last_time is not None and timestamp < self.last_time:
            self.reset()
        self.last_time = timestamp
        packet = packet_for_target(primary, timestamp)
        self.last_target = primary if packet.state == 'DANGER' else None
        self.last_seen = timestamp if self.last_target else None
        output = self.last_target
        state = packet.state
        payload = packet.encode()
        success = None  # 무선 수신 여부가 아니라 파일 쓰기 결과. 비활성화면 빈 값.
        # 2026-11-22 - 대기 중인 패킷을 최신 값으로 대체하고 현재 프레임의 기록 성공과 이전 완료 결과를 구분함.
        completed = {}
        queued = False
        if self.enabled:
            if self.asynchronous:
                with self._condition:
                    if not self._closed:
                        self._pending = (payload, timestamp, time.monotonic())
                        queued = True
                        self._condition.notify()
                    completed = dict(self._completion)
            else:
                success = self._write(payload)
        return {
            **completed,
            'ble_file_queued': queued,
            'ble_enabled': self.enabled,
            'ble_track_id': output.track_id if output else None,
            'ble_state': state,
            'ble_ttc_s': output.ttc if output else None,
            'ble_side': packet.side,
            'ble_observed_at_s': timestamp,
            'ble_held': False,
            'ble_write_ok': success,
        }

    def _write(self, payload):
        # 2026-11-22 - 공유 파일을 원자적으로 교체하고 쓰기 실패를 반환함.
        try:
            tmp = self.path.with_name(self.path.name + '.tmp')
            tmp.write_text(payload, encoding='utf-8')
            tmp.replace(self.path)
            self.failed = False
            return True
        except OSError as exc:
            if not self.failed:
                print(f'[!] BLE 공유 파일 기록 실패: {exc}')
            self.failed = True
            return False

    def _run(self):
        # 2026-11-22 - 파일 I/O 동안 메인 스레드의 잠금을 점유하지 않고 오래 대기한 위험 패킷을 폐기함.
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._pending is not None or self._closed)
                if self._pending is None:
                    return
                payload, stamp, queued_at = self._pending
                self._pending = None
            start = time.monotonic()
            expired = start-queued_at > self.max_age
            if expired:
                payload = packet_for_target(None, stamp).encode()
            success = self._write(payload)
            with self._condition:
                self._completion = dict(ble_file_completed_observed_at_s=stamp,
                    ble_file_completed_ok=success, ble_file_write_ms=(time.monotonic()-start)*1000,
                    ble_file_queue_ms=(start-queued_at)*1000, ble_file_expired=expired)

    def close(self, timeout=.25):
        # 2026-11-22 - 종료 시 최신 해제 패킷을 요청하고 파일 I/O 정체가 종료를 무한 대기시키지 않도록 함.
        if self.asynchronous:
            with self._condition:
                if not self._closed:
                    now = time.monotonic()
                    self._pending = (packet_for_target(None, now).encode(), now, now)
                self._closed = True
                self._condition.notify()
            self._worker.join(timeout)
            if self._worker.is_alive():
                raise TimeoutError('BLE 파일 기록 종료 지연: 수신 측 freshness timeout 적용 필요')
