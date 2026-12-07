# 2026-11-13 - 업로드된 open_live_camera(카메라 우선 초기화 및 3연속 프레임 검증) + SD카드 용량 자동 관리 통합본
"""프레임 시간 → 전체 TTC → 누락 처리 → 타겟 선정 → 단일 경보 → 화면 출력."""
import math
import os
import shutil
import signal
import socket
import time
from pathlib import Path

import config
from alert_manager import AlertManager
from target_selector import Target, TargetSelector
from ttc_calculator import TTCCalculator
from detection_postprocess import family
from main_candidate_filter import MainCandidateFilter
from approach_policy import ApproachPolicy
from warning_protocol import packet_for_target, camera_side

# ble_manager.py(127.0.0.1:5005)로 실시간 상태 패킷을 전달하기 위한 UDP 소켓
_udp_sock = None
_UDP_TARGET = ("127.0.0.1", 5005)


def _enforce_storage_limit(log_root: Path, current_session_dir: Path = None):
    """SD카드 여유 공간이 기준치 미만이거나 세션 수가 초과되면 가장 오래된 세션 폴더를 삭제함."""
    if not getattr(config, "STORAGE_AUTO_MANAGE", True):
        return
    try:
        if not log_root.exists():
            return
        min_pct = float(getattr(config, "STORAGE_MIN_FREE_PERCENT", 15.0))
        min_mb = float(getattr(config, "STORAGE_MIN_FREE_MB", 2048.0))
        max_sessions = int(getattr(config, "STORAGE_MAX_SESSIONS", 50))

        current_resolved = current_session_dir.resolve() if current_session_dir else None
        sessions = [
            d for d in log_root.iterdir()
            if d.is_dir() and (current_resolved is None or d.resolve() != current_resolved)
        ]
        sessions.sort(key=lambda d: d.stat().st_mtime)

        while sessions:
            usage = shutil.disk_usage(str(log_root))
            free_pct = (usage.free / usage.total) * 100.0 if usage.total > 0 else 100.0
            free_mb = usage.free / (1024 * 1024)
            total_count = len(sessions) + (1 if current_resolved else 0)

            if free_pct >= min_pct and free_mb >= min_mb and total_count <= max_sessions:
                break

            oldest = sessions.pop(0)
            shutil.rmtree(str(oldest), ignore_errors=True)
            print(f"[*] SD카드 용량 자동 관리: 오래된 세션 삭제 완료 ({oldest.name})")
    except Exception as exc:
        print(f"[!] SD카드 용량 정리 확인 필요: {exc}")


def _send_udp_to_ble_manager(primary, calculator, timestamp):
    """2026-11-10 - 동일 객체의 위험 상태와 TTC 및 좌우와 관측 시각을 하나의 UDP 패킷으로 전송함."""
    global _udp_sock
    debug = calculator.last_debug.get(primary.track_id, {}) if primary else {}
    packet = packet_for_target(primary, timestamp, debug)
    try:
        if _udp_sock is None:
            _udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            # 2026-11-22 - UDP 전송 대기 시 영상 처리 루프가 멈추지 않도록 함.
            _udp_sock.setblocking(False)
        _udp_sock.sendto(packet.encode().encode("utf-8"), _UDP_TARGET)
        return True
    except OSError:
        return False


