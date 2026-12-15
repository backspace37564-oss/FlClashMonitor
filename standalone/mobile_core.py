"""Build the stock Android integration variant, in a separate process, from the supplied upstream archive."""
from pathlib import Path
import os, hashlib, json, shutil, subprocess, sys, zipfile

root=Path(__file__).resolve().parent.parent
w=root/'work/standalone'
srczip=root/'release/independent/mihomo-1.19.34-source.zip'
sha='c07dc2c320b5ccd4194d49da71d10983a25da44e5567eb5b7f5d220f67631c72'
matrix={'x86_64':('amd64','x86_64-linux-android26'),
        'arm64-v8a':('arm64','aarch64-linux-android26'),
        'armeabi-v7a':('arm','armv7a-linux-androideabi26')}

def build(abi):
    if hashlib.sha256(srczip.read_bytes()).hexdigest()!=sha:raise ValueError('Mihomo source mismatch')
    arch,target=matrix[abi]
    home=w/'mobile-src'/arch
    with zipfile.ZipFile(srczip) as archive:
        archive.extractall(home)
        source=home/archive.namelist()[0]
    ndk=Path(os.environ.get('ANDROID_NDK_HOME',w/'tools/android-ndk-r28c'))
    llvm=ndk/'toolchains/llvm/prebuilt/windows-x86_64/bin'
    go=os.environ.get('GO_EXE',w/'tools/go/bin/go.exe')
    env=dict(os.environ,GOPATH=str(w/'gopath'),GOCACHE=str(w/'gocache'),GOTOOLCHAIN='local',
             GOOS='android',GOARCH=arch,CGO_ENABLED='1',GOMAXPROCS='6',GOARM='7',
             CC='clang.exe --target='+target,CXX='clang++.exe --target='+target,
             PATH=str(llvm)+os.pathsep+os.environ['PATH'])
    def run(*cmd):
        with (w/('native-'+arch+'.txt')).open('ab') as log:
            subprocess.run(cmd,env=env,stdout=log,stderr=subprocess.STDOUT,cwd=source,check=True,
                           creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    dest=w/'upstream'
    dest.mkdir(exist_ok=True,parents=True)
    run(llvm/'clang.exe','--target='+target,'-Oz','-fPIE','-pie','-Wl,-z,max-page-size=16384','-s',
        root/'android/bridge/relay.c','-o',dest/('bridge-'+abi))
    run(go,'build','-mod=readonly','-tags=cmfa,with_gvisor','-trimpath',
        '-ldflags=-s -w -buildid= -X github.com/metacubex/mihomo/constant.Version=v1.19.34 -extldflags=-Wl,-z,max-page-size=16384',
        '-o',dest/('mobile-'+abi),'.')
    bins={prefix+abi:hashlib.sha256((dest/(prefix+abi)).read_bytes()).hexdigest() for prefix in ['mobile-','bridge-']}
    (dest/('local-'+abi+'.json')).write_text(json.dumps(bins))
    print('Built',abi,flush=True)

def verified(abi,name):
    dest=w/'upstream'
    sums=json.loads((dest/('local-'+abi+'.json')).read_text())
    path=dest/(name+abi)
    if hashlib.sha256(path.read_bytes()).hexdigest()!=sums[path.name]:raise ValueError('Native digest mismatch')
    return path

if __name__=='__main__':
    for abi in sys.argv[1:] or matrix:build(abi)
