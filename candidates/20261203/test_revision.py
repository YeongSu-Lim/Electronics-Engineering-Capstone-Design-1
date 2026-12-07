"""HEF 구조/입력 검사/비교 전용 TTC/계측의 회귀검증. 실장비 시험 대체 아님."""
import csv
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import config
from detection_postprocess import parse_classwise
from ttc_calculator import TTCCalculator
from csv_logger import SessionLogger
from target_selector import TargetSelector
from alert_manager import AlertManager
from ble_publisher import BLEPublisher
from main import process_frame
from test_logic import Detections


class ParsingTests(unittest.TestCase):
    def raw(self, entries):
        raw=[[] for _ in range(80)]
        for cls,box in entries: raw[cls].append(box)
        return raw

    def test_class_index_and_normalized_coordinates(self):
        boxes,trace=parse_classwise(self.raw([(7,[.25,.1,.75,.5,.8])]),640,360,.25,[7],None)
        self.assertEqual(boxes,[((64,90,320,270),.8,7)])
        self.assertEqual([r['stage'] for r in trace],['parsed','pre_tracker'])

    def test_invalid_and_nonfinite_boxes_not_forwarded(self):
        raw=self.raw([(2,[0,0,.5,.5,.9]),(2,[0,.8,.5,.2,.9]),
                      (2,[0,math.nan,.5,.5,.9]),(2,[0,0,.5,2,.9])])
        boxes,trace=parse_classwise(raw,640,360,.25,[2],None)
        self.assertEqual(len(boxes),1)
        self.assertEqual({r['action'] for r in trace if r['action']!='ACCEPT'},
                         {'INVALID_GEOMETRY','INVALID_NUMBER','INVALID_RANGE'})

    def test_flat_parser_shape_fails_explicitly(self):
        with self.assertRaises(ValueError):parse_classwise([[0,0,1,1,.8,2]],640,360,.25,[2])

    def test_default_order_preserved_and_optional_vehicle_duplicates(self):
        raw=self.raw([(0,[.1,.1,.7,.7,.95]),(2,[.1,.1,.7,.7,.7]),(7,[.1,.1,.7,.7,.9])])
        boxes,_=parse_classwise(raw,640,360,.25,[0,2,7],None)
        self.assertEqual([b[2] for b in boxes],[0,2,7])
        boxes,trace=parse_classwise(raw,640,360,.25,[0,2,7],.85)
        self.assertEqual({b[2] for b in boxes},{0,7})
        self.assertEqual(sum(r['action']=='DUPLICATE_NMS' for r in trace),1)


class TrendTests(unittest.TestCase):
    def test_receding_and_stationary_never_raise_warning(self):
        for fn in (lambda i:150.,lambda i:150-i):
            c=TTCCalculator(mode='trend')
            for i in range(30):
                s=fn(i)
                self.assertEqual(c.update_and_get_fsm(1,s,s,200+i%2,timestamp=i/30)[1],'SAFE')

    def test_sustained_growth_not_rejected_for_twenty_percent_window(self):
        c=TTCCalculator(mode='trend');states=[];growth=[]
        for i in range(20):
            s=100+5*i
            states.append(c.update_and_get_fsm(1,s,s,200-i%3,timestamp=i/30)[1])
            growth.append(c.last_debug[1].get('growth_ratio',0))
        self.assertIn('DANGER',states)
        self.assertGreater(max(growth),.2)
        self.assertNotEqual(c.last_reason[1],'GROWTH_FILTER')

    def test_isolated_jump_does_not_create_danger(self):
        c=TTCCalculator(mode='trend')
        for i in range(10):c.update_and_get_fsm(1,100,100,200,timestamp=i/30)
        self.assertEqual(c.update_and_get_fsm(1,200,200,300,timestamp=10/30)[1],'SAFE')
        self.assertEqual(c.last_reason[1],'BOX_JUMP')
        self.assertEqual(c.update_and_get_fsm(1,100,100,200,timestamp=11/30)[1],'SAFE')

    def test_small_objects_accumulate_without_alert(self):
        c=TTCCalculator(mode='trend')
        for i in range(10):
            s=40+4*i
            self.assertEqual(c.update_and_get_fsm(1,s,s,200,timestamp=i/30)[1],'SAFE')
        self.assertGreater(len(c.history[1]),3)
        self.assertEqual(c.last_reason[1],'OBSERVING_SMALL')

    def test_hold_expires_without_refresh_and_all_memory_expires(self):
        c=TTCCalculator(mode='trend')
        for i in range(10):c.update_and_get_fsm(1,100+5*i,100+5*i,200,timestamp=i/30)
        end=c._warnings[1][0]
        self.assertEqual(c._uncertain(1,end+.1,'TEST')[1],'DANGER')
        self.assertEqual(c._uncertain(1,end+.21,'TEST')[1],'SAFE')
        c.expire_tracks(end+1)
        for name in ('history','ttc_history','danger_streak','last_debug','_warnings','_pending_boxes','_shapes','_families'):
            self.assertFalse(getattr(c,name))

    def test_missing_does_not_hold_primary(self):
        c=TTCCalculator(mode='trend')
        for i in range(10):c.update_and_get_fsm(1,100+5*i,100+5*i,200,timestamp=i/30)
        c.mark_missing(1)
        self.assertFalse(c._warnings)
        self.assertEqual(c.danger_streak[1],0)

    def test_tiny_direct_input_and_duplicate_time_do_not_crash(self):
        c=TTCCalculator(mode='trend')
        c.update_and_get_fsm(1,10,10,100,timestamp=0)
        c.expire_tracks(.1)
        c.update_and_get_fsm(1,100,100,100,timestamp=.1)
        self.assertEqual(c.update_and_get_fsm(1,110,110,110,timestamp=.1)[1],'SAFE')
        self.assertEqual(c.last_reason[1],'NON_INCREASING_TIME')


class RecordingTests(unittest.TestCase):
    def test_shadow_and_timing_are_separate_from_primary(self):
        def pipeline(mode):
            return (TTCCalculator(mode=mode),TargetSelector(),AlertManager(emit=lambda _:None),BLEPublisher(enabled=False))
        live=pipeline('legacy');shadow=pipeline('trend')
        with tempfile.TemporaryDirectory() as tmp:
            logger=SessionLogger(tmp,config,dataset_kind='SYNTHETIC_TEST')
            for i in range(12):
                det=Detections([(1,(150,100,250+5*i,200+5*i))])
                targets,primary,t=process_frame(det,{2:'car'},*live,i/30)
                before=dict(t['ble'])
                _,sp,st=process_frame(det,{2:'car'},*shadow,i/30)
                t.update(shadow=st,shadow_primary=sp,detections=[])
                self.assertEqual(before,t['ble'])
                logger.record_frame(i,i/30,'synthetic',1,targets,primary,live[0],live[1],t,1)
                logger.record_timing(i,i/30,{'capture_wait_ms':2,'csv_record_ms':3})
            logger.close()
            for name in ('frames','shadow_frames','timing'):
                with (logger.directory/(name+'.csv')).open(encoding='utf-8-sig') as h:
                    rows=list(csv.DictReader(h))
                self.assertEqual(len(rows),12)
            meta=json.loads((logger.directory/'metadata.json').read_text())
            self.assertEqual(meta['schema_version'],3)
            self.assertEqual(meta['config']['TTC_MODE'],'legacy')

if __name__=='__main__':unittest.main()
