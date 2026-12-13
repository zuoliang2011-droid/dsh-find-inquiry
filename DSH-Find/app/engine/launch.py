"""Windows portable entry point. Keep private data out of the distribution inputs."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

APP=Path(__file__).resolve().parents[1]
BASE=APP.parent
WORK=BASE/'工作区'
HOME=BASE/'个人设置'
ADB=APP/'pydeps/adbutils/binaries/adb.exe'
DSH=APP/'carrier/deepseek_harness_runtime/runtime/deepseek-harness-sdk-runtime-win-x64.exe'
PY=APP/'python/python.exe'
SERVICE=APP/'engine/server.py'
PATCH=APP/'sourcing.yml'
UI_PATCH=APP/'ui/web.yml'


def setup():
    imaging=[DSH.parent/name for name in ('libvips-42.dll','libvips-cpp-8.18.7.dll','sharp-win32-x64-0.35.5.node')]
    for path in [PY,DSH,ADB,PATCH,UI_PATCH,*imaging,APP/'engine/matching.py',APP/'engine/cards.py',APP/'engine/devices.py',APP/'engine/visual.py',APP/'engine/checks.py',APP/'pydeps/uiautomator2/assets/u2.apk',APP/'ui/index.js',APP/'ui/client.js',APP/'required-skill.mjs',APP/'ui/package.json',SERVICE,APP/'engine/progress.py',APP/'skills/ai-image-sourcing/SKILL.md']:
        if not path.is_file():
            raise ValueError('未找到 '+str(path)+'。请完整解压原始安装包。')
    (WORK/'待找图').mkdir(parents=True,exist_ok=True)
    (HOME/'skills').mkdir(parents=True,exist_ok=True)
    for name in ('SKILL.md','runbook.md'):
        target=HOME/'skills/ai-image-sourcing'/name
        target.parent.mkdir(exist_ok=True)
        source=APP/'skills/ai-image-sourcing'/name
        if not target.exists() or target.read_bytes()!=source.read_bytes():
            shutil.copyfile(source,target)
    from uuid import uuid4
    os.environ.update(DSH_HOME=str(HOME),DSH_AGENTS_HOME=str(HOME/'agents'),DSH_TELEMETRY_DISABLED='1',
                      SOURCING_RUN_ID=uuid4().hex,SOURCING_PROGRESS_PATH=str(HOME/'sourcing-progress.json'),
                      SOURCING_PYTHON=str(PY),SOURCING_SERVER=str(SERVICE),SOURCING_WORK=str(WORK),
                      ADBUTILS_ADB_PATH=str(ADB),SOURCING_ADB=str(ADB))
    for option in ('DSH_PRIMARY_RUNTIME', 'DSH_OFFICE_SIDECAR'):
        os.environ.pop(option, None)
    os.chdir(WORK)


def command():
    return [str(DSH),'web','--patch',str(PATCH),'--patch',str(UI_PATCH)]


def check():
    version=subprocess.check_output([str(DSH),'--version'],encoding='utf-8',timeout=35).strip()
    print('AI 找图询价  |  V1.0 RC9 交付候选版')
    print('运行环境版本',version)
    config=subprocess.check_output(command()+['--dump-config'],timeout=45)
    if not all(name in config for name in (b'sourcing-required-skill', b'mcp-sourcing', b'sourcing-ui', b'tool-schedule', b'welcomeNoticeVersion')):
        raise RuntimeError('未完整加载找图界面、工具或回访配置')
    tools=json.loads(subprocess.check_output([str(PY),'-B','-X','utf8',str(SERVICE),'--check'],timeout=45))
    if len(tools)!=9:
        raise RuntimeError('工具加载不完整')
    print('已加载手机设备管理、实时进度看板、找图技能与',len(tools),'项工具。')
    import devices, phone, progress
    info=devices.Monitor(phone.Phone(),progress.Progress()).scan()
    status=info['state']
    if info.get('device'):
        print('USB 已连接，调试已授权。',info.get('model',''),('Android '+info['android']) if info.get('android') else '')
    print({
        'foreground':'拼多多已在前台，请到网页点「读屏体检」并核实买家。',
        'background':'已安装拼多多。请在手机上打开拼多多，保持在前台。',
        'locked':'请解锁手机并打开拼多多。',
        'noapp':'该手机未检测到拼多多，请检查安装情况。',
        'unknown':'前台状态暂时无法读取。请打开拼多多，在网页点「读屏体检」。',
        'unauthorized':'请解锁手机，并在手机上确认本机的 USB 调试授权。',
        'multiple':'发现多台设备，请在网页选择或只连接一部手机。',
        'offline':'手机离线，请检查数据线连接。',
    }.get(status,'当前没有可用的 USB 真机。请用数据线连接一台安卓手机并开启 USB 调试。'))
    print('工作区',WORK)
    print('检查结束。未点击手机或发送消息。')


def main(arg):
    supplied=Path(arg).resolve() if arg and not arg.startswith('--') else None
    setup()
    if arg=='--check':
        check()
        return 0
    if supplied:
        if not supplied.is_file() or supplied.suffix.lower()!='.xlsx':
            raise ValueError('请拖入一份 .xlsx 工作簿。')
        target=WORK/'待找图'/supplied.name
        if target.exists():
            import books
            if books.digest(supplied)!=books.digest(target):
                target=target.with_name(f'{target.stem}-{books.digest(supplied)[:8]}.xlsx')
                if target.exists() and books.digest(supplied)!=books.digest(target):
                    raise ValueError('已存在不同的同名文件，请更改文件名。')
        if not target.exists():
            shutil.copyfile(supplied,target)
        print('已放入待找图',target.name)
    print('AI 找图询价  |  V1.0 RC9 交付候选版')
    print('网页「连接教程」可查看手机设置。关闭网页不会停止服务。')
    print('找图文件固定保存在',WORK,'，切换对话目录不会改变它。')
    print('在设置中登录或配置自己的看图模型。请勿分享个人设置和工作区。')
    print('将 Excel 放入',WORK/'待找图')
    print('结果在',WORK/'批次','，优先打开对应批次的 02-结果 → 图文明细。')
    print('在网页点「选择表格」，勾选本次文件，再选常用提示语，核对后发送。')
    print('运行期间请保持窗口打开。退出请按 Ctrl+C。',flush=True)
    args=command()+['--host','127.0.0.1','--port','0']
    if arg=='--no-open':
        args.append('--no-open')
    import msvcrt
    with (HOME/'run.lock').open('a+b') as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            print('本目录的找图程序已在运行。请使用原窗口，或先退出原程序。')
            return 1
        return subprocess.call(args)


if __name__=='__main__':
    try:
        sys.exit(main(sys.argv[1] if len(sys.argv)>1 else ''))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print('启动或检查未完成。',exc)
        sys.exit(1)
