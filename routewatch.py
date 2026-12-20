"""Windows launcher for both modes and the independent proxy recovery worker."""
from pathlib import Path
import re
import sys
import tempfile


def check():
    import main
    from standalone.engine import Core, GROUPS, ROUTES, DEFAULT_ROUTE_BINDINGS, inspect
    from standalone.desktop import Desktop
    result=main.offline_check()
    if result:
        return result
    if ROUTES['groups']!=DEFAULT_ROUTE_BINDINGS or not Desktop.independent:
        return 22
    raw=b'proxies:\n - {name: Sample1, type: http, server: 127.0.0.1, port: 1}\n - {name: Sample2, type: http, server: 127.0.0.1, port: 2}\n'
    with tempfile.TemporaryDirectory() as home:
        if inspect(raw,home)!=('Sample1','Sample2'):
            return 23
        core=Core(Path(home)/'local')
        try:
            core.start(raw,dedicated=False)
            core.choose(GROUPS[1],'Sample2')
            picks=core.picks()
            if picks.get(GROUPS[0])!='Sample1' or picks.get(GROUPS[1])!='Sample2':
                return 24
        finally:
            core.close()
    return 0


def entry(args):
    if args == ['--offline-check']:
        import main
        return main.offline_check()
    if args == ['--independent-check']:
        try:
            return check()
        except Exception:
            return 25
    from standalone import mode
    if len(args)==3 and args[0] in ('--proxy-guard','--classic-proxy-guard') and args[1].isdigit() and re.fullmatch('[a-f0-9]{64}',args[2]):
        from standalone.backend import guard
        base = mode.data_dir()
        guard(base/'classic' if args[0]=='--classic-proxy-guard' else base,int(args[1]),args[2])
        return 0
    if (len(args)==3 and args[0]=='--tun-restart' and re.fullmatch('[0-9]{1,10}',args[1])
            and args[2] in ('port','system')):
        from standalone.windows_tun import wait_parent
        if not wait_parent(int(args[1])) or not mode.independent_selected():
            return 3
        from standalone.desktop import run
        if run(mode.data_dir(),tun_resume=args[2]) is True:
            mode.relaunch()
        return 0
    if args not in ([], ['--update-rolled-back'], ['--mode-changed']):
        return 2
    if mode.independent_selected():
        from standalone.desktop import run
        restart = run(mode.data_dir())
    else:
        import main
        restart = main.run_single()
    if restart is True:
        mode.relaunch()
    return 0


if __name__=='__main__':
    raise SystemExit(entry(sys.argv[1:]))
