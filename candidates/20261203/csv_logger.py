# 2026-11-10 - 기존 TTC 상태와 최종 위험 판단 및 객체별 좌우를 구분하여 기록함.
"""측정값을 실시간 CSV로 기록한다. 실제 정답 라벨은 자동으로 만들지 않는다."""
import csv
from datetime import datetime, timezone
import hashlib
from importlib import metadata
import json
import math
from pathlib import Path
import platform
import time
import uuid
from async_csv_writer import AsyncCSVWriter


FRAME_FIELDS = ["session_id", "frame_index", "timestamp_s", "time_basis", "source_delta_s",
    "tracked_count", "eligible_count", "main_candidate_count", "blocked_warning_count",
    "retained_ids", "primary_id", "primary_state",
    "primary_ttc_s", "pending_id", "pending_since_s", "alert_emitted", "processing_ms",
    "ble_enabled", "ble_track_id", "ble_state", "ble_ttc_s", "ble_held", "ble_write_ok"]
FRAME_FIELDS += ["primary_side", "ble_side", "ble_observed_at_s", "ble_udp_ok"]
# 2026-11-22 - 비동기 파일 완료 시각과 처리 시간을 현재 프레임의 제출 결과와 구분함.
FRAME_FIELDS += ['ble_file_queued','ble_file_completed_observed_at_s','ble_file_completed_ok',
                 'ble_file_write_ms','ble_file_queue_ms','ble_file_expired']
OBS_FIELDS = ['source_track_id','track_relinked','small_warning_eligible','growth_window_source', "session_id", "frame_index", "timestamp_s", "track_id", "class_id", "class_name",
    "confidence", "x1", "y1", "x2", "y2", "width_px", "height_px", "in_roi", "height_pass",
    "eligible", "reason", "size_px", "window_dt_s", "delta_size_px", "recent_delta_size_px",
    "delta_y2_px", "growth_ratio", "expansion_px_s", "candidate_ttc_s", "recent_expansion_pass",
    "growth_pass", "bottom_motion_pass", "window_expansion_pass", "raw_valid", "raw_ttc_s",
    "smoothed_ttc_s", "danger_streak", "state", "selected"]
OBS_FIELDS += ['observation_valid','sample_count','trend_r2','ttc_held','evidence_age_s','reported_ttc_s']
OBS_FIELDS += ['center_x','main_eligible','main_filter_reason','first_seen_edge','edge_side','edge_close',
    'height_ratio','center_dx_px','center_abs_dx_px','center_span_s','edge_outward','lateral_motion_large',
    'edge_released','edge_release_streak','height_trend_samples','height_trend_span_s',
    'height_growth_slope_px_s','height_growth_ratio','height_growth_pass','height_growth_status',
    'ttc_trend_samples','ttc_trend_span_s','ttc_trend_slope','ttc_trend_drop_ratio',
    'ttc_trend_pass','ttc_trend_status']
# 2026-11-27 - 접근 복구와 위험 해제 경계 및 평활 지연 보완 여부를 기록함.
OBS_FIELDS += ["approach_recovered", "approach_hysteresis", "approach_smooth_lag"]
OBS_FIELDS += ["side", "ttc_state", "ttc_reason", "approach_samples", "approach_span_s", "approach_confirmed"]
# 2026-11-18 - 경보 자격 이전의 관측 여부와 내부 접근 상태를 구분하여 기록함.
OBS_FIELDS += ['tracking_eligible', 'observed_risk_state', 'decision_source',
    'legacy_state', 'legacy_ttc_s', 'legacy_reason', 'early_state', 'early_ttc_s',
    'fast_ttc_s', 'fast_evidence_axis', 'fast_recent_growth', 'early_bottom_bypass',
    'fast_growth_valid', 'fast_growth_reason', 'fast_growth_samples', 'fast_growth_span_s',
    'fast_width_r2', 'fast_height_r2', 'fast_width_growth', 'fast_height_growth']
# 2026-11-17 - 박스 잘림 검증과 관측 이력 초기화 사유를 로그에 기록함.
OBS_FIELDS += ['observation_reset', 'observation_reset_reason', 'observation_iou',
    'observation_aspect_ratio', 'observation_size_ratio', 'clip_vertical', 'clip_horizontal',
    'clip_guard_applied', 'clip_evidence_valid', 'clip_reason', 'clip_samples', 'clip_span_s',
    'clip_width_r2', 'clip_width_growth']
