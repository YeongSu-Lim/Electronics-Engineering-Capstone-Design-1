# config.py
# ==============================================================================
# ROI 조절 및 흔들림(Jitter/Pitch/Yaw) 보정 파라미터 통합 관리 파일
# ==============================================================================

# ==============================================================================
# 1. [ROI (관심 영역) 및 화면 해상도 설정] ->  최우선 테스트 및 조절 항목
# ==============================================================================
WINDOW_WIDTH  = 640   # 화면 가로 크기 (px)
WINDOW_HEIGHT = 360   # 화면 세로 크기 (px)

# [ROI 설정 방식 선택]
# True : 아래 비율(0.0 ~ 1.0)로 ROI_BOUNDARY 자동 계산 (해상도 변경 및 면적 비율 조절에 유리)
# False: ROI_BOUNDARY_DIRECT의 픽셀 좌표(x1, y1, x2, y2)를 직접 사용
USE_RATIO_ROI = True

# [비율 기반 ROI] (main.py는 객체의 중심점(cx, cy)이 이 영역 안에 있는지 검사함)
# - 옆 차선 차량 오경보가 많으면: LEFT_RATIO를 높이고(예: 0.20), RIGHT_RATIO를 낮춤(예: 0.80)
# - 보행 중 가방이 위로 들려 원거리 객체가 ROI 밖으로 튀면(OUTSIDE_ROI): TOP_RATIO를 낮춤(예: 0.05)
ROI_LEFT_RATIO   = 0.15625   # 좌측 경계 비율 (640 기준 100px)
ROI_TOP_RATIO    = 20.0 / 360.0  # 2026-11-18 - 기존 테스트의 ROI 상단 20px를 유지함.
ROI_RIGHT_RATIO  = 0.84375   # 우측 경계 비율 (640 기준 540px)
ROI_BOTTOM_RATIO = 1.00000   # 하단 경계 비율 (360 기준 360px)

# [직접 픽셀 지정 ROI] (USE_RATIO_ROI = False 일 때만 적용)
ROI_BOUNDARY_DIRECT = (100, 20, 540, 360)  # (x1, y1, x2, y2)

if USE_RATIO_ROI:
    ROI_BOUNDARY = (
        int(round(WINDOW_WIDTH * ROI_LEFT_RATIO)),
        int(round(WINDOW_HEIGHT * ROI_TOP_RATIO)),
        int(round(WINDOW_WIDTH * ROI_RIGHT_RATIO)),
        int(round(WINDOW_HEIGHT * ROI_BOTTOM_RATIO)),
    )
else:
    ROI_BOUNDARY = ROI_BOUNDARY_DIRECT

# [객체 최소 크기 조건]
# - MIN_BOX_HEIGHT: 기본 경보 후보의 최소 높이이며 approach 모드는 아래 작은 차량 예외 조건을 별도로 적용함.
#   (값을 낮추면 원거리부터 감지하지만 흔들림 오경보가 늘고, 높이면 근거리에서만 안정적으로 경보함)
MIN_BOX_HEIGHT   = 90   # 경보 허용 최소 박스 높이 (px) [테스트 범위: 70 ~ 110]
MIN_TRACK_HEIGHT = 20   # 2026-11-18 - approach 모드의 사전 관측 최소 높이를 지정함.


# ==============================================================================
# 2. [흔들림 보정 A: TTC 계산 및 박스 노이즈 필터] -> 흔들림 튜닝 핵심 항목
# ==============================================================================
# [TTC 계산 모드 선택]
# - 'legacy': 5프레임 이력 기반 계산 (빠른 반응, 아래 허용오차 파라미터로 흔들림 보정)
# - 'trend' : 시간 윈도우 내 Theil-Sen 중앙값 기울기 및 R2 품질 기반
# 2026-11-18 - approach 모드에서 기존 legacy 판단과 검증된 조기 접근 판단을 함께 사용함.
TTC_MODE = 'approach'  # 2026-11-18 - 원거리 관측과 연속 팽창 기반 접근 판단을 적용함.
TTC_SHADOW_ENABLED = True  # 2026-11-18 - approach 실행 시 기존 legacy 판단을 동일 관측으로 비교 기록함.

