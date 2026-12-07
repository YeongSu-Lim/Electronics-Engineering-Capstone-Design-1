"""사용자가 제공한 클래스별 HEF 파싱에 좌표 검사를 추가. 모델/색순서는 유지."""
import math


def family(class_id):
    # person/자전거/오토바이는 각각 구분. car/bus/truck만 같은 계열.
    return 'vehicle' if class_id in (2,5,7) else str(class_id)


def iou(a,b):
    iw=max(0.,min(a[2],b[2])-max(a[0],b[0]))
    ih=max(0.,min(a[3],b[3])-max(a[1],b[1]))
    overlap=iw*ih
    total=(a[2]-a[0])*(a[3]-a[1])+(b[2]-b[0])*(b[3]-b[1])-overlap
    return overlap/total if total>0 else 0.


def parse_classwise(raw, width, height, threshold, classes, nms_iou=.85,
                    diagnostic_min_conf=None, diagnostic_classes=(0, 1, 3),
                    diagnostic_limit=8, two_wheeler_iou=None):
    """raw[class_id][box]=[ymin,xmin,ymax,xmax,score]. 자동 형식 추측 없음."""
    if len(raw)!=80:
        raise ValueError('HEF 출력 형식 불일치: 클래스별 80개 묶음을 예상했습니다. raw 구조를 확인하세요.')
    candidates=[]; diagnostics=[]
    if two_wheeler_iou is not None and not 0 < two_wheeler_iou <= 1:
        raise ValueError('이륜차 중복 제거 IoU 범위를 확인하세요.')
    for cls, boxes in enumerate(raw):
        rejected_count = 0
        for index, values in enumerate(boxes):
            try:
                if len(values)<5: raise ValueError('short box')
                ymin,xmin,ymax,xmax,score=map(float,values[:5])
            except (TypeError,ValueError):
                raise ValueError('HEF 클래스별 박스는 [ymin,xmin,ymax,xmax,score]이어야 합니다.') from None
            if cls not in classes:
                continue
            if math.isfinite(score) and score < threshold:
                # 2026-11-24 - HEF가 반환한 저신뢰도 박스만 진단에 남기고 실제 추적 입력에서는 제외함.
                if (diagnostic_min_conf is not None and cls in diagnostic_classes
                        and rejected_count < diagnostic_limit
                        and 0 <= diagnostic_min_conf <= score < threshold
                        and all(math.isfinite(v) for v in (ymin, xmin, ymax, xmax))
                        and -.05 <= xmin < xmax <= 1.05 and -.05 <= ymin < ymax <= 1.05):
                    diagnostics.append(dict(stage='prefilter_rejected', class_id=cls,
                        confidence=score, source_index=index, x1=xmin*width, y1=ymin*height,
                        x2=xmax*width, y2=ymax*height, action='LOW_CONFIDENCE'))
                    rejected_count += 1
                continue
            row=dict(stage='parsed',class_id=cls,confidence=score,source_index=index,
                     x1=xmin*width,y1=ymin*height,x2=xmax*width,y2=ymax*height,action='ACCEPT')
            diagnostics.append(row)
            if not all(math.isfinite(v) for v in (ymin,xmin,ymax,xmax,score)) or not 0<=score<=1:
                row['action']='INVALID_NUMBER'; continue
            if not (-.05<=xmin<=1.05 and -.05<=xmax<=1.05 and -.05<=ymin<=1.05 and -.05<=ymax<=1.05):
                row['action']='INVALID_RANGE'; continue
            box=(max(0,int(xmin*width)),max(0,int(ymin*height)),
                 min(width-1,int(xmax*width)),min(height-1,int(ymax*height)))
            if box[2]<=box[0] or box[3]<=box[1]:
                row['action']='INVALID_GEOMETRY'; continue
            candidates.append((box,score,cls,row))
    kept=[]
    ordered = candidates if nms_iou is None else sorted(candidates,key=lambda item:-item[1])
    if nms_iou is None and two_wheeler_iou is not None:
        # 2026-11-25 - 다른 클래스의 입력 순서를 보존하면서 이륜차 중 높은 신뢰도 박스를 우선함.
        wheels = iter(sorted((item for item in candidates if item[2] in (1, 3)), key=lambda item:-item[1]))
        ordered = [next(wheels) if item[2] in (1, 3) else item for item in candidates]
    for box,score,cls,row in ordered:
        # 2026-11-25 - 동일 위치의 자전거와 오토바이 중복만 억제하고 사람 박스는 별도로 유지함.
        duplicate_two_wheeler = (two_wheeler_iou is not None and cls in (1, 3) and
            any(k[2] in (1, 3) and iou(box, k[0]) >= two_wheeler_iou for k in kept))
        if duplicate_two_wheeler or (nms_iou is not None and any(family(cls)==family(k[2]) and iou(box,k[0])>=nms_iou for k in kept)):
            row['action']='DUPLICATE_NMS'; continue
        kept.append((box,score,cls))
        diagnostics.append(dict(stage='pre_tracker',class_id=cls,confidence=score,
                                x1=box[0],y1=box[1],x2=box[2],y2=box[3],action='ACCEPT'))
    return kept,diagnostics
