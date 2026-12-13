"""An isolated simulated transport for the installed UI. Never accesses a USB phone."""
import os
from pathlib import Path
import server, devices, phone, batches

marker=Path(os.environ['SOURCING_PROGRESS_PATH']).with_name('transport-test')
def discover():
    step=marker.read_text(encoding='ascii') if marker.exists() else 'unplugged'
    with marker.with_suffix('.trace').open('a',encoding='utf8') as f:
        print(os.getpid(),step,server.mobile.bound,server.progress.key,server.monitor.hold,server.monitor.verified,server.monitor.receipt,file=f)
    if step=='unplugged':
        return 'missing',[]
    if step=='auth':
        return 'unauthorized',[]
    if step=='bind' and not server.progress.key:
        server.progress.key=batches.catalog()['batches'][0]['batch']
        server.mobile.bound=(server.progress.key,'TEST01')
    return 'connected',[('TEST02' if step=='new' else 'TEST01','transport_id:1','模拟设备')]

devices.discover=discover
devices.adb=lambda *a:'模拟设备\n14\npackage:\nEND_PACKAGE\n  level: 86\n  status: 2\nmWakefulness=Awake\nmCurrentFocus=Window{foo com.xunmeng.pinduoduo/.Main}\nEND_STATUS\n'
phone.inspect_usb=lambda serial:{'elements':14,'verification':False}
server.monitor.start()
server.server.run(transport='stdio')
