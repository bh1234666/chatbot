"""Resume original recovery owners only after this process's control handshake."""
import threading
import time

from .supervisor_channel import SupervisorChannel, SupervisorChannelUnavailable


class StartupRecoveryGate:
    def __init__(self, recover_runtime, recover_qq, *, channel_factory=None, clock=None):
        self._recover_runtime, self._recover_qq = recover_runtime, recover_qq
        self._channel_factory = channel_factory or SupervisorChannel.from_environment
        self._clock = clock or time.monotonic
        self._started = self._clock()
        self._lock = threading.Lock()
        self.runtime = {'requeued': 0, 'unknown': 0}
        self.qq = {'scheduled': 0, 'retained': 0}
        self.observation = {'state': 'pending', 'reason': None, 'wait_seconds': 0.0}
        self._runtime_done = self._qq_done = False

    def tick(self):
        with self._lock:
            if self._runtime_done and self._qq_done:
                return dict(self.observation)
            try:
                channel = self._channel_factory()
                if channel is not None:
                    channel.check()
            except SupervisorChannelUnavailable as exc:
                self.observation.update(state='waiting_control', reason=exc.reason,
                    wait_seconds=round(self._clock()-self._started, 3))
                return dict(self.observation)
            # This is dependency admission, not a recovered-operation attempt.
            # Each original owner runs once and retains all its own durable fences.
            self.observation.update(state='recovering', reason=None)
            if not self._runtime_done:
                self.runtime.update(self._recover_runtime())
                self._runtime_done = True
            if not self._qq_done:
                self.qq.update(self._recover_qq())
                self._qq_done = True
            self.observation.update(state='ready', reason=None,
                wait_seconds=round(self._clock()-self._started, 3))
            return dict(self.observation)

    @property
    def ready(self):
        return self._runtime_done and self._qq_done
