"""Build without Gradle plugins. Run from the repository root with Python 3.11."""
import gzip, hashlib, json, os, re, secrets, shutil, subprocess, sys, urllib.request, zipfile
from pathlib import Path

base = Path(__file__).resolve().parent
root = base.parent
work = root/'work/standalone'
cache = work/'upstream'
out = root/'release/independent'
out.mkdir(parents=True, exist_ok=True)
cache.mkdir(parents=True, exist_ok=True)
hashes = json.loads((base/'hashes.json').read_text())

def run(*args, **kwargs):
    result=subprocess.run([str(x) for x in args], stdout=subprocess.PIPE,stderr=subprocess.STDOUT,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0), **kwargs)
    if result.stdout:
        data=result.stdout.decode('utf-8','replace')
        print(data[:900]+data[-900:] if len(data)>1800 else data,flush=True)
    if result.returncode:raise SystemExit(result.returncode)

def core(arch):
    name = next(k for k in hashes if '-'+arch+'-v' in k)
    src = cache/name
    if not src.exists():
        urllib.request.urlretrieve('https://github.com/MetaCubeX/mihomo/releases/download/v1.19.34/'+name,src)
    if hashlib.sha256(src.read_bytes()).hexdigest()!=hashes[name]:
        raise ValueError('Official digest mismatch: '+name)
    if src.suffix=='.zip':
        target=cache/'mihomo.exe'
        with zipfile.ZipFile(src) as z:
            target.write_bytes(z.read(next(i for i in z.namelist() if i.endswith('.exe'))))
    else:
        target=src.with_suffix('')
        with gzip.open(src,'rb') as original, target.open('wb') as exe:
            shutil.copyfileobj(original,exe)
    return target

def android():
    from mobile_core import matrix as versions, verified
    sdk=Path(os.environ.get('ANDROID_HOME') or os.environ['ANDROID_SDK_ROOT'])
    bt=sdk/'build-tools/35.0.0'
    jar=sdk/'platforms/android-35/android.jar'
    src=root/'android/app/src/main'
    staging=work/'apk'
    # A dedicated sideload key is generated once, outside the checkout. Keep it
    # across local builds so new APKs can upgrade the first install in place.
    keys=Path.home()/'.routewatch-signing'
    keys.mkdir(parents=True,exist_ok=True)
    vault=keys/'preview.p12'
    pwd=keys/'preview.secret'
    if not vault.exists() and not pwd.exists():pwd.write_text(secrets.token_hex(32),encoding='ascii')
    env=dict(os.environ,RW_PASS=pwd.read_text(encoding='ascii').strip())
    if not vault.exists():
        run('keytool','-genkeypair','-keystore',vault,'-storetype','PKCS12','-keyalg','RSA','-keysize','3072',
            '-validity','10000','-storepass:env','RW_PASS','-alias','routewatch','-dname','CN=RouteWatch Local Preview',env=env)
    abis=list(versions) if '--x86' not in sys.argv else ['x86_64']
    for testing in ([True] if '--instrumentation-only' in sys.argv else [False,True] if '--test' in sys.argv else [False]):
        slot=staging/('test' if testing else 'main')
        if slot.exists():shutil.rmtree(slot)
        cl=slot/'classes'
        dex=slot/'dex'
        cl.mkdir(parents=True);dex.mkdir()
        cp=str(jar)
        if testing:cp+=os.pathsep+str(staging/'main/classes')
        package=root/'android/tests' if testing else src
        run('javac','-encoding','UTF-8','-source','8','-target','8','-Xlint:-options','-classpath',cp,'-d',cl,*package.rglob('*.java'))
        with zipfile.ZipFile(slot/'classes.jar','w') as z:
            for f in cl.rglob('*.class'):z.write(f,f.relative_to(cl))
        run('java','-cp',bt/'lib/d8.jar','com.android.tools.r8.D8','--min-api','26','--lib',jar,
            *(('--classpath',staging/'main/classes.jar') if testing else ()),'--output',dex,slot/'classes.jar')
        extra=[]
        if not testing:
            run(bt/'aapt2.exe','compile','--dir',src/'res','-o',slot/'res.zip')
            extra=['-A',base/'assets',slot/'res.zip']
        manifest_path=package/'AndroidManifest.xml'
        preview='--preview' in sys.argv
        if preview:
            # Run a locally signed build beside the published app, in a separate sandbox.
            data=manifest_path.read_text(encoding='utf-8')
            if testing:
                data=data.replace('package="io.routewatch.tests"', 'package="io.routewatch.tests.preview"')
                data=data.replace('android:targetPackage="io.routewatch.mobile"', 'android:targetPackage="io.routewatch.mobile.preview"')
            else:
                data=data.replace('package="io.routewatch.mobile"', 'package="io.routewatch.mobile.preview"')
                data=data.replace('android:name=".', 'android:name="io.routewatch.mobile.')
                data=data.replace('android:label="节点监控"', 'android:label="节点监控 · 预览"')
            manifest_path=slot/'AndroidManifest.xml'
            manifest_path.write_text(data,encoding='utf-8')
        run(bt/'aapt2.exe','link','-I',jar,'--manifest',manifest_path,
            '--min-sdk-version','26','--target-sdk-version','35','-o',slot/'base.apk',*extra)
        with zipfile.ZipFile(slot/'base.apk','a',compression=zipfile.ZIP_DEFLATED,compresslevel=5) as z:
            z.write(dex/'classes.dex','classes.dex')
            if not testing:
                for abi in abis:
                    z.write(verified(abi,'mobile-'),f'lib/{abi}/libmihomo.so')
                    z.write(verified(abi,"bridge-"),f'lib/{abi}/librelay.so')
        run(bt/'zipalign.exe','-f','-p','4',slot/'base.apk',slot/'aligned.apk')
        apk=slot/'run.apk'
        sign=['java','-jar',bt/'lib/apksigner.jar']
        run(*sign,'sign','--ks',vault,'--ks-pass','env:RW_PASS','--out',apk,slot/'aligned.apk',env=env)
        run(*sign,'verify','--verbose','--print-certs',apk)
        manifest=(src/'AndroidManifest.xml').read_text(encoding='utf-8')
        version=re.search(r'android:versionName="([^"]+)"',manifest).group(1)
        if not testing and len(abis)>1:
            shutil.copy2(apk,out/('RouteWatch-'+version+('-preview' if preview else '')+'.apk'))
        print(apk.name,apk.stat().st_size,flush=True)

if __name__=='__main__':
    if sys.argv[1]=='android':android()
    elif sys.argv[1]=='prepare-windows':
        core('windows-amd64-compatible')
    elif sys.argv[1]=='windows':
        run(sys.executable,'-m','PyInstaller','--noconfirm','--distpath',out,'--workpath',work/'winbuild',root/'FlClashMonitor.spec')