# 2026-11-18 - 조기 접근의 관측 시간과 폭·높이 추세 검증 기준을 지정함.
FAST_GROWTH_WINDOW_SECONDS   = 0.35
FAST_GROWTH_MIN_SPAN_SECONDS = 0.15
FAST_GROWTH_MIN_SAMPLES      = 4
FAST_GROWTH_MIN_R2           = 0.80
FAST_GROWTH_AXIS_BALANCE     = 0.50

# --- [공통 및 Legacy 모드 흔들림 보정 파라미터] ---
TTC_HISTORY_FRAMES   = 5     # TTC 계산 및 이동평균에 사용할 프레임 수 [테스트 범위: 4 ~ 8]
TTC_MAX_GAP_SECONDS  = 0.5   # 객체가 화면/ROI에서 사라진 후 이력 유지 시간(초) [테스트 범위: 0.3 ~ 0.8]
TTC_MAX_GROWTH_RATIO = 0.20  # 이력 구간 내 sqrt(면적) 최대 증가율 (초과 시 GROWTH_FILTER로 노이즈 차단)
                             # 2026-11-18 - 기존 상한을 보존하고 별도 팽창 검증 경로로 빠른 접근을 판단함.

# [신규 보정값] 보행 시 가방 상하 흔들림(Pitch) 및 검출 박스 미세 떨림(Jitter) 허용 오차
# (기존 0.0으로 두면 기존 코드와 100% 동일하게 동작하며, 흔들림 보정 테스트 시 값을 조절함)
# 1) TTC_MIN_DELTA_Y2_PX: 가방이 위로 들릴 때 접근 객체의 하단(y2)이 일시적으로 위로 올라가도(음수)
#    APPROACH_GATE_FAILED로 초기화하지 않도록 허용하는 값 (추천 테스트값: -5.0 ~ -15.0)
TTC_MIN_DELTA_Y2_PX = 0.0
# 2) TTC_RECENT_SHRINK_TOLERANCE_PX: 1프레임 미세 떨림으로 박스 크기(sqrt(w*h))가 직전 프레임보다
#    살짝 작아져도 NO_RECENT_EXPANSION으로 초기화하지 않도록 허용하는 값 (추천 테스트값: 1.0 ~ 3.0)
TTC_RECENT_SHRINK_TOLERANCE_PX = 0.0

# --- [Trend 모드 전용 흔들림 보정 파라미터] (TTC_MODE='trend' 또는 Shadow 분석용) ---
TTC_TREND_WINDOW_SECONDS   = 0.20  # 추세선 계산 시간 윈도우(초) [테스트 범위: 0.20 ~ 0.45]
TTC_MIN_SPAN_SECONDS       = 0.08  # 추세 계산 최소 시간 간격(초)
TTC_MIN_SAMPLES            = 3     # 추세 계산 최소 샘플 수 [테스트 범위: 3 ~ 6]
TTC_MIN_TREND_R2           = 0.60  # 박스 팽창 선형성(R2) 최소 기준 (흔들림이 심해 UNSTABLE_TREND가 많으면 0.45로 하향)
TTC_UNCERTAIN_HOLD_SECONDS = 0.20  # 흔들림으로 추세가 일시 불안정할 때 이전 경보를 유지하는 시간(초)
TTC_SINGLE_STEP_RATIO      = 0.35  # 0.1초 내 단일 프레임 크기 급변(BOX_JUMP) 격리 비율
TTC_MAX_ASPECT_RATIO_JUMP  = 1.60  # 단일 프레임 가로/세로 비율 급변 격리 기준


# ==============================================================================
# 3. [흔들림 보정 B: 위험(DANGER) 진입 확정 및 경보 임계값]
# ==============================================================================
THRESHOLD_DANGER  = 2.0   # 위험(빨강, BLE 알림) TTC 기준 시간(초) [테스트 범위: 1.5 ~ 2.5]
THRESHOLD_CAUTION = 5.0   # 주의(노랑, 내부 접근 확인 시작) TTC 기준 시간(초) [테스트 범위: 4.0 ~ 6.0]