def _small_warning_gate(early, cls, height, in_roi, height_pass, target, debug, observation):
    """2026-11-24 - 작은 객체의 기존 경고 조건을 검증하고 최초 탈락 사유를 구분함."""
    if not early:
        return False, 'NOT_APPROACH_MODE'
    if not in_roi:
        return False, 'OUTSIDE_ROI'
    if height_pass:
        return False, 'NORMAL_HEIGHT_PATH'
    # 2026-11-26 - 세로 잘림으로 높이가 작게 측정된 차량은 검증된 폭 TTC와 현재 ROI 조건으로 자격을 판단함.
    if (debug.get('axis_valid') and debug.get('decision_source') == 'AXIS'
            and not observation.get('clip_horizontal') and target.state == 'DANGER'):
        return True, 'AXIS_WIDTH_PASS'
    checks = (
        (lambda: getattr(config, 'EARLY_SMALL_WARNING_ENABLED', True), 'DISABLED'),
        (lambda: cls in getattr(config, 'EARLY_SMALL_CLASSES', (2, 3, 5, 7)), 'CLASS_EXCLUDED'),
        (lambda: height >= getattr(config, 'EARLY_SMALL_MIN_HEIGHT', 40), 'BELOW_MIN_HEIGHT'),
        (lambda: not observation.get('clip_vertical') and not observation.get('clip_horizontal'), 'BOX_CLIPPED'),
        (lambda: bool(debug.get('fast_growth_valid')), 'GROWTH_UNCONFIRMED'),
        (lambda: bool(debug.get('bottom_motion_pass')), 'BOTTOM_UNCONFIRMED'),
        (lambda: debug.get('fast_growth_samples', 0) >= config.EARLY_SMALL_MIN_SAMPLES, 'INSUFFICIENT_SAMPLES'),
        (lambda: debug.get('fast_growth_span_s', 0) + 1e-9 >= config.EARLY_SMALL_MIN_SPAN_SECONDS, 'INSUFFICIENT_SPAN'),
        (lambda: min(debug.get('fast_width_growth', 0), debug.get('fast_height_growth', 0))
            >= config.EARLY_SMALL_MIN_GROWTH, 'INSUFFICIENT_GROWTH'),
        (lambda: debug.get('decision_source') == 'EARLY', 'NOT_EARLY_EVIDENCE'),
        (lambda: target.state == 'DANGER', 'DANGER_UNCONFIRMED'),
    )
    for passed, reason in checks:
        if not passed():
            return False, reason
    return True, 'PASS'


