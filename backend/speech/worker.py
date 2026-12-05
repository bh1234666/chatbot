"""JSON-lines worker entry point, isolated from the application process."""
import contextlib
import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback


def watch_parent(pid):
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE,wintypes.DWORD]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x00100000,False,pid)
        if handle:
            kernel.WaitForSingleObject(handle,0xffffffff)
            kernel.CloseHandle(handle)
        os._exit(0)
    while os.getppid()==pid:
        time.sleep(1)
    os._exit(0)


def main():
    for stream in (sys.stdin,sys.stdout,sys.stderr):
        stream.reconfigure(encoding='utf-8')
    threading.Thread(target=watch_parent,args=(int(sys.argv[sys.argv.index('--parent-pid')+1]),),daemon=True).start()
    protocol = sys.stdout
    def send(item):
        protocol.write(json.dumps(item,ensure_ascii=False)+'\n')
        protocol.flush()
    sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
    from backend.speech.engine import Engine
    engine = None
    for line in sys.stdin:
        item = json.loads(line)
        try:
            with contextlib.redirect_stdout(sys.stderr):
                if item['op']=='initialize':
                    engine = Engine(item['configuration'],lambda state:send({'event':'state','runtime':state}))
                    engine.maintain()
                    result = {'ok':True}
                elif engine is None:
                    raise ValueError('Speech worker has not been initialized')
                elif item['op']=='synthesize':
                    result = engine.synthesize(item['request'])
                elif item['op']=='maintain':
                    engine.maintain()
                    result = {'ok':True}
                elif item['op']=='park':
                    engine.park()
                    result = {'ok':True}
                else:
                    raise ValueError('Unknown speech worker operation')
            send({**result,'id':item['id'],'runtime':engine.status()})
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            send({'id':item['id'],'ok':False,'error':f'{type(exc).__name__}: {exc}',
                  'runtime':engine.status() if engine else {'state':'error','pid':os.getpid()}})


if __name__=='__main__':
    main()