# [연속 접근 확정 조건] (순간적인 가방 흔들림으로 인한 1~2프레임 오경보 차단)
TTC_DANGER_STREAK        = 3     # TTC 계산기 내부에서 DANGER 판정에 필요한 연속 프레임 수
APPROACH_CONFIRM_SAMPLES = 3     # 주의/위험 구간에서 연속으로 접근이 확인되어야 하는 최소 샘플 수
APPROACH_CONFIRM_SECONDS = 0.10  # 위 접근 근거가 유지되어야 하는 최소 시간(초) [오경보 시 0.15~0.20으로 상향]


# ==============================================================================
# 4. [흔들림 보정 C: 화면 측면(Edge) 진입 필터 및 타겟 교체]
# ==============================================================================
# 가방이 좌우로 회전(Yaw)하거나 흔들릴 때 가장자리 객체의 오경보/측면 통과를 제어함
MAIN_FILTER_ENABLED      = True
MAIN_EDGE_FILTER_ENABLED = True
MAIN_EDGE_MARGIN_PX      = 10    # 화면 좌/우 끝에서 몇 px 이내에 최초 등장하면 측면 진입(EDGE_ENTRY)으로 볼지 설정

# [측면 통과(SIDE_PASS) vs 실제 접근 구분]
MAIN_EDGE_MOTION_WINDOW_SECONDS = 0.40  # 횡이동 관찰 시간 윈도우(초)
MAIN_EDGE_LATERAL_MIN_PX        = 20    # 윈도우 내 중심점(cx) 이동량이 이 값(px) 이상이면 측면 통과로 간주해 차단
                                        # (보행 좌우 흔들림 때문에 정면 접근이 EDGE_SIDE_PASS로 차단되면 25~35로 상향)
MAIN_EDGE_SIDE_PASS_HOLD_SECONDS = 0.50 # 측면 통과 판정 후 MAIN 후보 재진입 금지 시간(초)

# [측면 객체의 박스 높이(Height) 증가 추세 확인]
MAIN_EDGE_APPROACH_WINDOW_SECONDS          = 0.35  # 높이 추세 관찰 윈도우(초)
MAIN_EDGE_APPROACH_MIN_SAMPLES             = 4     # 최소 관측 샘플 수
MAIN_EDGE_APPROACH_MIN_SPAN_SECONDS        = 0.10  # 최소 관측 시간(초)
MAIN_EDGE_APPROACH_MIN_HEIGHT_GROWTH_RATIO = 0.02  # 앞/뒤 구간 중앙값 대비 최소 높이 증가율 (2%)
MAIN_EDGE_APPROACH_MIN_HEIGHT_SLOPE_PX_S   = 0.0   # 최소 높이 증가 기울기 (px/s)
MAIN_FILTER_TRACK_TTL_SECONDS              = 1.20  # 측면 출현 이력 보존 시간(초)

# [동일 위험 등급 내 타겟 깜빡임 방지 (Hysteresis)]
TARGET_SWITCH_RATIO    = 0.20  # 새 객체의 TTC가 기존 타겟보다 20% 이상 짧아야 타겟 교체 도전
TARGET_CONFIRM_SECONDS = 0.30  # 위 조건이 0.3초 이상 지속되어야 최종 타겟 교체

# [CSV 분석 전용 진단 파라미터] (실제 경보 차단에 관여하지 않음)
MAIN_TTC_TREND_DIAGNOSTICS_ENABLED = True
MAIN_TTC_TREND_WINDOW_SECONDS      = 0.40
MAIN_TTC_TREND_MAX_SAMPLES         = 12
MAIN_TTC_TREND_MIN_SAMPLES         = 6
MAIN_TTC_TREND_MIN_SPAN_SECONDS    = 0.18
MAIN_TTC_TREND_MIN_SLOPE_S_PER_S   = 0.25
MAIN_TTC_TREND_MIN_DROP_RATIO      = 0.05
MAIN_EDGE_RELEASE_MARGIN_PX        = 20
MAIN_EDGE_RELEASE_MIN_SAMPLES      = 3
MAIN_EDGE_CLOSE_HEIGHT_RATIO       = 2.0 / 3.0


# ==============================================================================
# 5. [탐지 모델(Hailo YOLO) 및 추적기(ByteTrack) 설정]
# ==============================================================================
VEHICLE_MODEL_HEF = 'yolov8s.hef'
# COCO 클래스: 0:사람, 1:자전거, 2:승용차, 3:오토바이, 5:버스, 7:트럭
VEHICLE_CLASSES   = [0, 1, 2, 3, 5, 7]
VEHICLE_CONF      = 0.25   # 객체 탐지 최소 확신도 [오검출 많으면 0.30~0.35로 상향]
INFERENCE_SIZE    = 640    # 모델 입력 해상도
DETECTOR_DUPLICATE_IOU = None  # 클래스 간 중복 박스 제거 IoU (필요 시 0.85 설정)