TIMING_FIELDS = ['session_id','frame_index','timestamp_s','capture_wait_ms','preprocess_ms',
    'detector_ms','logic_ble_ms','drawing_ms','shadow_ms','video_write_ms','display_wait_ms',
    'csv_record_ms','cycle_before_timing_ms','receive_gap_s','slow_gap']
# 2026-11-24 - 작은 객체의 경고 자격 탈락 사유를 실제 위험 상태와 분리하여 기록함.
OBS_FIELDS += ['small_warning_reason']
# 2026-11-22 - 판단 계산과 파일 제출 및 UDP 전송 시간을 분리하여 기록함.
TIMING_FIELDS += ['decision_ms','ble_submit_ms','udp_send_ms']
# 2026-11-26 - 폭 접근 근거와 검출 세부 시간을 기록하여 미경고 및 처리 공백 원인을 구분함.
OBS_FIELDS += ['axis_valid','axis_reason','axis_mode','axis_ttc_s','axis_samples','axis_span_s','axis_width_r2']
TIMING_FIELDS += ['model_preprocess_ms','inference_ms','postprocess_ms','tracker_ms',
                  'detector_started_s','detector_finished_s']
DETECTION_FIELDS = ['session_id','frame_index','timestamp_s','stage','class_id','confidence',
    'source_index','source_track_id','track_relinked','track_id','x1','y1','x2','y2','action']
SHADOW_FIELDS = ['session_id','frame_index','timestamp_s','primary_id','primary_state','primary_ttc_s']
EVENT_FIELDS = ["session_id", "frame_index", "timestamp_s", "event", "track_id", "other_id", "detail"]
LABEL_FIELDS = ["session_id", "clip_id", "event_id", "entity_id", "track_id", "start_s", "end_s",
    "approach_label", "risk_label", "reference_time_s", "reference_type", "notes"]


def clean(value):
    # inf/NaN을 0으로 기록하지 않는다. 빈칸으로 두고 유효성/사유와 함께 읽는다.
    if value is None:
        return ""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else ""
    return value


