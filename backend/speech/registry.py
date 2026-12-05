"""Selection and lifecycle are independent of any TTS implementation."""
import atexit
import json
import logging
import threading

from .contracts import CONTRACT_VERSION, SpeechError

LOG = logging.getLogger(__name__)


class SpeechRegistry:
    def __init__(self):
        self.modules = {}
        self.lock = threading.RLock()
        self.active = None
        self.stop_event = threading.Event()
        self.monitor = None

    def register(self, module, *, replace=False):
        if module.contract_version != CONTRACT_VERSION or not all(callable(getattr(module,k,None)) for k in
            ('readiness','synthesize','maintain','park','status','close')):
            raise SpeechError('Incompatible speech module contract')
        with self.lock:
            previous = self.modules.get(module.provider_id)
            if previous is not None and not replace:
                raise SpeechError('Speech module already registered')
            if previous is not None:
                previous.close()
            self.modules[module.provider_id] = module
            if previous is not None and self.active is previous:
                self.active = module

    def select(self, endpoint, configuration):
        identity = configuration.get('speech_module') or configuration.get('provider')
        if not identity and str(endpoint['address'])=='loopback://breeze':
            identity = 'local_breeze'
        with self.lock:
            return self.modules.get(identity)

    def status(self):
        module = self.active
        return {'module':module.provider_id,'contract':module.contract_version,**module.status()} if module else {'state':'not_started'}

    def start(self, store):
        from ..specialist_only_profile import forbidden_tool
        if forbidden_tool('speech.tts'):
            return
        if self.monitor and self.monitor.is_alive():
            return
        self.stop_event.clear()
        def run():
            while not self.stop_event.is_set():
                try:
                    with store.connect() as tx:
                        rows = tx.execute("SELECT address,configuration_json FROM endpoints WHERE kind='tts' AND status='PUBLISHED' AND launch_mode!='disabled' ORDER BY updated_at DESC").fetchall()
                    config = json.loads(rows[0]['configuration_json'] or '{}') if rows else {}
                    module = self.select(rows[0],config) if rows else None
                    if self.active is not module:
                        if self.active:
                            self.active.park()
                        self.active = module
                    if module and not self.stop_event.is_set():
                        module.maintain(config)
                except Exception as exc:
                    if not self.stop_event.is_set():
                        LOG.warning('Speech module maintenance will retry: %s',exc)
                self.stop_event.wait(5)
        self.monitor = threading.Thread(target=run,name='speech-module-maintenance',daemon=True)
        self.monitor.start()

    def close(self):
        self.stop_event.set()
        for module in list(self.modules.values()):
            module.close()
        if self.monitor and self.monitor is not threading.current_thread():
            self.monitor.join(timeout=8)


speech_modules = SpeechRegistry()
from .breeze import BreezeModule
speech_modules.register(BreezeModule())
select_speech_module = speech_modules.select
atexit.register(speech_modules.close)