# [ByteTrack 추적기 파라미터] (흔들림 발생 시 Track ID가 끊기지 않도록 제어)
BYTETRACK_MATCH_THRESH       = 0.8  # 매칭 임계값 (흔들림으로 ID가 자주 바뀌면 0.7로 하향 테스트)
BYTETRACK_MIN_CONSEC_FRAMES  = 1    # 최초 트랙 생성에 필요한 연속 프레임 수


# ==============================================================================
# 6. [시스템 입출력 / 카메라 / BLE / 로깅 설정]
# ==============================================================================
INPUT_MODE            = "live"          # 실시간 카메라: 'live' / 녹화 영상 테스트: 'file'
VIDEO_PATH            = 'walk_test.mp4' # INPUT_MODE='file'일 때 사용할 영상 경로
FILE_TIME_MODE        = "pts"           # 'pts'(타임스탬프 기준) 또는 'fps'(고정 프레임 간격)
LIVE_CAMERA_PIPELINE  = None            # 커스텀 GStreamer 파이프라인 필요 시 문자열 입력
CAMERA_WARMUP_SECONDS = 3.0

# [알림 쿨타임 및 BLE 전송]
DANGER_ALERT_INTERVAL  = 0.50  # 위험 콘솔/이벤트 재알림 간격(초)
CAUTION_ALERT_INTERVAL = 1.50
BLE_ENABLED            = True
BLE_DATA_PATH          = 'shared_ble_data.txt'
BLE_PERSIST_SECONDS    = 0.0
BLE_FRESHNESS_SECONDS  = 0.50  # 수신 후 이 시간이 지난 오래된 위험 데이터는 앱 전송 차단
BLE_NOTIFY_POLL_SECONDS = 0.05

# [녹화 및 CSV 계측 로그]
CSV_ENABLED           = True
CSV_LOG_DIR           = "logs"
CSV_FLUSH_SECONDS     = 1.0
VIDEO_ENABLED         = True
VIDEO_FPS             = 30.0
VIDEO_CODEC           = 'mp4v'
DETECTION_DIAGNOSTICS = True
TIMING_ENABLED        = True
SLOW_FRAME_SECONDS    = 0.10

# [SD카드 용량 자동 관리 (루프 레코딩) 설정]
STORAGE_AUTO_MANAGE      = True   # True면 용량 부족 시 가장 오래된 녹화 폴더 자동 삭제
STORAGE_MIN_FREE_PERCENT = 15.0   # 최소 확보할 디스크 여유 공간 비율 (%)
STORAGE_MIN_FREE_MB      = 2048   # 최소 확보할 디스크 여유 용량 (MB, 기본 2GB)
STORAGE_MAX_SESSIONS     = 50     # 최대 보관할 녹화 세션 폴더 개수

# [화면 표시 색상 (BGR)]
COLOR_DANGER   = (0, 0, 255)    # 위험 (빨강)
COLOR_CAUTION  = (0, 255, 255)  # 주의 (노랑)
COLOR_SAFE     = (0, 255, 0)    # 안전 (초록)
COLOR_ROI_LINE = (255, 0, 0)    # ROI 경계선 (파랑)

# 2026-11-22 - 충분한 팽창 근거가 확인된 작은 차량만 위험 후보 진입을 허용함.
EARLY_SMALL_WARNING_ENABLED = True
EARLY_SMALL_MIN_HEIGHT = 40
# 2026-11-24 - 작은 오토바이도 기존 차량과 동일한 접근 검증 후 조기 위험 후보에 포함함.
# 2026-11-25 - 자전거로 분류된 이륜차도 동일한 크기와 접근 검증을 적용함.
EARLY_SMALL_CLASSES = (1, 2, 3, 5, 7)
EARLY_SMALL_MIN_SPAN_SECONDS = 0.25
EARLY_SMALL_MIN_SAMPLES = 6
EARLY_SMALL_MIN_GROWTH = 0.12

