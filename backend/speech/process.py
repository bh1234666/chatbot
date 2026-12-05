"""Serialized resident-worker transport; resource waits are not task deadlines."""
import json
import logging
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
import uuid

from .contracts import SpeechError

LOG = logging.getLogger(__name__)


def environment(configuration):
    env = dict(os.environ)
    env.update(PYTHONUTF8='1',PYTHONIOENCODING='utf-8',HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1')
    if os.name == 'nt' and not any(env.get(k) for k in ('LOGNAME','USER','LNAME','USERNAME')):
        env['USERNAME'] = os.getlogin()
    interpreter = Path(configuration['interpreter'])
    codec = interpreter.parent/'ffmpeg/bin'
    env['PATH'] = (str(codec)+os.pathsep if codec.is_dir() else '')+(env.get('PATH') or os.defpath)
    return env


class TransportLost(SpeechError):
    pass


class Worker:
    def __init__(self, configuration):
        self.responses = queue.Queue()
        self.state = {'state':'starting'}
        self.closed = False
        self.wait_observed = 0.0
        self.close_lock = threading.Lock()
        entry = configuration.get('worker_entrypoint') or str(Path(__file__).with_name('worker.py'))
        self.process = subprocess.Popen([configuration['interpreter'],entry,'--parent-pid',str(os.getpid())],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,encoding='utf-8',errors='replace',
            text=True,bufsize=1,cwd=str(Path(entry).parent),env=environment(configuration),
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        self.state['pid'] = self.process.pid
        self.threads = [threading.Thread(target=self._read,daemon=True),threading.Thread(target=self._logs,daemon=True)]
        for thread in self.threads:
            thread.start()

    def _read(self):
        try:
            for line in self.process.stdout:
                item = json.loads(line)
                if isinstance(item.get('runtime'),dict):
                    state = item['runtime']
                    if state.get('state') == 'waiting_for_gpu':
                        self.wait_observed = time.monotonic()
                    if state.get('state') != self.state.get('state'):
                        LOG.info('Speech worker %s: %s',self.process.pid,state.get('state'))
                    self.state = state
                if item.get('event') != 'state':
                    self.responses.put(item)
        except (ValueError,OSError) as exc:
            self.responses.put(TransportLost(str(exc)))
        finally:
            self.responses.put(TransportLost('Speech worker exited'))

    def _logs(self):
        try:
            for line in self.process.stderr:
                LOG.debug('Speech worker %s: %s',self.process.pid,line.rstrip())
        except (ValueError,OSError):
            pass

    def call(self, operation, timeout=900, **body):
        if self.closed or self.process.poll() is not None:
            raise TransportLost('Speech worker is not running')
        identity = uuid.uuid4().hex
        deadline = time.monotonic()+timeout
        try:
            self.process.stdin.write(json.dumps({'id':identity,'op':operation,**body},ensure_ascii=False)+'\n')
            self.process.stdin.flush()
        except (OSError,ValueError) as exc:
            raise TransportLost('Speech worker pipe closed') from exc
        while not self.closed:
            deadline = max(deadline,self.wait_observed+timeout)
            if time.monotonic() >= deadline:
                raise TransportLost('Speech worker I/O timeout')
            try:
                item = self.responses.get(timeout=min(.5,max(.01,deadline-time.monotonic())))
            except queue.Empty:
                continue
            if isinstance(item,Exception):
                raise item
            if item.get('id') != identity:
                raise TransportLost('Speech worker response identity mismatch')
            return item
        raise TransportLost('Speech worker stopped')

    def close(self):
        with self.close_lock:
            if self.closed:
                return
            self.closed = True
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
            for thread in self.threads:
                thread.join(timeout=2)
            for stream in (self.process.stdin,self.process.stdout,self.process.stderr):
                stream.close()


class ResidentProcess:
    def __init__(self):
        self.lock = threading.RLock()
        self.worker = None
        self.key = None
        self.stopped = False
        self.last_error = None

    def status(self):
        state = dict(self.worker.state) if self.worker else {'state':'stopped' if self.stopped else 'not_started'}
        if self.worker and self.worker.process.poll() is not None:
            state['state'] = 'stopped' if self.stopped else 'restarting'
        return {**state,'mode':'resident','last_transport_error':self.last_error}

    def perform(self, configuration, operation, **body):
        with self.lock:
            keys = ('interpreter','worker_entrypoint','model_dir','vendor_root','gpu_min_free_mib','gpu_pressure_reserve_mib')
            key = tuple(str(configuration.get(k,'')) for k in keys)
            # Recreate only lost local synthesis. This transport never sends QQ.
            for attempt in range(2):
                if self.stopped:
                    raise TransportLost('Speech module is stopping')
                try:
                    if self.worker and (self.key != key or self.worker.process.poll() is not None):
                        self.worker.close()
                        self.worker = None
                    if self.worker is None:
                        self.worker = Worker(configuration)
                        self.key = key
                        if self.stopped:
                            self.worker.close()
                            raise TransportLost('Speech module stopped during initialization')
                        response = self.worker.call('initialize',configuration=configuration)
                        if not response.get('ok'):
                            raise TransportLost(response.get('error','Initialization failed'))
                    response = self.worker.call(operation,timeout=float(configuration.get('timeout_seconds',900)),**body)
                    self.last_error = None
                    if not response.get('ok'):
                        raise SpeechError(response.get('error','Speech synthesis failed'))
                    return response
                except (TransportLost,OSError) as exc:
                    self.last_error = str(exc)
                    if self.worker:
                        self.worker.close()
                        self.worker = None
                    if attempt or self.stopped:
                        raise

    def maintain(self, configuration):
        if self.lock.acquire(blocking=False):
            try:
                return self.perform(configuration,'maintain')
            finally:
                self.lock.release()

    def park(self):
        with self.lock:
            if self.worker and self.worker.process.poll() is None:
                self.worker.call('park')

    def close(self):
        self.stopped = True
        if self.worker:
            self.worker.close()
