"""Build without Gradle plugins. Run from the repository root with Python 3.11."""
import gzip, hashlib, json, os, re, secrets, shutil, subprocess, sys, urllib.request, zipfile
from contextlib import contextmanager
from pathlib import Path
import tempfile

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

@contextmanager
def _staged(path):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        staged = Path(f.name)
    try:
        yield staged
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def _digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def core(arch):
    name = next(k for k in hashes if '-'+arch+'-v' in k)
    src = cache/name
    if not src.exists() or _digest(src) != hashes[name]:
        with _staged(src) as download:
            urllib.request.urlretrieve('https://github.com/MetaCubeX/mihomo/releases/download/v1.19.34/'+name, download)
            if _digest(download) != hashes[name]:
                raise ValueError('Official digest mismatch: '+name)
    target = cache/'mihomo.exe' if src.suffix == '.zip' else src.with_suffix('')
    with _staged(target) as output, output.open('wb') as exe:
        if src.suffix == '.zip':
            with zipfile.ZipFile(src) as z:
                with z.open(next(i for i in z.namelist() if i.endswith('.exe'))) as original:
                    shutil.copyfileobj(original, exe)
        else:
            with gzip.open(src, 'rb') as original:
                shutil.copyfileobj(original, exe)
    return target

def design_libraries(archive, abis):
    """Offline design builds may reuse only the six known native files from our release."""
    expected = '8546c63e22b542ef1a0009592e607624642f4c688ba613700a84e8d687ee0da0'
    relay = (root/'android/bridge/relay.c').read_bytes().replace(b'\r\n', b'\n')
    if hashlib.sha256(relay).hexdigest() != '77c318d5167e97e5603c07f4df08c42f8208d270612e9207664eaa250ef41f80':
        raise ValueError('Relay source changed. Build the native libraries from source.')
    if (hashlib.sha256((base/'mobile_core.py').read_bytes().replace(b'\r\n', b'\n')).hexdigest()
            != '4a83fa3616b8bd2da293187cb729608fe4b01d2c7cfcaf311e567a56b57f51dc'):
        raise ValueError('Native build changed. Build the native libraries from source.')
    import io
    raw = Path(archive).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError('Expected the original v4.1.0 Android release APK')
    paths = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        folder = work/'apk'/'design-native'
        folder.mkdir(parents=True, exist_ok=True)
        for abi in abis:
            for key, lib in [('mobile-', 'libmihomo.so'), ('bridge-', 'librelay.so')]:
                name = f'lib/{abi}/{lib}'
                if z.namelist().count(name) != 1:
                    raise ValueError('Unexpected native library layout')
                path = folder/(key+abi)
                path.write_bytes(z.read(name))
                paths[abi, key] = path
    return paths


def lab_target_digest(stamp, assets, apk):
    digest = stamp.copy()
    for path in sorted(p for p in assets.rglob('*') if p.is_file()):
        digest.update(path.relative_to(assets).as_posix().encode('utf-8') + b'\0')
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    with apk.open('rb') as stream:
        digest.update(hashlib.file_digest(stream, 'sha256').digest())
    return digest.hexdigest()


