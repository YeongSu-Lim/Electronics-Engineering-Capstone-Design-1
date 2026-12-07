"""2026-11-25 - CSV 저장을 단일 작업 스레드로 분리하고 기록 손실 및 종료 결과를 계측함."""
from queue import Queue, Empty, Full
from threading import Thread, Event, Lock
import time


class AsyncCSVWriter:
    def __init__(self, write, flush, close, capacity=128, flush_seconds=1., close_timeout=5.):
        if not isinstance(capacity, int) or capacity < 1 or not 0 < flush_seconds < float('inf') or not 0 < close_timeout < float('inf'):
            raise ValueError('비동기 CSV 대기열 및 종료 설정을 확인하세요.')
        self.write, self.flush, self.close_handles = write, flush, close
        self.flush_seconds, self.close_timeout = flush_seconds, close_timeout
        self.queue = Queue(capacity)
        self.stopping = Event()
        self.lock = Lock()
        self.stats = dict(asynchronous=True, submitted_batches=0, written_batches=0, dropped_batches=0,
                          failed_batches=0, dropped_frames=0, dropped_timing=0,
                          max_queue_batches=0, last_written_frame=None,
                          max_queue_wait_ms=0., max_write_flush_ms=0., max_write_frame=None, worker_error='',
                          max_write_started_s=None, max_write_finished_s=None,
                          drained=False, close_timeout=False)
        self.worker = Thread(target=self._run, name='csv-writer', daemon=True)
        self.worker.start()

    def submit(self, rows, frame_index, kind):
        # 2026-11-25 - 대기열이 가득 차도 판단 처리를 대기시키지 않고 프레임 단위 손실을 명시함.
        with self.lock:
            if not self.stopping.is_set() and not self.stats['worker_error']:
                try:
                    self.queue.put_nowait((tuple(rows), frame_index, kind, time.monotonic()))
                    self.stats['submitted_batches'] += 1
                    self.stats['max_queue_batches'] = max(self.stats['max_queue_batches'], self.queue.qsize())
                    return True
                except Full:
                    pass
            self.stats['dropped_batches'] += 1
            self.stats['dropped_frames' if kind == 'frame' else 'dropped_timing'] += 1
            return False

    def snapshot(self):
        with self.lock:
            return dict(self.stats, pending_batches=self.queue.qsize(), worker_alive=self.worker.is_alive())

    def _run(self):
        last_flush = time.monotonic()
        try:
            while not self.stopping.is_set() or not self.queue.empty():
                try:
                    rows, index, kind, submitted = self.queue.get(timeout=.05)
                except Empty:
                    continue
                started = time.monotonic()
                try:
                    with self.lock:
                        failed = bool(self.stats['worker_error'])
                    if failed:
                        with self.lock:
                            self.stats['failed_batches'] += 1
                        continue
                    for name, row in rows:
                        self.write(name, row)
                    if time.monotonic()-last_flush >= self.flush_seconds:
                        self.flush()
                        last_flush = time.monotonic()
                    finished = time.monotonic()
                    elapsed = (finished-started)*1000
                    with self.lock:
                        self.stats['written_batches'] += 1
                        if kind == 'frame': self.stats['last_written_frame'] = index
                        self.stats['max_queue_wait_ms'] = max(self.stats['max_queue_wait_ms'], (started-submitted)*1000)
                        if elapsed > self.stats['max_write_flush_ms']:
                            self.stats['max_write_flush_ms'] = elapsed
                            self.stats['max_write_frame'] = index
                            # 2026-11-26 - 최장 기록 지연의 시작과 종료 시각을 저장하여 검출 지연 구간과 대조함.
                            self.stats['max_write_started_s'] = started
                            self.stats['max_write_finished_s'] = finished
                except Exception as exc:
                    with self.lock:
                        self.stats['worker_error'] = f'{type(exc).__name__}: {exc}'
                        self.stats['failed_batches'] += 1
                finally:
                    self.queue.task_done()
        finally:
            try:
                try:
                    self.flush()
                finally:
                    self.close_handles()
            except Exception as exc:
                with self.lock:
                    self.stats['worker_error'] = f'{type(exc).__name__}: {exc}'
            with self.lock:
                self.stats['drained'] = (not self.stats['worker_error'] and self.queue.empty()
                    and self.stats['written_batches'] == self.stats['submitted_batches'])

    def close(self):
        self.stopping.set()
        self.worker.join(self.close_timeout)
        if self.worker.is_alive():
            with self.lock: self.stats['close_timeout'] = True
            raise TimeoutError('CSV 기록 종료 시간 초과; 남은 기록이 저장되지 않았을 수 있습니다.')
        state = self.snapshot()
        if state['worker_error']:
            raise OSError(state['worker_error'])
        if state['dropped_batches']:
            raise RuntimeError(f"CSV 대기열 손실 {state['dropped_batches']}개; 로그 완전성을 확인하세요.")