class SessionLogger:
    def __init__(self, root="logs", config_module=None, source_dir=None,
                 flush_seconds=1.0, dataset_kind="REAL_UNLABELED"):
        if not math.isfinite(flush_seconds) or flush_seconds <= 0:
            raise ValueError("flush_seconds는 양의 유한수여야 합니다.")
        self.session_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_") + uuid.uuid4().hex[:8]
        self.directory = Path(root) / self.session_id
        self.directory.mkdir(parents=True, exist_ok=False)
        self.handles, self.writers = {}, {}
        self._worker = None
        self._batch = None
        self._closed = False
        self._warned = False
        self.flush_seconds = flush_seconds
        self.last_flush = time.monotonic()
        self.previous_timestamp = None
        self.previous_primary = None
        self.diagnostics = bool(getattr(config_module, 'DETECTION_DIAGNOSTICS', False))
        self.timing = bool(getattr(config_module, 'TIMING_ENABLED', False))
        self.shadow = bool(getattr(config_module, 'TTC_SHADOW_ENABLED', False))
        try:
            files = [("frames", FRAME_FIELDS), ("observations", OBS_FIELDS), ("events", EVENT_FIELDS)]
            if self.diagnostics: files.append(('detections',DETECTION_FIELDS))
            if self.timing: files.append(('timing',TIMING_FIELDS))
            if self.shadow: files.extend([('shadow_frames',SHADOW_FIELDS),('shadow_observations',OBS_FIELDS)])
            for name, fields in files:
                h = (self.directory / (name + ".csv")).open("w", newline="", encoding="utf-8-sig")
                self.handles[name] = h
                self.writers[name] = csv.DictWriter(h, fieldnames=fields, extrasaction="ignore")
                self.writers[name].writeheader()
            with (self.directory / "annotations_template.csv").open("w", newline="", encoding="utf-8-sig") as h:
                csv.writer(h).writerow(LABEL_FIELDS)
            cfg = {k: v for k, v in vars(config_module).items() if k.isupper()} if config_module else {}
            versions = {}
            for package in ("numpy", "supervision", "opencv-python", "opencv-python-headless", "hailort"):
                try:
                    versions[package] = metadata.version(package)
                except metadata.PackageNotFoundError:
                    versions[package] = "not_reported"
            hashes = {}
            if source_dir:
                for path in sorted(Path(source_dir).glob("*.py")):
                    hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
            info = {"session_id": self.session_id, "schema_version": 13, "dataset_kind": dataset_kind,
                "created_utc": datetime.now(timezone.utc).isoformat(), "config": cfg,
                "python": platform.python_version(), "platform": platform.platform(),
                "package_versions": versions, "source_sha256": hashes,
                "notes": ["폭 TTC는 일정 형상과 상대 접근을 가정한 영상상 추정치이며 거리 측정값이 아님", "detector_started_s/finished_s는 time.monotonic 기준이며 영상 PTS와 직접 비교하지 않음", "상태는 알고리즘 출력이며 정답이 아님", "빈 수치는 무효 또는 미계산",
                    "shadow_*는 별도 TTC 계산 실험이며 실제 MAIN/BLE/영상 표시와 무관",
                    "CAUTION은 내부 접근 확인용; 실제 알림은 현재 DANGER만 사용",
                    "ttc_state/ttc_reason은 선택된 계산 경로 출력; state/reason은 최종 접근 정책 결과",
                    "approach 모드의 decision_source는 LEGACY 또는 EARLY; legacy_*와 early_*는 개별 계산 결과",
                    "tracking_eligible은 사전 관측 여부; eligible은 ROI 내 기본 높이 또는 작은 차량 예외 충족 여부",
                    "observed_risk_state는 경보 자격 이전의 내부 상태이며 실제 알림을 의미하지 않음",
                    "side는 카메라 영상 기준이며 edge_side(최초 출현 위치)와 다름",
                    "MAIN V3: edge-born 객체는 최근 bbox height 증가 + 작은 center_x 횡이동을 만족해야 MAIN 후보",
                    "edge_released와 TTC trend는 진단값이며 MAIN 차단의 필수 조건이 아님",
                    "edge_close(height>=2/3)는 진단값이며 단독 차단 조건이 아님",
                    "ttc_held=1은 이전 유효 TTC 유지; evidence_age_s는 원래 근거의 나이",
                    "비동기 CSV 모드의 csv_record_ms는 행 구성 및 대기열 제출 시간이며 실제 기록/flush 시간은 runtime.json의 csv_logging에 별도 기록함",
                    "csv_logging의 dropped_batches/failed_batches/worker_error/close_timeout이 있으면 불완전한 로그로 취급함",
                    "detections.csv parsed=클래스/확률 통과 후 입력, pre_tracker=검사 후, post_tracker=관측 출력",
                    "prefilter_rejected/LOW_CONFIDENCE는 HEF 반환값 중 진단 하한 이상이면서 검출 임계값 미만인 일부 박스이며 추적 입력에 포함하지 않음",
                    "저신뢰도 진단은 설정된 클래스별 프레임당 최대 수량만 기록함; HEF 내부에서 제거된 출력 및 진단 하한 미만은 기록할 수 없음",
                    "small_warning_reason은 작은 객체 예외 조건의 최초 탈락 사유임; PASS도 MAIN 필터 통과나 실제 알림을 의미하지 않음",
                    "processing_ms는 추론/판단/그리기/BLE 제출 구간이며 비동기 파일 쓰기/영상/CSV/캡처/화면대기 제외",
                    "source_track_id는 원본 ByteTrack ID; track_id는 보수적 재연결 이후 논리 ID",
                    "ble_write_ok는 동기 기록 결과만 표시; 비동기는 ble_file_completed_observed_at_s와 ble_file_completed_ok를 함께 확인",
                    "ble_held는 항상 0. ble_write_ok/ble_udp_ok는 앱 수신·진동 확인이 아님",
                    "observations는 검출기/추적기 출력 이후이며 confidence/class prefilter 탈락은 미포함",
                    "입력 영상 및 HEF 바이트는 복사/해시하지 않음: 실험 파일을 별도 보관"]}
            (self.directory / "metadata.json").write_text(json.dumps(info, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            if getattr(config_module, 'CSV_ASYNC_ENABLED', False):
                self._flush()
                self._worker = AsyncCSVWriter(self._write_direct, self._flush, self._close_handles,
                    capacity=getattr(config_module, 'CSV_QUEUE_BATCHES', 128),
                    flush_seconds=flush_seconds,
                    close_timeout=getattr(config_module, 'CSV_CLOSE_TIMEOUT_SECONDS', 5.))
        except Exception:
            self.close()
            raise

    def _write(self, name, row):
        cleaned = {k: clean(v) for k, v in row.items()}
        if self._batch is not None:
            self._batch.append((name, cleaned))
        else:
            self._write_direct(name, cleaned)

    def _write_direct(self, name, row):
        self.writers[name].writerow(row)

    def _flush(self):
        for h in self.handles.values():
            if not h.closed: h.flush()

    def _submit(self, rows, frame_index, kind):
        ok = self._worker.submit(rows, frame_index, kind)
        if not ok and not self._warned:
            print('[!] CSV 기록 지연 또는 실패: 판단은 계속되며 기록 손실은 종료 결과에 남습니다.')
            self._warned = True
        return ok

    def status(self):
        return self._worker.snapshot() if self._worker else {'asynchronous': False}

    def record_frame(self, frame_index, timestamp, time_basis, detections_count, targets,
                     primary, calculator, selector, telemetry, processing_ms):
        if self._closed: raise RuntimeError('종료된 CSV 기록기입니다.')
        if self._worker is not None: self._batch = []
        base = {"session_id": self.session_id, "frame_index": frame_index, "timestamp_s": timestamp}
        primary_id = primary.track_id if primary else None
        self._write("frames", {**base, "time_basis": time_basis,
            "source_delta_s": None if self.previous_timestamp is None else timestamp - self.previous_timestamp,
            "tracked_count": detections_count, "eligible_count": len(targets),
            "main_candidate_count": sum(t.main_eligible and t.state in ("CAUTION", "DANGER") for t in targets),
            "blocked_warning_count": sum((not t.main_eligible) and t.state in ("CAUTION", "DANGER") for t in targets),
            "retained_ids": len(calculator.history),
            "primary_id": primary_id, "primary_side": primary.side if primary else "UNKNOWN", "primary_state": primary.state if primary else "NONE",
            "primary_ttc_s": primary.ttc if primary else None, "pending_id": selector.pending_id,
            "pending_since_s": selector.pending_since, "alert_emitted": telemetry["alert_emitted"],
            "processing_ms": processing_ms,
            **{k: telemetry.get('ble', {}).get(k) for k in FRAME_FIELDS if k.startswith('ble_')}})
        for observation in telemetry["observations"]:
            self._write("observations", {**base, **observation,
                "selected": primary_id is not None and observation.get("eligible", False) and observation.get("track_id") == primary_id})
        if self.diagnostics:
            for detection in telemetry.get('detections', []):
                self._write('detections', {**base, **detection})
            for observation in telemetry['observations']:
                self._write('detections', {**base, **observation, 'stage':'post_tracker',
                                          'action':observation.get('reason')})
        if self.shadow and 'shadow' in telemetry:
            sp = telemetry['shadow_primary']
            self._write('shadow_frames', {**base,'primary_id':sp.track_id if sp else None,
                'primary_state':sp.state if sp else 'NONE','primary_ttc_s':sp.ttc if sp else None})
            for observation in telemetry['shadow']['observations']:
                self._write('shadow_observations',{**base,**observation,
                    'selected':sp is not None and observation.get('eligible',False) and observation.get('track_id')==sp.track_id})
        events = list(telemetry["events"])
        if primary_id != self.previous_primary:
            events.append({"event": "PRIMARY_CHANGED", "track_id": primary_id,
                           "other_id": self.previous_primary, "detail": "current frame selection"})
        if telemetry["alert_emitted"]:
            events.append({"event": "ALERT_EMITTED", "track_id": primary_id,
                           "detail": primary.state})
        for event in events:
            self._write("events", {**base, **event})
        self.previous_primary = primary_id
        self.previous_timestamp = timestamp
        if self._worker is not None:
            rows, self._batch = self._batch, None
            return self._submit(rows, frame_index, 'frame')
        if time.monotonic() - self.last_flush >= self.flush_seconds:
            for h in self.handles.values():
                h.flush()
            self.last_flush = time.monotonic()

    def record_timing(self, frame_index, timestamp, row):
        if self._closed: raise RuntimeError('종료된 CSV 기록기입니다.')
        if self.timing:
            if self._worker is not None:
                record = dict(session_id=self.session_id,frame_index=frame_index,timestamp_s=timestamp,**row)
                return self._submit([('timing', {k:clean(v) for k,v in record.items()})], frame_index, 'timing')
            self._write('timing',dict(session_id=self.session_id,frame_index=frame_index,timestamp_s=timestamp,**row))

    def close(self):
        if self._closed: return
        self._closed = True
        if self._worker is not None:
            self._worker.close()
        else:
            self._close_handles()

    def _close_handles(self):
        for h in self.handles.values():
            if not h.closed:
                h.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