def process_tracking_data(detections, names, calculator, selector, alerts, timestamp, telemetry=None):
    # telemetry는 한 프레임의 기록만 보관한다. 기본 반환값은 기존과 같다.
    if telemetry is None:
        telemetry = {}
    telemetry.update(observations=[], events=[], alert_emitted=False)

    # 2026-11-10 - TTC 계산기와 MAIN 후보 필터를 동일한 프레임 시각으로 갱신함.
    selector.begin_frame(timestamp)
    before_ids = set(calculator.history)
    calculator.expire_tracks(timestamp=timestamp)
    for ident in sorted(before_ids - set(calculator.history)):
        telemetry["events"].append({"event": "ID_EXPIRED", "track_id": ident, "detail": "TTL"})

    observed = set()      # 2026-11-10 - TTC 계산을 수행한 객체 ID를 구분함.
    raw_observed = set()  # 2026-11-10 - ROI와 크기 검사 이전에 추적기가 관측한 객체 ID를 구분함.
    targets = []
    observation_guard = (selector.risk_policy.observation_guard
                         if selector.risk_policy is not None else None)
    two_wheeler = (selector.risk_policy.two_wheeler_evidence
                   if selector.risk_policy is not None else None)
    if two_wheeler is not None:
        two_wheeler.prune(timestamp)
    rx1, ry1, rx2, ry2 = config.ROI_BOUNDARY
    ids = detections.tracker_id
    classes = detections.class_id
    confidences = getattr(detections, "confidence", None)

    # 2026-11-22 - 비교 모드의 원본 ID는 유지하고 실제 접근 모드만 보수적 ID 연속성을 적용함.
    linked_ids = {}
    if getattr(calculator, 'mode', '') == 'approach' and getattr(config, 'TRACK_RELINK_ENABLED', True):
        linked_ids = calculator.continuity.resolve(
            [(ids[i] if ids is not None else None, classes[i] if classes is not None else None,
              tuple(float(v) for v in detections.xyxy[i])) for i in range(len(detections))], timestamp)

    for i in range(len(detections)):
        ident = ids[i] if ids is not None else None
        source_id = int(ident) if ident is not None else None
        ident = linked_ids.get(source_id, ident)
        cls = classes[i] if classes is not None else None
        cls = int(cls) if cls is not None else None
        confidence = float(confidences[i]) if confidences is not None else None
        raw_box = tuple(float(v) for v in detections.xyxy[i])
        row = {"track_id": int(ident) if ident is not None else None,
               "class_id": cls, "class_name": names.get(cls, "unknown"), "confidence": confidence,
               "eligible": False, "raw_valid": False, "state": "UNASSESSED",
               "small_warning_reason": "NOT_EVALUATED"}
        row.update(source_track_id=source_id, track_relinked=source_id is not None and source_id != ident)
        telemetry["observations"].append(row)

        if len(raw_box) != 4 or not all(math.isfinite(v) for v in raw_box):
            row["reason"] = "INVALID_BOX"
            if ident is not None:
                try:
                    invalid_id = int(ident)
                    calculator.reset(invalid_id)
                    selector.invalidate_filter_ttc(invalid_id)
                    if observation_guard is not None:
                        observation_guard.reset(invalid_id)
                except (TypeError, ValueError, OverflowError):
                    pass
            continue

        x1, y1, x2, y2 = raw_box
        w, h = x2 - x1, y2 - y1
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        in_roi = rx1 <= cx <= rx2 and ry1 <= cy <= ry2
        height_pass = h >= config.MIN_BOX_HEIGHT
        row.update(x1=x1, y1=y1, x2=x2, y2=y2, width_px=w, height_px=h,
                   center_x=cx, side=camera_side(raw_box, config.WINDOW_WIDTH),
                   in_roi=in_roi, height_pass=height_pass)

        if ident is None or int(ident) < 0 or cls is None:
            row["reason"] = "UNTRACKED_OR_NO_CLASS"
            continue
        ident = int(ident)
        if ident in raw_observed:
            row["reason"] = "DUPLICATE_ID"
            continue
        raw_observed.add(ident)

        # 2026-11-17 - ROI 검사 전 관측 연속성을 검사하고 단절 시 TTC 및 접근 판단 이력을 초기화함.
        observation_diag = (observation_guard.observe(ident, raw_box, timestamp, cls)
                            if observation_guard is not None else {})
        row.update(observation_diag)
        # 2026-11-25 - TTC 연속 횟수와 별도로 이륜차의 현재 박스에 부합하는 크기 이력만 검증함.
        extra_evidence = (two_wheeler.observe(ident, cls, raw_box, timestamp,
            observation_diag.get('clip_vertical', False), observation_diag.get('clip_horizontal', False))
            if two_wheeler is not None and getattr(calculator, 'mode', '') == 'approach' else {})
        # 2026-11-26 - 원본 박스의 폭 근거와 재연결 여부를 기록하고 검증된 경로만 계산기에 전달함.
        axis = selector.risk_policy.axis_evidence if selector.risk_policy is not None else None
        if axis is not None and getattr(calculator, 'mode', '') == 'approach':
            if observation_diag.get('observation_reset'):
                axis.reset(ident)
            axis_evidence, axis_diag = axis.observe(ident, cls, raw_box, timestamp,
                observation_diag.get('clip_vertical', False), observation_diag.get('clip_horizontal', False),
                source_id != ident)
            row.update(axis_diag)
            observation_diag.update(axis_diag)
            if axis_evidence:
                extra_evidence = axis_evidence
        if observation_diag.get('observation_reset'):
            calculator.reset(ident)
            selector.reset_track(ident, timestamp)
            for key in list(alerts.last_alert):
                if key[0] == ident:
                    del alerts.last_alert[key]
            telemetry['events'].append({'event': 'OBSERVATION_RESET', 'track_id': ident,
                                        'detail': observation_diag['observation_reset_reason']})

        # 2026-11-10 - ROI와 최소 높이 검사 전에 최초 박스를 기록하여 가장자리 출현 객체를 식별함.
        selector.observe_track(ident, raw_box, timestamp)

        legacy = getattr(calculator, 'mode', 'legacy') == 'legacy'
        early = getattr(calculator, 'mode', '') == 'approach'
        observe_height = config.MIN_BOX_HEIGHT if legacy else config.MIN_TRACK_HEIGHT
        if w <= 0 or h < observe_height or (not early and not in_roi):
            row["reason"] = ("INVALID_BOX" if w <= 0 or h <= 0 else
                             "OUTSIDE_ROI" if not in_roi else "TOO_SMALL")
            if ident in calculator.history:
                telemetry["events"].append({"event": "ID_RESET", "track_id": ident, "detail": row["reason"]})
            calculator.reset(ident)
            selector.invalidate_filter_ttc(ident)
            continue

        if not legacy and not early:
            old_family = calculator._families.get(ident)
            if old_family is not None and old_family != family(cls):
                calculator.reset(ident)
                selector.invalidate_filter_ttc(ident)
                telemetry['events'].append({'event': 'CLASS_FAMILY_RESET', 'track_id': ident,
                                            'detail': old_family + ' -> ' + family(cls)})
            calculator._families[ident] = family(cls)

        observed.add(ident)
        extra = (dict(warning_eligible=height_pass and in_roi,
                      external_evidence=extra_evidence,
                      vertical_clipped=observation_diag.get('clip_vertical', False),
                      horizontal_clipped=observation_diag.get('clip_horizontal', False)) if early else {})
        ttc, state = calculator.update_and_get_fsm(ident, w, h, y2, timestamp=timestamp, **extra)
        debug = calculator.last_debug.get(ident, {})
        debug.update(observation_diag)
        row.update(debug)
        row.update(eligible=height_pass and in_roi, state=state, reported_ttc_s=ttc,
                   reason=calculator.last_reason.get(ident, "UNKNOWN"))
        row['tracking_eligible'] = True

        # 2026-11-10 - 비교용 관측 이력과 경고 후보 조건을 분리하여 최소 박스 높이를 충족한 객체만 후보로 생성함.
        if not early and not height_pass:
            selector.invalidate_filter_ttc(ident)
            continue

        base_target = Target(ident, names.get(cls, "unknown"), tuple(map(int, raw_box)),
                             ttc, state, row["reason"], side=row["side"])
        target, filter_diag = selector.prepare_target(
            base_target, timestamp, ttc_valid=bool(debug.get("raw_valid", False)), debug=debug)
        row.update(filter_diag)
        row.update(state=target.state, reason=target.reason, reported_ttc_s=target.ttc)
        # 2026-11-24 - 작은 차량과 오토바이에 동일한 접근 조건을 적용하고 경고 후보 탈락 사유를 기록함.
        small_pass, small_reason = _small_warning_gate(
            early, cls, h, in_roi, height_pass, target, debug, observation_diag)
        row['small_warning_reason'] = small_reason
        row.update(small_warning_eligible=small_pass and in_roi and not height_pass,
                   eligible=in_roi and (height_pass or small_pass))
        if early and (not (height_pass or small_pass) or not in_roi):
            row.update(observed_risk_state=target.state, state='UNASSESSED',
                       reason='OBSERVING_OUTSIDE_ROI' if not in_roi else 'OBSERVING_SMALL',
                       main_eligible=False, main_filter_reason='OBSERVATION_ONLY')
            continue
        targets.append(target)

    for ident in set(calculator.history) - observed:
        if calculator.last_reason.get(ident) != "MISSING":
            telemetry["events"].append({"event": "ID_MISSING", "track_id": ident, "detail": "not observed"})
        calculator.mark_missing(ident)

    # 2026-11-10 - 추적기에서 누락된 객체의 연속 TTC 근거를 초기화함.
    # 2026-11-10 - 동일 ID의 짧은 관측 누락에 대응하도록 가장자리 출현 정보를 TTL 동안 보존함.
    selector.finish_frame(raw_observed, timestamp)
    alerts.cleanup(calculator.history.keys())
    primary = selector.select(targets, timestamp)
    telemetry["alert_emitted"] = alerts.process(primary, timestamp)
    return targets, primary


