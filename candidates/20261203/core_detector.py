import numpy as np
import cv2
import config
import time
from hailo_platform import VDevice, HEF, ConfigureParams, InferVStreams
import supervision as sv
from detection_postprocess import parse_classwise

# ==========================================================
# [HAILO DETECTOR ENGINE]
# ==========================================================
class DetectionEngine:
    
    def __init__(self):
        print("[*] [하드웨어] Hailo NPU 하드웨어 가속기 초기화 및 모델 로딩 중...")
        self.target = VDevice()
        self.hef = HEF(config.VEHICLE_MODEL_HEF)

        from hailo_platform import HailoStreamInterface, InputVStreamParams, OutputVStreamParams

        self.configure_params = ConfigureParams.create_from_hef(hef=self.hef, interface=HailoStreamInterface.PCIe)
        self.network_group = self.target.configure(self.hef, self.configure_params)[0]
        
        self.active_context = self.network_group.activate(self.network_group.create_params())
        self.active_context.__enter__()
        
        input_vstreams_params = InputVStreamParams.make(self.network_group)
        output_vstreams_params = OutputVStreamParams.make(self.network_group)
        self.pipeline_context = InferVStreams(self.network_group, input_vstreams_params, output_vstreams_params)
        self.infer_pipeline = self.pipeline_context.__enter__()
        
        self.tracker = sv.ByteTrack(
            track_activation_threshold=config.VEHICLE_CONF,
            minimum_matching_threshold=getattr(config, "BYTETRACK_MATCH_THRESH", 0.8),
            minimum_consecutive_frames=getattr(config, "BYTETRACK_MIN_CONSEC_FRAMES", 1)
        )
        self._class_names = {0: 'person', 1: 'bicycle', 2: 'car', 3: 'motorcycle', 5: 'bus', 7: 'truck'}

    def get_vehicle_results(self, frame):
        
        # 2026-11-26 - 검출 지연을 입력 변환과 추론 및 후처리와 추적으로 구분해 계측함.
        started = time.monotonic()
        self.last_timing = {'detector_started_s': started}
        h_img, w_img = frame.shape[:2]
        
        # 1. 모델 입력 크기(640x640)에 맞게 프레임 리사이즈 및 전처리
        input_size = config.INFERENCE_SIZE
        resized_frame = cv2.resize(frame, (input_size, input_size))
        input_data = {self.hef.get_input_vstream_infos()[0].name: np.expand_dims(resized_frame, axis=0)}

        # 2. 추론 파이프라인 실행
        infer_started = time.monotonic()
        self.last_timing['model_preprocess_ms'] = (infer_started-started)*1000
        raw_outputs = self.infer_pipeline.infer(input_data)
        post_started = time.monotonic()
        self.last_timing['inference_ms'] = (post_started-infer_started)*1000
        
        # 3. 후처리 및 데이터 파싱
        xyxy_list, conf_list, class_id_list = [], [], []
        output_name = self.hef.get_output_vstream_infos()[0].name
        raw_vstream_data = raw_outputs[output_name][0]

        # 첨부 이미지의 클래스별 [ymin,xmin,ymax,xmax,score] 형식을 명시적으로 사용.
        parsed, self.last_diagnostics = parse_classwise(
            raw_vstream_data, w_img, h_img, config.VEHICLE_CONF,
            config.VEHICLE_CLASSES, config.DETECTOR_DUPLICATE_IOU,
            # 2026-11-24 - 저신뢰도 진단 설정을 연결하되 검출 및 추적 임계값은 유지함.
            diagnostic_min_conf=(getattr(config, 'DETECTION_REJECT_MIN_CONF', .10)
                if getattr(config, 'DETECTION_DIAGNOSTICS', False)
                and getattr(config, 'DETECTION_REJECT_DIAGNOSTICS', False) else None),
            diagnostic_classes=getattr(config, 'DETECTION_REJECT_CLASSES', (0, 1, 3)),
            diagnostic_limit=getattr(config, 'DETECTION_REJECT_MAX_PER_CLASS', 8),
            two_wheeler_iou=getattr(config, 'TWO_WHEELER_DUPLICATE_IOU', None))
        for box, score, class_id in parsed:
            xyxy_list.append(box)
            conf_list.append(score)
            class_id_list.append(class_id)

        # 빈 검출도 트래커에 전달해야 내부 프레임/소실 수명이 진행된다.
        # 여기서 조기 반환만 하면 검출이 없는 동안 트래커 시간이 멈춘다.
        if len(xyxy_list) == 0:
            detections = sv.Detections.empty()
        else:
            # 4. Supervision Detections 포맷팅
            detections = sv.Detections(
                xyxy=np.array(xyxy_list),
                confidence=np.array(conf_list),
                class_id=np.array(class_id_list).astype(int)
            )

        # 5. Tracker 업데이트 수행
        tracker_started = time.monotonic()
        self.last_timing['postprocess_ms'] = (tracker_started-post_started)*1000
        tracked_detections = self.tracker.update_with_detections(detections)
        ended = time.monotonic()
        self.last_timing.update(tracker_ms=(ended-tracker_started)*1000, detector_finished_s=ended)
        return tracked_detections

    @property
    def vehicle_names(self):
        return self._class_names

    def close(self):
        # main의 finally에서 명시적으로 해제. 중복 호출 시 이미 닫은 컨텍스트 제외.
        for name in ("pipeline_context", "active_context"):
            context = getattr(self, name, None)
            if context is not None:
                setattr(self, name, None)
                try:
                    context.__exit__(None, None, None)
                except Exception as exc:
                    print(f"[!] {name} 해제 확인 필요: {exc}")
        target = getattr(self, "target", None)
        if target is not None:
            self.target = None
            release = getattr(target, "release", None)
            if callable(release):
                try:
                    release()
                except Exception as exc:
                    print(f"[!] VDevice 해제 확인 필요: {exc}")

    def __del__(self):
        self.close()
