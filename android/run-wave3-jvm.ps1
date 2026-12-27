# JDK 17 + SDK 35. Supply Android's org.json implementation, e.g. android-json.jar.
# Stubs live outside android/tests so they can never be packaged into the Lab APK.
param(
    [Parameter(Mandatory)][string]$AndroidJar,
    [Parameter(Mandatory)][string]$JsonJar,
    [string]$JavaBin = "$env:JAVA_HOME\bin",
    # Optional local Mihomo binary for the real loopback-only two-bank stress check.
    [string]$CoreExe = ''
)
$ErrorActionPreference = 'Stop'
$base = [IO.Path]::GetFullPath($PSScriptRoot)
$work = Join-Path $base ("wave3-" + [Guid]::NewGuid().ToString("N"))
$oldTemp = $env:TEMP
$oldTmp = $env:TMP
$env:TEMP = $work
$env:TMP = $work
$utf8 = [Text.UTF8Encoding]::new($false)
function Write-JvmStub([string]$Name,[string]$Code) {
    [IO.File]::WriteAllText((Join-Path $work "$Name.java"),$Code,$utf8)
}
function Invoke-WaveJava([string]$Tool,[string[]]$Options) {
    $exe = (Get-Item -LiteralPath (Join-Path $JavaBin "$Tool.exe")).FullName
    # PowerShell 5 treats redirected compiler warnings as errors under Stop.
    $ErrorActionPreference = 'Continue'
    & $exe @Options
    if ($LASTEXITCODE) {throw "$Tool exited with $LASTEXITCODE"}
}
[void][IO.Directory]::CreateDirectory($work)
try {
    Write-JvmStub Context @'
package android.content;
import java.io.File;
public abstract class Context {
    public abstract File getCacheDir();
    public abstract File getNoBackupFilesDir();
    public abstract String getPackageName();
}
'@
    Write-JvmStub ContextWrapper @'
package android.content;
import java.io.File;
public class ContextWrapper extends Context {
    private final Context app;
    public ContextWrapper(Context app){this.app=app;}
    public File getCacheDir(){return app.getCacheDir();}
    public File getNoBackupFilesDir(){return app.getNoBackupFilesDir();}
    public String getPackageName(){return app.getPackageName();}
}
'@
    Write-JvmStub VpnService @'
package android.net;
import android.content.*;
import android.app.*;
public class VpnService extends android.content.ContextWrapper {
    public static final java.util.concurrent.atomic.AtomicInteger prepares=new java.util.concurrent.atomic.AtomicInteger();
    public static volatile Runnable beforeConsent;
    public static Intent prepare(Context c){
        prepares.incrementAndGet();
        Runnable hook=beforeConsent;
        if(hook!=null)hook.run();
        return new Intent("consent");
    }
    public VpnService(){super(null);}
    public <T> T getSystemService(Class<T> c){return c.cast(new NotificationManager());}
    public SharedPreferences getSharedPreferences(String name,int mode){throw new ClassCastException("policy fixture");}
    public void startForeground(int id,Notification n){}
    public void stopForeground(int flags){}
    public boolean stopSelfResult(int id){return true;}
    public android.os.Looper getMainLooper(){return null;}
    public void onDestroy(){}
}
'@
    Write-JvmStub Intent @'
package android.content;
import java.util.*;
public class Intent {
    private final Map<String,String> fields=new HashMap<>();
    private String action,type;
    public Intent(){}
    public Intent(String action){this.action=action;}
    public Intent(Context c,Class<?> cls){}
    public Intent(Intent from){action=from.action;type=from.type;fields.putAll(from.fields);}
    public Intent setAction(String s){action=s;return this;}
    public String getAction(){return action;}
    public Intent setType(String s){type=s;return this;}
    public String getType(){return type;}
    public Intent putExtra(String k,String s){fields.put(k,s);return this;}
    public boolean hasExtra(String k){return fields.containsKey(k);}
    public String getStringExtra(String k){return fields.get(k);}
    public CharSequence getCharSequenceExtra(String k){return fields.get(k);}
}
'@
    Write-JvmStub Notification @'
package android.app;
public class Notification {
    public static class Builder {
        public Builder(android.content.Context c,String channel){}
        public Builder setSmallIcon(int icon){return this;}
        public Builder setContentTitle(CharSequence s){return this;}
        public Builder setContentText(CharSequence s){return this;}
        public Builder setContentIntent(PendingIntent i){return this;}
        public Builder setOngoing(boolean b){return this;}
        public Builder addAction(Action a){return this;}
        public Notification build(){return new Notification();}
    }
    public static class Action {
        public static class Builder {
            public Builder(android.graphics.drawable.Icon icon,CharSequence title,PendingIntent i){}
            public Action build(){return new Action();}
        }
    }
}
'@
    Write-JvmStub PendingIntent @'
package android.app;
import android.content.*;
public class PendingIntent {
    public static PendingIntent getActivity(Context c,int id,Intent i,int flags){return new PendingIntent();}
    public static PendingIntent getService(Context c,int id,Intent i,int flags){return new PendingIntent();}
    public void cancel(){}
}
'@
    Write-JvmStub NotificationManager @'
package android.app;
public class NotificationManager {
    public void createNotificationChannel(NotificationChannel channel){}
}
'@
    Write-JvmStub NotificationChannel @'
package android.app;
public class NotificationChannel {
    public NotificationChannel(String id,CharSequence title,int priority){}
}
'@
    Write-JvmStub SystemClock @'
package android.os;
public class SystemClock {
    public static long elapsedRealtime(){return java.util.concurrent.TimeUnit.NANOSECONDS.toMillis(System.nanoTime());}
}
'@
    Write-JvmStub Handler @'
package android.os;
public class Handler {
    public Handler(Looper unused){}
    public boolean post(Runnable run){run.run();return true;}
}
'@
    Write-JvmStub ParcelFileDescriptor @'
package android.os;
import java.io.*;
public class ParcelFileDescriptor implements Closeable {
    private FileInputStream in;
    public static ParcelFileDescriptor open(File file,int mode)throws IOException{
        ParcelFileDescriptor fd=new ParcelFileDescriptor();
        fd.in=new FileInputStream(file);
        return fd;
    }
    public FileDescriptor getFileDescriptor()throws IOException{return in.getFD();}
    public void close()throws IOException{in.close();}
}
'@
    Write-JvmStub Log @'
package android.util;
public final class Log {
    public static int i(String tag,String message){return 0;}
    public static int w(String tag,String message){System.err.println(tag+" "+message);return 0;}
}
'@
    Write-JvmStub AtomicFile @'
package android.util;
import java.io.*;
import java.nio.file.*;
public class AtomicFile {
    private final File file,stage;
    public AtomicFile(File file){this.file=file;stage=new File(file+".new");}
    public File getBaseFile(){return file;}
    public FileInputStream openRead()throws FileNotFoundException{return new FileInputStream(file);}
    public FileOutputStream startWrite()throws IOException{return new FileOutputStream(stage);}
    public void finishWrite(FileOutputStream out)throws IOException{
        out.close();
        Files.move(stage.toPath(),file.toPath(),StandardCopyOption.ATOMIC_MOVE,StandardCopyOption.REPLACE_EXISTING);
    }
    public void failWrite(FileOutputStream out)throws IOException{out.close();stage.delete();}
}
'@
    # Supply one ephemeral JCA entry for legacy constructors. Never replace app classes.
    Write-JvmStub LabProvider @'
import java.security.*;
import java.security.cert.Certificate;
import java.util.*;
import javax.crypto.KeyGenerator;
public final class LabProvider extends Provider {
    private static final long serialVersionUID=1L;
    private static Key key;
    public static int fault,deletes;
    public LabProvider(){
        super("AndroidKeyStore","1.0","JVM test only");
        put("KeyStore.AndroidKeyStore",Store.class.getName());
    }
    public static final class Store extends KeyStoreSpi {
        public Key engineGetKey(String a,char[] p)throws UnrecoverableKeyException{
            if(fault==1)return null;
            if(fault==2)throw new UnrecoverableKeyException("temporary");
            return key;
        }
        public Certificate[] engineGetCertificateChain(String a){return null;}
        public Certificate engineGetCertificate(String a){return null;}
        public Date engineGetCreationDate(String a){return null;}
        public void engineSetKeyEntry(String a,Key k,char[] p,Certificate[] c){throw new UnsupportedOperationException();}
        public void engineSetKeyEntry(String a,byte[] k,Certificate[] c){throw new UnsupportedOperationException();}
        public void engineSetCertificateEntry(String a,Certificate c){throw new UnsupportedOperationException();}
        public void engineDeleteEntry(String a){deletes++;throw new UnsupportedOperationException();}
        public Enumeration<String> engineAliases(){return Collections.emptyEnumeration();}
        public boolean engineContainsAlias(String a){return true;}
        public int engineSize(){return 1;}
        public boolean engineIsKeyEntry(String a){return true;}
        public boolean engineIsCertificateEntry(String a){return false;}
        public String engineGetCertificateAlias(Certificate c){return null;}
        public void engineLoad(java.io.InputStream in,char[] pass){}
        public void engineStore(java.io.OutputStream out,char[] pass){throw new UnsupportedOperationException();}
    }
    public static void main(String[] args)throws Exception{
        KeyGenerator generator=KeyGenerator.getInstance("AES");
        generator.init(256);
        key=generator.generateKey();
        Security.addProvider(new LabProvider());
        if(args.length>0&&"wave6".equals(args[0]))
            io.routewatch.mobile.Wave6AndroidParityAndFuzzChecks.main(Arrays.copyOfRange(args,1,args.length));
        else if(args.length>0&&"wave4".equals(args[0]))
            io.routewatch.mobile.Wave4AndroidStressChecks.main(Arrays.copyOfRange(args,1,args.length));
        else io.routewatch.mobile.Wave3AndroidHardeningChecks.main(args);
    }
}
'@
    $main = Join-Path $work 'classes'
    $shim = Join-Path $work 'stubs'
    $jvm = @('-XX:-UsePerfData',"-Djava.io.tmpdir=$work","-Duser.home=$work",'-Dfile.encoding=UTF-8')
    $jc = @($jvm | ForEach-Object {"-J$_"}) + @('-encoding','UTF-8','-Xlint:all')
    $files = @(Get-ChildItem "$base\app\src\main\java" -Recurse -File -Filter '*.java') +
             @(Get-ChildItem "$base\tests" -File -Filter '*.java')
    Invoke-WaveJava javac ($jc + @('-classpath',$AndroidJar,'-d',$main) + $files.FullName)
    $stubs = @(Get-ChildItem $work -File -Filter '*.java')
    Invoke-WaveJava javac ($jc + @('-classpath',"$main;$AndroidJar",'-d',$shim) + $stubs.FullName)
    Invoke-WaveJava java ($jvm + @('-ea','-classpath',"$shim;$main;$JsonJar;$AndroidJar",'LabProvider'))
    # Wave 3 shuts down its worker pools; exercise Wave 4 in a new JVM.
    $wave4 = @('-ea','-classpath',"$shim;$main;$JsonJar;$AndroidJar",'LabProvider','wave4')
    if ($CoreExe) { $wave4 += (Get-Item -LiteralPath $CoreExe).FullName }
    Invoke-WaveJava java ($jvm + $wave4)
    Invoke-WaveJava java ($jvm + @('-ea','-classpath',"$shim;$main;$JsonJar;$AndroidJar",'LabProvider','wave6'))
} finally {
    $env:TEMP = $oldTemp
    $env:TMP = $oldTmp
    $full = (Resolve-Path -LiteralPath $work).ProviderPath
    if ([IO.Path]::GetDirectoryName($full) -eq $base -and [IO.Path]::GetFileName($full) -match '^wave3-[0-9a-f]{32}$') {
        Remove-Item -LiteralPath $full -Recurse -Force
    }
}