class FrameClock:
    """파일 시간과 실제 처리 시간을 분리한다. 같은 프레임에는 같은 값을 사용."""
    def __init__(self, mode, file_time_mode="pts", fps=0):
        if mode not in ("live", "file") or file_time_mode not in ("pts", "fps"):
            raise ValueError("INPUT_MODE/FILE_TIME_MODE 설정을 확인하세요.")
        if mode == "file" and file_time_mode == "fps" and not (math.isfinite(fps) and fps > 0):
            raise ValueError("고정 FPS 시간 모드에는 정상적인 영상 FPS가 필요합니다.")
        self.mode, self.file_time_mode, self.fps = mode, file_time_mode, fps
        self.index = 0
        self.last = None

    def next(self, position_ms=0):
        if self.mode == "live":
            now = time.monotonic()  # 프레임 수신 직후 호출; 실제 촬영 시각과 차이 존재
        elif self.file_time_mode == "fps":
            now = self.index / self.fps  # 고정 FPS 영상에만 사용, 가변 FPS에는 부적합
        else:
            now = position_ms / 1000.0
        if not math.isfinite(now) or (self.last is not None and now <= self.last):
            raise ValueError(
                "프레임 시간이 증가하지 않습니다. 영상 타임스탬프를 확인하세요. "
                "고정 FPS 영상인 경우에만 FILE_TIME_MODE='fps'로 지정할 수 있습니다."
            )
        self.last = now
        self.index += 1
        return now