# 2026-11-22 - 짧은 ID 단절을 위치 예측과 동일 클래스의 일대일 대응으로 연결함.
TRACK_RELINK_ENABLED = True
TRACK_RELINK_MAX_GAP_SECONDS = 0.45
TRACK_RELINK_MIN_IOU = 0.45
TRACK_RELINK_SCORE_MARGIN = 0.15

# 2026-11-22 - 공유 파일 기록 지연이 영상 처리를 차단하지 않도록 최신 패킷만 비동기로 기록함.
BLE_ASYNC_FILE_ENABLED = True
BLE_FILE_MAX_AGE_SECONDS = 0.50

# 2026-11-22 - 단기 추세가 불안정할 때 0.5초 구간의 양축 품질을 추가 검증함.
SUSTAINED_GROWTH_WINDOW_SECONDS = 0.50

# 2026-11-24 - 낮은 신뢰도로 제외된 사람과 이륜차를 추적 입력과 분리하여 제한된 수량만 기록함.
DETECTION_REJECT_DIAGNOSTICS = True
DETECTION_REJECT_MIN_CONF = 0.10
DETECTION_REJECT_CLASSES = (0, 1, 3)
DETECTION_REJECT_MAX_PER_CLASS = 8

# 2026-11-25 - 상하가 잘린 차량과 이륜차도 폭 증가 검증을 통과한 경우에만 위험 승격을 허용함.
OBS_CLIP_GUARD_CLASSES = (0, 1, 2, 3, 5, 7)
# 2026-11-25 - 자전거와 오토바이의 중복 박스만 제거하고 원래 클래스 표기를 보존함.
TWO_WHEELER_DUPLICATE_IOU = 0.85
TRACK_RELINK_TWO_WHEELER = True
# 2026-11-25 - 이륜차의 짧은 관측 누락 동안 크기 이력만 보존하고 현재 관측으로 접근을 재검증함.
TWO_WHEELER_WINDOW_SECONDS = 0.85
TWO_WHEELER_MAX_GAP_SECONDS = 0.85
TWO_WHEELER_MIN_SAMPLES = 6
TWO_WHEELER_MIN_SPAN_SECONDS = 0.25
# 2026-11-25 - 온전한 박스로 접근을 확인한 직후 측면 잘림 시 현재 높이 증가를 제한된 시간 동안 재검증함.
SIDE_CLIP_RECHECK_SECONDS = 0.20
SIDE_CLIP_MIN_HEIGHT_R2 = 0.90
# 2026-11-25 - CSV 기록 대기를 판단 처리와 분리하고 대기열 초과 및 기록 실패를 명시함.
CSV_ASYNC_ENABLED = True
CSV_QUEUE_BATCHES = 128
CSV_CLOSE_TIMEOUT_SECONDS = 5.0

# 2026-11-26 - 세로 잘림과 이륜차 박스 변형에서 현재 폭의 접근 근거를 제한적으로 검증함.
AXIS_APPROACH_ENABLED = True
AXIS_WINDOW_SECONDS = 0.5
AXIS_MIN_SPAN_SECONDS = 0.25
AXIS_MIN_SAMPLES = 6
AXIS_MIN_R2 = 0.90
AXIS_MIN_GROWTH = 0.12
AXIS_MIN_WIDTH = 80.0
AXIS_RECOVERY_SECONDS = 0.3
# 2026-11-26 - 이륜차 박스 붕괴 직후의 짧은 단절만 보수적인 일대일 대응으로 재연결함.
TRACK_RELINK_DEFORMED_ENABLED = True
TRACK_RELINK_DEFORMED_GAP = 0.25

# 2026-11-27 - 차량의 짧은 관측 누락과 위험 해제 경계를 개별 설정함.
APPROACH_EVIDENCE_WINDOW_SECONDS = 0.5
APPROACH_EVIDENCE_GAP_SECONDS = 0.2
APPROACH_DANGER_RELEASE_TTC = 2.5
APPROACH_SMOOTH_LAG_TTC = 2.3
APPROACH_LOW_TTC_MIN_SPAN_SECONDS = 0.1

# 2026-12-02 - 양축 팽창을 확인한 차량의 평활 TTC 허용 범위를 제한함.
APPROACH_DUAL_LAG_MAX_TTC = 2.5
