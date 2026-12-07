"""기록된 추적 박스/수신 시각을 재생. 검출기·실제 카메라 성능 검증은 아님."""
import argparse
import csv
from collections import defaultdict,Counter
import json
from pathlib import Path
import sys


def read_complete_csv(path, allow_truncated_tail=False):
    """2026-11-24 - 전원 종료로 손상된 마지막 행만 명시적으로 제외하고 중간 손상은 오류로 처리함."""
    with path.open(encoding='utf-8-sig', newline='') as handle:
        reader = csv.reader(handle)
        header = next(reader)
        rows, rejected = [], []
        for line, values in enumerate(reader, 2):
            invalid = len(values) != len(header) or any('\0' in value for value in values)
            if invalid:
                rejected.append(line)
                continue
            if rejected:
                raise ValueError(f'{path.name}: 중간 손상 뒤 정상 행 발견; 자동 재생 중단함.')
            rows.append(dict(zip(header, values)))
    if rejected and not allow_truncated_tail:
        raise ValueError(f'{path.name}: 끝부분 손상 행 {rejected}; --allow-truncated-tail로 제외 가능함.')
    return rows, rejected


def run():
    p=argparse.ArgumentParser()
    p.add_argument('--code',required=True)
    p.add_argument('--logs',required=True)
    p.add_argument('--output',required=True)
    p.add_argument('--mode',choices=['legacy','trend','approach'])
    p.add_argument('--end-frame',type=int,help='포함할 마지막 프레임 번호(0부터 시작함)')
    # 2026-11-24 - 실내 구간의 이력은 재생하되 집계 범위를 구분하고 변경 설정을 명시적으로 적용함.
    p.add_argument('--start-frame', type=int, default=0, help='집계 시작 번호; 이전 프레임은 이력 준비용으로 재생함')
    p.add_argument('--config-overrides', help='기록 설정 위에 적용할 JSON 설정 파일 경로')
    p.add_argument('--allow-truncated-tail', action='store_true')
    args=p.parse_args()
    sys.path.insert(0,str(Path(args.code).resolve()))
    from main import process_frame
    from main_candidate_filter import MainCandidateFilter
    from approach_policy import ApproachPolicy
    from ttc_calculator import TTCCalculator
    from target_selector import TargetSelector
    from alert_manager import AlertManager
    from ble_publisher import BLEPublisher
    import config
    path=Path(args.logs)
    # 2026-11-25 - 비동기 기록 손실이 보고된 세션을 완전한 재생 자료로 오인하지 않도록 함.
    runtime_path = path/'runtime.json'
    if runtime_path.exists():
        logging = json.loads(runtime_path.read_text(encoding='utf-8')).get('csv_logging', {})
        if any(logging.get(k) for k in ('dropped_batches', 'failed_batches', 'worker_error', 'close_timeout')):
            raise ValueError('CSV 기록 손실 또는 실패가 보고된 세션입니다. 정상 세션으로 재검증하세요.')
    # 2026-11-18 - 같은 기록의 설정과 시각으로 비교하고 실행 모드만 선택적으로 변경함.
    metadata_path=path/'metadata.json'
    if metadata_path.exists():
        for key,value in json.loads(metadata_path.read_text(encoding='utf-8'))['config'].items():
            setattr(config,key,value)
    if args.mode: config.TTC_MODE=args.mode
    overrides = {}
    if args.config_overrides:
        overrides = json.loads(Path(args.config_overrides).read_text(encoding='utf-8'))
        if not isinstance(overrides, dict):
            raise ValueError('설정 덮어쓰기 파일은 JSON 객체여야 합니다.')
        for key, value in overrides.items():
            if not key.isupper() or not hasattr(config, key):
                raise ValueError(f'알 수 없는 설정: {key}')
            setattr(config, key, value)
    frames, bad_frames = read_complete_csv(path/'frames.csv', args.allow_truncated_tail)
    if args.end_frame is not None: frames=[f for f in frames if int(f['frame_index'])<=args.end_frame]
    obs=defaultdict(list)
    observations, bad_observations = read_complete_csv(path/'observations.csv', args.allow_truncated_tail)
    for row in observations: obs[int(row['frame_index'])].append(row)
    # 2026-11-24 - 불완전한 관측 프레임을 검출 없음으로 오해하지 않도록 기록 수량을 대조함.
    for f in frames:
        index = int(f['frame_index'])
        if len(obs[index]) != int(f['tracked_count']):
            raise ValueError(f'frame {index}: tracked_count와 온전한 관측 행 수가 다릅니다; --end-frame으로 범위를 제한하세요.')
    class Detections:
        def __init__(self,rows):
            # 2026-11-22 - 재연결된 로그를 원본 ID 입력으로 복원하여 동일 조건에서 재생함.
            self.tracker_id=[int(r.get('source_track_id') or r['track_id']) if r['track_id'] else None for r in rows]
            self.class_id=[int(r['class_id']) if r['class_id'] else None for r in rows]
            self.confidence=[float(r['confidence']) if r['confidence'] else float('nan') for r in rows]
            self.xyxy=[tuple(float(r[k]) if r[k] else float('nan') for k in ('x1','y1','x2','y2')) for r in rows]
        def __len__(self):return len(self.xyxy)
    calc=TTCCalculator(config.TTC_HISTORY_FRAMES)
    selector=TargetSelector(config.TARGET_SWITCH_RATIO,config.TARGET_CONFIRM_SECONDS, MainCandidateFilter(config), ApproachPolicy(config))
    alerts=AlertManager(emit=lambda _:None)
    ble=BLEPublisher(enabled=False)
    names={0:'person',1:'bicycle',2:'car',3:'motorcycle',5:'bus',7:'truck'}
    out=Path(args.output);out.mkdir(parents=True,exist_ok=True)
    states=Counter();mismatches=0;reason_counts=Counter();small_reasons=Counter();alert_events=[]
    from csv_logger import OBS_FIELDS, clean
    with (out/'frames.csv').open('w',newline='') as fh,(out/'observations.csv').open('w',newline='') as oh:
        fw=csv.DictWriter(fh,fieldnames=['frame_index','timestamp_s','primary_id','primary_state','primary_ttc_s','ble_state','ble_held','alert_emitted'])
        ow=csv.DictWriter(oh,fieldnames=OBS_FIELDS,extrasaction='ignore')
        fw.writeheader();ow.writeheader()
        for f in frames:
            i=int(f['frame_index']);t=float(f['timestamp_s'])
            targets,primary,telemetry=process_frame(Detections(obs[i]),names,calc,selector,alerts,ble,t)
            if i < args.start_frame:
                continue
            ident=primary.track_id if primary else '';state=primary.state if primary else 'NONE'
            mismatches+= str(ident)!=f['primary_id'] or state!=f['primary_state']
            states[state]+=1
            fw.writerow(dict(frame_index=i,timestamp_s=t,primary_id=ident,primary_state=state,
                             primary_ttc_s=primary.ttc if primary else '',
                             ble_state=telemetry['ble']['ble_state'],ble_held=telemetry['ble']['ble_held'],
                             alert_emitted=int(telemetry['alert_emitted'])))
            if telemetry['alert_emitted']:
                alert_events.append(dict(frame_index=i, timestamp_s=t, track_id=ident, state=state))
            for row in telemetry['observations']:
                ow.writerow({k:clean(v) for k,v in dict(frame_index=i,timestamp_s=t,**row).items()})
                reason_counts[row['reason']]+=1
                if row.get('class_id') == 3:
                    small_reasons[row.get('small_warning_reason', 'NOT_AVAILABLE')]+=1
    result=dict(frames=sum(states.values()), replayed_frames=len(frames), start_frame=args.start_frame,
                end_frame=args.end_frame, config_overrides=overrides, alert_events=alert_events,
                primary_counts=dict(states),primary_vs_recorded_mismatch_frames=mismatches,
                skipped_tail_lines=dict(frames=bad_frames,observations=bad_observations),
                motorcycle_small_warning_reasons=dict(small_reasons),
                reasons=dict(reason_counts),scope='Post-tracker replay; no detection/camera/radio rerun; not accuracy')
    (out/'summary.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':run()