def process_frame(detections, names, calculator, selector, alerts, ble, timestamp):
    """전체 객체 계산 → MAIN 선정 → 단일 경보 → 같은 MAIN의 BLE → CSV 자료."""
    telemetry = {}
    logic_start = time.monotonic()
    targets, primary = process_tracking_data(
        detections, names, calculator, selector, alerts, timestamp, telemetry)
    # 서로 다른 객체의 최고 등급/최소 TTC를 조합하지 않는다.
    decision_ms = (time.monotonic()-logic_start)*1000
    publish_start = time.monotonic()
    telemetry['ble'] = ble.update(primary, timestamp)
    telemetry['timing'] = dict(decision_ms=decision_ms, ble_submit_ms=(time.monotonic()-publish_start)*1000)
    return targets, primary, telemetry


def camera_pipeline():
    if config.LIVE_CAMERA_PIPELINE:
        return config.LIVE_CAMERA_PIPELINE
    return (
        'libcamerasrc ! '
        f'video/x-raw, width={config.WINDOW_WIDTH}, height={config.WINDOW_HEIGHT}, '
        'framerate=30/1,format=RGBx ! videoconvert ! '
        'video/x-raw, format=BGR ! appsink drop=true max-buffers=1 sync=false'
    )


def open_live_camera(cv2, source):
    """라이브 카메라를 열고 실제 프레임 수신까지 확인한 뒤 반환한다."""
    max_attempts = 3
    required_frames = 3
    max_read_checks = 30
    retry_delay_s = 1.0

    for attempt in range(1, max_attempts + 1):
        print(f'[*] 카메라 초기화 시도 {attempt}/{max_attempts}')

        capture = cv2.VideoCapture(source, cv2.CAP_GSTREAMER)

        if not capture.isOpened():
            print('[!] 카메라 파이프라인 open 실패')
            capture.release()
            if attempt < max_attempts:
                time.sleep(retry_delay_s)
            continue

        print('[*] 카메라 파이프라인 open 성공 - 실제 프레임 확인 중...')

        valid_frames = 0
        for _ in range(max_read_checks):
            success, frame = capture.read()

            if success and frame is not None and frame.size > 0:
                valid_frames += 1
                print(f'[*] 카메라 프레임 확인 {valid_frames}/{required_frames}')

                if valid_frames >= required_frames:
                    print('[*] 카메라 초기화 정상 완료')
                    return capture
            else:
                valid_frames = 0

            time.sleep(0.03)

        print('[!] 파이프라인은 열렸지만 정상 프레임 스트림을 확보하지 못했습니다.')
        print('[*] 카메라를 release 후 다시 초기화합니다.')
        capture.release()

        if attempt < max_attempts:
            time.sleep(retry_delay_s)

    raise RuntimeError(
        '카메라 초기화 실패: 3회 재시도 후에도 정상 프레임을 받을 수 없습니다.'
    )


