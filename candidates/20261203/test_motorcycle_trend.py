"""2026-12-03 - 크기 흔들림과 관측 단절이 오토바이 접근 근거로 오인되지 않음을 검증함."""
import unittest
import config
from two_wheeler_evidence import TwoWheelerEvidence


class TrendTests(unittest.TestCase):
    def series(self, dims, cls=3, clip_at=None, times=None):
        evidence = TwoWheelerEvidence(config)
        result = []
        for i, (w,h) in enumerate(dims):
            result.append(evidence.observe(1, cls, (300-w/2, 130, 300+w/2, 130+h),
                times[i] if times else i*.051, False, i == clip_at))
        return [r.get('growth_window_source') == 'MOTORCYCLE_TREND' for r in result]

    def test_growing_motorcycle_with_height_jitter(self):
        dims = [(55,83),(66,90),(74,133),(77,137),(89,126),(92,165),(115,149),(110,158),(129,152)]
        self.assertTrue(any(self.series(dims)))
        self.assertFalse(any(self.series(dims, cls=2)))
        self.assertFalse(any(self.series(dims, cls=1)))
        self.assertFalse(self.series(dims, clip_at=len(dims)-1)[-1])

    def test_no_approach(self):
        for dims in ([(60,110+i%2*5) for i in range(12)],
                     [(130-i*3,180-i*4) for i in range(12)],
                     [(60,110)]*6+[(100,170)]*6,
                     [(60+i*4,110) for i in range(12)]):
            self.assertFalse(any(self.series(dims)))

    def test_no_evidence_across_gap(self):
        dims = [(55,83),(66,90),(74,133),(77,137),(89,126),(92,165),(115,149),(110,158),(129,152)]
        self.assertFalse(any(self.series(dims,times=[i*.051 + (.2 if i>=4 else 0) for i in range(9)])))

if __name__ == '__main__':
    unittest.main()