def android():
    from mobile_core import matrix as versions, verified
    flags = set(sys.argv[2:])
    invalid = flags - {'--preview', '--design', '--x86', '--test', '--instrumentation-only'}
    if invalid:
        raise ValueError('Unknown Android build options: '+', '.join(sorted(invalid)))
    preview, design = '--preview' in flags, '--design' in flags
    if design and not preview:
        raise ValueError('--design requires --preview')
    # A test target has its own UID, data directory and certificate, even if
    # the caller forgets --preview. It is never copied into the release folder.
    lab = bool({'--test', '--instrumentation-only'} & flags)
    suffix = '.preview.lab' if lab else '.preview.design' if design else '.preview'
    # The historical release key is named "preview". Do not rotate it.
    name_tag = 'lab' if lab else 'design' if design else 'preview'
    sdk=Path(os.environ.get('ANDROID_HOME') or os.environ['ANDROID_SDK_ROOT'])
    bt=sdk/'build-tools/35.0.0'
    jar=sdk/'platforms/android-35/android.jar'
    src=root/'android/app/src/main'
    staging=work/('apk-'+name_tag if preview or lab else 'apk')
    # A dedicated sideload key is generated once, outside the checkout. Keep it
    # across local builds so new APKs can upgrade the first install in place.
    keys=Path.home()/'.routewatch-signing'
    keys.mkdir(parents=True,exist_ok=True)
    vault=keys/(name_tag+'.p12')
    pwd=keys/(name_tag+'.secret')
    if vault.exists()!=pwd.exists():
        raise ValueError('Signing files incomplete. Restore the matching keystore and password before building.')
    if not vault.exists():
        pwd.write_text(secrets.token_hex(32),encoding='ascii')
    env=dict(os.environ,RW_PASS=pwd.read_text(encoding='ascii').strip())
    if not vault.exists():
        run('keytool','-genkeypair','-keystore',vault,'-storetype','PKCS12','-keyalg','RSA','-keysize','3072',
            '-validity','10000','-storepass:env','RW_PASS','-alias','routewatch','-dname','CN=RouteWatch Local Preview',env=env)
    abis=list(versions) if '--x86' not in sys.argv else ['x86_64']
    if lab:
        stamp = hashlib.sha256(vault.read_bytes())
        stamp.update(repr(abis).encode())
        for path in (base/'build.py', base/'mobile_core.py', root/'android/bridge/relay.c'):
            stamp.update(hashlib.sha256(path.read_bytes()).digest())
        for brand in ('google','openai','muse'):
            stamp.update(hashlib.sha256((root/'assets'/'brands'/(brand+'.png')).read_bytes()).digest())
        for path in sorted(p for p in src.rglob('*') if p.is_file()):
            stamp.update(path.relative_to(src).as_posix().encode())
            stamp.update(hashlib.sha256(path.read_bytes()).digest())
        manifest_hash = staging/'main/input.sha256'
        if '--instrumentation-only' in flags:
            target = staging/'main/run.apk'
            if (not target.is_file() or not manifest_hash.is_file() or
                    manifest_hash.read_text(encoding='ascii') != lab_target_digest(stamp, base/'assets', target)):
                raise ValueError('Rebuild the isolated Android test target with --test first')
    archive = os.environ.get('ROUTEWATCH_DESIGN_APK') if design else None
    if archive and '--instrumentation-only' not in sys.argv:
        libs = design_libraries(archive, abis)
        verified = lambda abi,key: libs[abi,key]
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
        if lab or preview:
            # Run a locally signed build beside the published app, in a separate sandbox.
            data=manifest_path.read_text(encoding='utf-8')
            if testing:
                data=data.replace('package="io.routewatch.tests"', f'package="io.routewatch.tests{suffix}"')
                data=data.replace('android:targetPackage="io.routewatch.mobile"', f'android:targetPackage="io.routewatch.mobile{suffix}"')
            else:
                data=data.replace('package="io.routewatch.mobile"', f'package="io.routewatch.mobile{suffix}"')
                data=data.replace('android:name=".', 'android:name="io.routewatch.mobile.')
                data=data.replace('android:label="节点监控"', 'android:label="节点监控 · 测试"' if lab else 'android:label="节点监控 · 体验版"' if design else 'android:label="节点监控 · 预览"')
            if lab:
                expected = 'io.routewatch.tests' if testing else 'io.routewatch.mobile'
                if f'package="{expected}{suffix}"' not in data or (testing and f'android:targetPackage="io.routewatch.mobile{suffix}"' not in data):
                    raise ValueError('Lab manifest does not target the disposable package')
            manifest_path=slot/'AndroidManifest.xml'
            manifest_path.write_text(data,encoding='utf-8')
        run(bt/'aapt2.exe','link','-I',jar,'--manifest',manifest_path,
            '--min-sdk-version','26','--target-sdk-version','35','-o',slot/'base.apk',*extra)
        with zipfile.ZipFile(slot/'base.apk','a',compression=zipfile.ZIP_DEFLATED,compresslevel=5) as z:
            z.write(dex/'classes.dex','classes.dex')
            if not testing:
                for brand in ('google','openai','muse'):
                    z.write(root/'assets'/'brands'/(brand+'.png'),f'assets/service/{brand}.png')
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
        if lab and not testing:
            manifest_hash.write_text(lab_target_digest(stamp, base/'assets', apk), encoding='ascii')
        if not testing and not lab and len(abis)>1:
            shutil.copy2(apk,out/('RouteWatch-'+version+('-'+name_tag if preview else '')+'.apk'))
        print(apk.name,apk.stat().st_size,flush=True)

if __name__=='__main__':
    if sys.argv[1]=='android':android()
    elif sys.argv[1]=='prepare-windows':
        core('windows-amd64-compatible')
    elif sys.argv[1]=='windows':
        run(sys.executable,'-m','PyInstaller','--noconfirm','--distpath',out,'--workpath',work/'winbuild',root/'FlClashMonitor.spec')
        run(sys.executable, root/'installer/verify_bundle.py', out/'FlClashMonitor.exe')