def run_collision_warning_system():
    global _udp_sock
    # 로직 테스트에는 장비 패키지가 필요하지 않도록 지연 import.
    import json
    from datetime import datetime, timezone
    import uuid
    import cv2
    import numpy as np
    from core_detector import DetectionEngine
    from visualizer import Visualizer
    from csv_logger import SessionLogger
    from ble_publisher import BLEPublisher

    # ble_manager.py에서 종료 신호(SIGTERM)를 보낼 때도 안전하게 파일을 닫도록 변환
    def _sigterm_handler(signum, frame):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, _sigterm_handler)

    if config.INPUT_MODE not in ('live', 'file'):
        raise ValueError("INPUT_MODE는 live 또는 file이어야 합니다.")
    if not math.isfinite(config.VIDEO_FPS) or config.VIDEO_FPS <= 0:
        raise ValueError('VIDEO_FPS는 양의 유한수여야 합니다.')
    calculator = TTCCalculator(config.TTC_HISTORY_FRAMES)
    selector = TargetSelector(config.TARGET_SWITCH_RATIO, config.TARGET_CONFIRM_SECONDS,
                              MainCandidateFilter(config), ApproachPolicy(config))
    alerts = AlertManager(config.DANGER_ALERT_INTERVAL, config.CAUTION_ALERT_INTERVAL)
    # 파일 재생은 분석용: 계산/CSV는 수행하되 실제 BLE 파일은 건드리지 않는다.
    ble = BLEPublisher(config.BLE_DATA_PATH, config.BLE_PERSIST_SECONDS,
                       config.BLE_ENABLED and config.INPUT_MODE == 'live',
                       asynchronous=getattr(config, 'BLE_ASYNC_FILE_ENABLED', True),
                       max_age=getattr(config, 'BLE_FILE_MAX_AGE_SECONDS', .5))
    shadow = None
    # 2026-11-18 - 조기 접근 모드와 기존 판단을 동일한 검출 결과 및 시각으로 비교함.
    shadow_mode = 'legacy' if calculator.mode in ('approach', 'trend') else 'trend'
    if getattr(config, 'TTC_SHADOW_ENABLED', False):
        shadow = (TTCCalculator(config.TTC_HISTORY_FRAMES, mode=shadow_mode),
                  TargetSelector(config.TARGET_SWITCH_RATIO, config.TARGET_CONFIRM_SECONDS,
                                 MainCandidateFilter(config), ApproachPolicy(config)),
                  AlertManager(emit=lambda message: None), BLEPublisher(enabled=False))
    detector = capture = writer = logger = directory = None
    runtime = {}
    status = 'error'
    frame_index = write_calls = failed_reads = 0
    headless_display = os.environ.get("HEADLESS_MODE", "0") == "1"

    def save_runtime():
        path = directory / 'runtime.json'
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(runtime, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(path)

    try:
        renderer = Visualizer()

        # 2026-11-12 - 라이브 모드에서는 Hailo 초기화보다 카메라를 먼저 열고
        # isOpened()뿐 아니라 실제 프레임이 연속으로 들어오는지 확인한다.
        live = config.INPUT_MODE == 'live'
        source = camera_pipeline() if live else config.VIDEO_PATH

        if live:
            capture = open_live_camera(cv2, source)
        else:
            capture = cv2.VideoCapture(source, cv2.CAP_ANY)
            if not capture.isOpened():
                status = 'capture_open_failed'
                raise RuntimeError(f'영상 입력을 열 수 없습니다: {source}')

        # 카메라 스트림 확보 후 Hailo 검출기를 초기화하고 더미 추론을 수행한다.
        detector = DetectionEngine()
        dummy = np.zeros((config.WINDOW_HEIGHT, config.WINDOW_WIDTH, 3), dtype=np.uint8)
        detector.get_vehicle_results(dummy)
        del dummy

        clock = FrameClock(config.INPUT_MODE, config.FILE_TIME_MODE, capture.get(cv2.CAP_PROP_FPS))
        root = Path(config.CSV_LOG_DIR)
        if not root.is_absolute():
            root = Path(__file__).resolve().parent / root

        # 새 녹화 세션 시작 전 SD카드 용량 자동 관리 수행
        _enforce_storage_limit(root, None)

        if config.CSV_ENABLED:
            logger = SessionLogger(root, config, Path(__file__).parent, config.CSV_FLUSH_SECONDS)
            directory = logger.directory
        else:
            directory = root / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ_') + uuid.uuid4().hex[:8])
            directory.mkdir(parents=True, exist_ok=False)

        _enforce_storage_limit(root, directory)

        runtime = {
            'version': 'APPROACH-ROBUST-20261127', 'status': 'initializing',
            'source': source, 'input_mode': config.INPUT_MODE,
            'ttc_mode': calculator.mode, 'shadow_mode': shadow_mode if shadow else None,
            'approach_policy': 'CAUTION evidence prepares DANGER; current evidence required; bounded recovery and separate release threshold',
            'side_basis': 'camera image; center_x < width/2 LEFT, otherwise RIGHT',
            'main_filter_policy': 'V3.1 edge filter restored, including 0.5s side-pass hold',
            'shadow_policy': 'CSV only; never drives primary, BLE or display',
            'timing_scope': 'decision_ms, ble_submit_ms, udp_send_ms separate logic; frames.csv reports asynchronous file completion; timing write excluded',
            'ble_file': str(ble.path.resolve()), 'ble_file_enabled': ble.enabled,
            'ble_persist_seconds': ble.persist_seconds,
            'ble_policy': 'DANGER only; ID/side/TTC from same current target; no held warning; receiver freshness timeout',
            'video_enabled': config.VIDEO_ENABLED,
            'video_file': 'annotated.mp4' if config.VIDEO_ENABLED else None,
            'playback_fps': config.VIDEO_FPS, 'codec_requested': config.VIDEO_CODEC,
            'video_opened': False, 'video_released': False,
            'frame_mapping': 'On a successful recording: video frame 1 corresponds to CSV frame_index 0',
            'timing': 'Use CSV timestamp_s/source_delta_s, not fixed-FPS playback time',
            'processing_ms_scope': 'Preprocess/inference/TTC/selection/alerts/BLE/drawing; excludes video/CSV writes and capture/display waits',
        }
        save_runtime()
        if config.VIDEO_ENABLED:
            writer = cv2.VideoWriter(str(directory / 'annotated.mp4'),
                cv2.VideoWriter_fourcc(*config.VIDEO_CODEC), config.VIDEO_FPS,
                (config.WINDOW_WIDTH, config.WINDOW_HEIGHT))
            if not writer.isOpened():
                status = 'video_open_failed'
                raise RuntimeError('동영상 저장기를 열 수 없습니다. 코덱/경로를 확인하거나 VIDEO_ENABLED=False로 시험하세요.')
            runtime['video_opened'] = True
        runtime['status'] = 'running'
        save_runtime()
        print(f'[*] FULL 통합본 기록 폴더: {directory}')
        # 2026-11-18 - 실행 중인 판단 모드와 비교 모드를 출력하여 적용 여부를 확인함.
        print(f'[*] TTC 모드: {calculator.mode} | 비교: {shadow_mode if shadow else "OFF"}')
        # 2026-11-25 - 수정본 버전과 비동기 기록 및 경고 대상 설정을 표시함.
        print(f'[*] 업데이트: 20261126 | BLE 파일 비동기: {ble.asynchronous} | CSV 비동기: {getattr(config, "CSV_ASYNC_ENABLED", False)}')
        print(f'[*] 작은 객체 조기 경고 클래스: {config.EARLY_SMALL_CLASSES}')
        print(f'[*] 저신뢰도 검출 진단: {config.DETECTION_DIAGNOSTICS and config.DETECTION_REJECT_DIAGNOSTICS}')
        print('[*] MAIN 선정 + 단일 경보 + BLE + CSV + 영상 (q / Ctrl+C 종료)')
        first_timestamp = None
        previous_receive = None
        while capture.isOpened():
            cycle_start = time.monotonic()
            success, frame = capture.read()
            receive_at = time.monotonic()
            capture_ms = (receive_at - cycle_start) * 1000
            if not success:
                failed_reads += 1
                if not live:
                    status = 'file_read_ended'
                    break
                if not headless_display:
                    try:
                        if cv2.waitKey(1) & 0xFF == ord('q'):
                            status = 'quit_key'
                            break
                    except Exception:
                        headless_display = True
                time.sleep(0.01)
                continue
            timestamp = clock.next(capture.get(cv2.CAP_PROP_POS_MSEC))
            if first_timestamp is None:
                first_timestamp = timestamp
            start = time.monotonic()
            display = cv2.resize(frame, (config.WINDOW_WIDTH, config.WINDOW_HEIGHT))
            canvas = display.copy()
            infer_start = time.monotonic()
            preprocess_ms = (infer_start - start) * 1000
            detections = detector.get_vehicle_results(display)
            detector_ms = (time.monotonic() - infer_start) * 1000
            logic_start = time.monotonic()
            targets, primary, telemetry = process_frame(
                detections, detector.vehicle_names, calculator, selector, alerts, ble, timestamp)
            # 2026-11-26 - 검출 세부 시간은 같은 프레임의 판단 시간과 함께 기록함.
            telemetry['timing'].update(getattr(detector, 'last_timing', {}))
            udp_start = time.monotonic()
            if live and config.BLE_ENABLED:
                telemetry['ble']['ble_udp_ok'] = _send_udp_to_ble_manager(primary, calculator, timestamp)
            telemetry["timing"]["udp_send_ms"] = (time.monotonic()-udp_start)*1000
            logic_ms = (time.monotonic() - logic_start) * 1000
            draw_start = time.monotonic()
            telemetry['detections'] = getattr(detector, 'last_diagnostics', [])
            renderer.draw_roi_zone(canvas)
            for target in targets:
                renderer.draw_target(canvas, target, primary is not None and target.track_id == primary.track_id)
            elapsed_ms = (time.monotonic() - start) * 1000
            renderer.draw_status(canvas, primary, len(calculator.history), elapsed_ms)
            stamp = f'Index:{frame_index} | t={timestamp - first_timestamp:.3f}s'
            cv2.putText(canvas, stamp, (8, config.WINDOW_HEIGHT - 12), cv2.FONT_HERSHEY_SIMPLEX,
                        .45, (0, 0, 0), 3, cv2.LINE_AA)
            cv2.putText(canvas, stamp, (8, config.WINDOW_HEIGHT - 12), cv2.FONT_HERSHEY_SIMPLEX,
                        .45, (255, 255, 255), 1, cv2.LINE_AA)
            drawing_ms = (time.monotonic() - draw_start) * 1000
            shadow_start = time.monotonic()
            if shadow is not None:
                _, shadow_primary, shadow_telemetry = process_frame(
                    detections, detector.vehicle_names, *shadow, timestamp)
                telemetry['shadow'] = shadow_telemetry
                telemetry['shadow_primary'] = shadow_primary
            shadow_ms = (time.monotonic() - shadow_start) * 1000
            video_start = time.monotonic()
            if writer is not None:
                writer.write(canvas)
                write_calls += 1
            video_ms = (time.monotonic() - video_start) * 1000
            display_start = time.monotonic()
            quit_key = False
            if not headless_display:
                try:
                    cv2.imshow('Smart Backpack FULL - MAIN Target', canvas)
                    quit_key = (cv2.waitKey(1) & 0xFF == ord('q'))
                except Exception:
                    headless_display = True
            display_ms = (time.monotonic() - display_start) * 1000
            csv_start = time.monotonic()
            if logger is not None:
                basis = 'receive_monotonic' if live else config.FILE_TIME_MODE
                logger.record_frame(frame_index, timestamp, basis, len(detections), targets,
                                    primary, calculator, selector, telemetry, elapsed_ms)
                csv_ms = (time.monotonic() - csv_start) * 1000
                if getattr(config, 'TIMING_ENABLED', True):
                    gap = None if previous_receive is None else receive_at - previous_receive
                    logger.record_timing(frame_index, timestamp, dict(
                        **telemetry["timing"], capture_wait_ms=capture_ms, preprocess_ms=preprocess_ms,
                        detector_ms=detector_ms, logic_ble_ms=logic_ms, drawing_ms=drawing_ms,
                        shadow_ms=shadow_ms, video_write_ms=video_ms,
                        display_wait_ms=display_ms, csv_record_ms=csv_ms,
                        cycle_before_timing_ms=(time.monotonic() - cycle_start) * 1000,
                        receive_gap_s=gap, slow_gap=gap is not None and gap > config.SLOW_FRAME_SECONDS))
            previous_receive = receive_at
            frame_index += 1

            # 900프레임(약 30초)마다 SD카드 용량 확인 및 오래된 로그 폴더 자동 정리
            if frame_index % 900 == 0:
                _enforce_storage_limit(root, directory)

            if quit_key:
                status = 'quit_key'
                break
        else:
            status = 'capture_closed'
    except KeyboardInterrupt:
        status = 'keyboard_interrupt'
        print('\n[*] 종료 요청: 기록 파일을 닫습니다.')
    finally:
        errors = []
        def cleanup(name, operation):
            try:
                operation()
                return True
            except Exception as exc:
                errors.append(f'{name}: {exc}')
                print(f'[!] {name} 종료 확인 필요: {exc}')
                return False
        if writer is not None:
            runtime['video_released'] = cleanup('video', writer.release)
        if capture is not None:
            cleanup('capture', capture.release)
        if detector is not None:
            close = getattr(detector, 'close', None)
            if callable(close):
                cleanup('detector', close)
        if logger is not None:
            cleanup('csv', logger.close)
            runtime['csv_logging'] = logger.status()
        if not headless_display:
            cleanup('windows', cv2.destroyAllWindows)
        if shadow is not None:
            shadow[0].reset(); shadow[1].reset(); shadow[2].reset(); shadow[3].reset()
        calculator.reset()
        selector.reset()
        alerts.reset()
        ble.reset()
        cleanup('ble_clear', lambda: ble.update(None, time.monotonic()))
        cleanup('ble_worker', ble.close)
        if config.INPUT_MODE == 'live' and config.BLE_ENABLED:
            _send_udp_to_ble_manager(None, calculator, time.monotonic())
        if _udp_sock is not None:
            cleanup('udp', _udp_sock.close)
            _udp_sock = None
        if directory is not None:
            runtime.update(status=status if not errors else status + '_cleanup_error',
                completed_frames=frame_index, video_write_calls_completed=write_calls,
                capture_read_failures=failed_reads, cleanup_errors=list(errors))
            cleanup('runtime', save_runtime)
            print(f"[*] 기록 종료 ({runtime['status']}): {directory}")


if __name__ == '__main__':
    run_collision_warning_system()
