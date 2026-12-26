package io.routewatch.mobile;

import android.content.Context;
import android.content.ContextWrapper;
import android.os.ParcelFileDescriptor;
import java.io.*;
import java.lang.reflect.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.security.GeneralSecurityException;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicBoolean;
import javax.crypto.*;
import org.json.*;

/** Host-side checks only. Run android/run-wave3-jvm.ps1, never on a user's VPN. */
public final class Wave3AndroidHardeningChecks {
    private static void require(boolean value,String why){
        if(!value)throw new AssertionError(why);
    }
    private static void field(Class<?> cls,Object instance,String name,Object value)throws Exception{
        Field f=cls.getDeclaredField(name);
        f.setAccessible(true);
        f.set(instance,value);
    }
    private static Context app(File root){
        return new ContextWrapper(null){
            @Override public String getPackageName(){return "io.routewatch.mobile.preview.lab";}
            @Override public File getCacheDir(){return root;}
            @Override public File getNoBackupFilesDir(){return root;}
        };
    }
    private static Tunnel service()throws Exception{
        Tunnel service=new Tunnel();
        field(Tunnel.class,null,"owner",service);
        return service;
    }
    private static void drain()throws Exception{
        Tunnel.worker.submit(()->{}).get(1,TimeUnit.SECONDS);
        require(!Tunnel.busy&&!Tunnel.isStopping(),"stop did not finish");
    }
    private static long millis(long since){
        return TimeUnit.NANOSECONDS.toMillis(System.nanoTime()-since);
    }
    private static boolean reading(){
        for(Map.Entry<Thread,StackTraceElement[]> thread:Thread.getAllStackTraces().entrySet()){
            if(!thread.getKey().getName().equals("profile-input"))continue;
            for(StackTraceElement e:thread.getValue())
                if(e.getClassName().equals(Engine.class.getName())&&e.getMethodName().equals("bytes"))return true;
        }
        return false;
    }
    private static void slow(Profiles db,boolean revoke)throws Exception{
        Tunnel t=service();
        Tunnel.busy=true;
        ProfileIO job=new ProfileIO();
        try(ServerSocket server=new ServerSocket(0,1,InetAddress.getByName("127.0.0.1"))){
            server.setSoTimeout(2500);
            URL url=new URL("http://127.0.0.1:"+server.getLocalPort()+"/slow");
            Future<?> download=ProfileIO.jobs.submit(()->{
                // Exercise the real fetch body with a loopback fixture; production checks HTTPS first.
                job.read(input->db.fetchOnly(input,"https://test.invalid/",
                    ignored->(HttpURLConnection)url.openConnection(java.net.Proxy.NO_PROXY)));
                throw new AssertionError("cancelled result returned");
            });
            try(Socket client=server.accept()){
                client.setSoTimeout(1800);
                BufferedReader headers=new BufferedReader(new InputStreamReader(client.getInputStream(),StandardCharsets.US_ASCII));
                String line;
                while((line=headers.readLine())!=null&&!line.isEmpty()){}
                OutputStream out=client.getOutputStream();
                out.write("HTTP/1.1 200 OK\r\nConnection: close\r\n\r\npartial".getBytes(StandardCharsets.US_ASCII));
                out.flush();
                long wait=System.nanoTime();
                while(!reading()&&millis(wait)<1000)Thread.sleep(5);
                require(reading()&&!download.isDone(),"busy cancelled input before blocked body");
                long start=System.nanoTime();
                if(revoke)t.onRevoke();else t.onStartCommand(null,0,1);
                drain();
                long stop=millis(start);
                require(stop<500,"stop queued behind input");
                try{download.get(1,TimeUnit.SECONDS);throw new AssertionError("no cancellation");}
                catch(ExecutionException failure){
                    require(failure.getCause() instanceof CancellationException,"unexpected download error "+failure);
                }
                require(headers.read()==-1,"client did not disconnect");
                require(millis(start)<1500,"disconnect did not unblock read");
                require(!revoke||Tunnel.message.contains("收回"),"revoke lost");
                try{job.commit(()->42);throw new AssertionError("late commit");}
                catch(CancellationException expected){}
                System.out.println("PASS A1 "+(revoke?"revoke":"stop")+"="+stop+" ms, peer EOF="+millis(start)+" ms, late commit blocked");
            }
        }
    }
    private static void inputs(Profiles db)throws Exception{
        Tunnel.busy=true;
        try{
            require(new ProfileIO().read(input->42)==42,"busy is not stop");
            require(Modifier.isVolatile(Tunnel.class.getDeclaredField("stopping").getModifiers()),"stop visibility");
            Tunnel t=service();
            field(Tunnel.class,t,"stopping",true);
            try{new ProfileIO().read(input->42);throw new AssertionError("stopping ignored");}
            catch(CancellationException expected){}
            field(Tunnel.class,t,"stopping",false);
            t.onRevoke();drain();
        }finally{Tunnel.busy=false;}
        CountDownLatch released=new CountDownLatch(1);
        try{
            new ProfileIO().read(input->{
                input.track(released::countDown);
                Thread.sleep(5000);
                return 42;
            },120);
            throw new AssertionError("no total timeout");
        }catch(Engine.Problem timeout){require(timeout.getMessage().contains("超时"),"timeout message");}
        require(released.await(1,TimeUnit.SECONDS),"timeout left input open");
        try{Profiles.checked("http://127.0.0.1/");throw new AssertionError("accepted clear HTTP");}
        catch(Engine.Problem expected){}
        System.out.println("PASS A1 busy allowed, volatile stopping observed, deadline closes input, HTTPS required");
        slow(db,false);
        slow(db,true);
    }

    private static final class Groups implements LiveNodes.Api {
        final Map<String,String> now=new LinkedHashMap<>();
        final List<String> writes=new ArrayList<>();
        boolean omit,reject,lost,rollbackFault;
        final LiveNodes live;
        final JSONObject picks=new JSONObject();
        Groups()throws Exception{
            JSONObject groups=new JSONObject();
            String[] keys={"google","codex","domestic"};
            for(String key:keys){
                groups.put(key,key);
                picks.put(key,"new");
            }
            now.put("google","DIRECT");now.put("codex","REJECT");
            live=new LiveNodes(this,null,groups,keys,"");
        }
        public JSONObject call(String path,String method,JSONObject body,int timeout)throws Exception{
            String key=path.substring(path.lastIndexOf('/')+1);
            if("PUT".equals(method)){
                String name=body.getString("name");
                writes.add(key+"="+name);
                if(reject&&writes.size()==2||rollbackFault&&writes.size()==3)throw new IOException("refused");
                now.put(key,name);
                if(lost&&writes.size()==2)throw new IOException("ACK lost");
                return new JSONObject();
            }
            JSONArray all=new JSONArray().put("DIRECT").put("RW-A:new");
            if(!omit)all.put("REJECT");
            return Engine.obj("now",now.get(key),"all",all);
        }
        int repair(AtomicBoolean unsafe)throws Exception{
            return live.repair(picks,Collections.singletonList("new"),()->true,()->unsafe.set(true));
        }
    }
    private static void repair()throws Exception{
        AtomicBoolean unsafe=new AtomicBoolean();
        Groups good=new Groups();
        require(good.repair(unsafe)==2&&good.repair(unsafe)==0&&!unsafe.get(),"guard repair");
        Groups missing=new Groups();
        missing.omit=true;
        try{missing.repair(unsafe);throw new AssertionError("missing guard accepted");}
        catch(Engine.Problem expected){require(missing.writes.isEmpty(),"partial preflight");}
        for(int mode=0;mode<3;mode++){
            Groups g=new Groups();
            g.reject=mode==0;g.lost=mode!=0;g.rollbackFault=mode==2;
            try{g.repair(unsafe);throw new AssertionError("failure ignored");}
            catch(Engine.Problem expected){
                require(g.writes.equals(Arrays.asList("google=RW-A:new","codex=RW-A:new","codex=REJECT","google=DIRECT")),"rollback order");
                require("DIRECT".equals(g.now.get("google")),"first group not restored");
                require(mode==2||"REJECT".equals(g.now.get("codex")),"second group not restored");
                require(unsafe.get()==(mode==2),"wrong unsafe signal");
            }
        }
        System.out.println("PASS 5.1 DIRECT/REJECT, all preflight, reverse rollback, lost ACK, failed rollback signals stop");
    }
    private static final class FaultProcess extends Process {
        final Process child;
        int attempts;
        FaultProcess(Process child){this.child=child;}
        public boolean isAlive(){return child.isAlive();}
        public int waitFor()throws InterruptedException{return child.waitFor();}
        public boolean waitFor(long t,TimeUnit unit)throws InterruptedException{return child.waitFor(t,unit);}
        public OutputStream getOutputStream(){return child.getOutputStream();}
        public InputStream getInputStream(){return child.getInputStream();}
        public InputStream getErrorStream(){return child.getErrorStream();}
        public int exitValue(){return child.exitValue();}
        public void destroy(){throw new IllegalStateException("sensitive detail");}
        public Process destroyForcibly(){
            if(++attempts==1)throw new IllegalStateException("sensitive detail");
            return child.destroyForcibly();
        }
    }
    private static void cleanup(Context ctx)throws Exception{
        AtomicBoolean dummy=new AtomicBoolean();
        Thread sender=new Thread(()->{
            try{Thread.sleep(5000);}catch(InterruptedException stop){Thread.currentThread().interrupt();}
        });
        sender.start();
        try{
            Engine.closeHandoff(()->{throw new IOException("server close");},sender,()->dummy.set(true));
            throw new AssertionError("lost exception");
        }catch(IOException expected){require(dummy.get()&&!sender.isAlive(),"incomplete FD cleanup");}
        Tunnel tunnel=service();
        Engine engine=new Engine(ctx);
        Field directory=Engine.class.getDeclaredField("home");
        directory.setAccessible(true);
        File home=(File)directory.get(engine);
        File tunFile=new File(home,"nodes.yaml");
        Files.write(tunFile.toPath(),new byte[]{1});
        ParcelFileDescriptor tun=ParcelFileDescriptor.open(tunFile,ParcelFileDescriptor.MODE_READ_ONLY);
        FileDescriptor raw=tun.getFileDescriptor();
        String java=new File(System.getProperty("java.home"),"bin/java").getPath();
        Process child=new ProcessBuilder(java,"-XX:-UsePerfData","-Djava.io.tmpdir="+ctx.getCacheDir(),
            "-Duser.home="+ctx.getCacheDir(),"-cp",System.getProperty("java.class.path"),
            Wave3AndroidHardeningChecks.class.getName(),"child").start();
        PrintStream original=System.err;
        ByteArrayOutputStream log=new ByteArrayOutputStream();
        try{
            require(child.getInputStream().read()==42,"child not ready");
            FaultProcess fail=new FaultProcess(child);
            field(Engine.class,engine,"process",fail);
            field(Tunnel.class,tunnel,"owned",engine);
            field(Tunnel.class,tunnel,"tun",tun);
            Tunnel.running=engine;
            System.setErr(new PrintStream(log,true,"UTF-8"));
            tunnel.onRevoke();
            drain();
            engine.close();engine.close();
            String events=log.toString("UTF-8");
            require(events.contains("abort")&&events.contains("IllegalStateException")&&!events.contains("sensitive"),"unsafe/missing lifecycle log");
            require(!raw.valid()&&Tunnel.running==null&&engine.closed()&&!child.isAlive()&&!home.exists()&&fail.attempts==2,
                "abort left TUN, child, or cache");
            System.out.print(events);
        }finally{
            System.setErr(original);
            if(child.isAlive())child.destroyForcibly().waitFor();
            tun.close();
            engine.close();
        }
        System.out.println("PASS 5.2 server failure closes sender/dummy, abort failure logged, FD + real child + cache released, close idempotent");
        Engine verifier=new Engine(ctx);
        File cache=(File)directory.get(verifier);
        Process second=new ProcessBuilder(java,"-XX:-UsePerfData","-Djava.io.tmpdir="+ctx.getCacheDir(),
            "-Duser.home="+ctx.getCacheDir(),"-cp",System.getProperty("java.class.path"),
            Wave3AndroidHardeningChecks.class.getName(),"child").start();
        try{
            require(second.getInputStream().read()==42,"verifier child not ready");
            field(Engine.class,verifier,"process",new FaultProcess(second));
            Thread.currentThread().interrupt();
            verifier.close();
            require(Thread.interrupted()&&second.isAlive()&&cache.exists()&&!verifier.closed(),"premature cache removal or lost interrupt");
            long start=System.nanoTime();
            while(cache.exists()&&millis(start)<4000)Thread.sleep(20);
            require(!cache.exists()&&!second.isAlive()&&verifier.closed(),"failed kill not retried");
        }finally{
            if(second.isAlive())second.destroyForcibly().waitFor();
            verifier.close();
        }
        System.out.println("PASS 5.2 live child retains cache, interrupted close retries and reaps validation process");
    }

    private static final class MemoryKeys implements KeyVault {
        SecretKey saved;
        public SecretKey key(boolean create)throws Exception{
            if(saved==null){
                if(!create)throw new GeneralSecurityException("missing key");
                KeyGenerator g=KeyGenerator.getInstance("AES");
                g.init(256);
                saved=g.generateKey();
            }
            return saved;
        }
    }
    private static void same(Path a,Path b)throws Exception{
        require(Arrays.equals(Files.readAllBytes(a),Files.readAllBytes(b)),"replica bytes differ");
    }
    private static void sealed(Path file)throws Exception{
        byte[] bytes=Files.readAllBytes(file);
        require(ProfileVault.sealed(bytes)&&!new String(bytes,StandardCharsets.ISO_8859_1).contains("fixture-secret"),"plaintext: "+file.getFileName());
    }
    private static void storage(Context app)throws Exception{
        MemoryKeys keys=new MemoryKeys();
        Profiles db=new Profiles(app,keys);
        Path dir=db.dir.toPath(),main=dir.resolve("index.json"),copy=dir.resolve("index.recovery.json");
        String url="https://example.invalid/fixture-secret";
        byte[] data="proxies: [{name: A, password: fixture-secret}]".getBytes(StandardCharsets.UTF_8);
        // Enter after native verification. The real app writes the blob, digest and both indexes.
        Method store=Profiles.class.getDeclaredMethod("store",ProfileIO.class,String.class,String.class,String.class,
            byte[].class,JSONObject.class,List.class);
        store.setAccessible(true);
        JSONObject row=(JSONObject)store.invoke(db,new ProfileIO(),"fixture",url,null,data,null,Collections.singletonList("A"));
        Path blob=dir.resolve(row.getString("blob"));
        sealed(main);sealed(copy);sealed(blob);same(main,copy);
        Profiles reopened=new Profiles(app,keys);
        require(!reopened.catalog.locked&&url.equals(reopened.active().getString("link"))&&
            Arrays.equals(data,reopened.load(reopened.active())),"cold open");
        ProfileVault vault=reopened.catalog.vault;
        byte[] bytes=Files.readAllBytes(blob);
        require(!Arrays.equals(bytes,vault.protect(data,ProfileVault.nodes(row.getString("blob")))),"IV reused");
        try{vault.open(bytes,"nodes/wrong.nodes");throw new AssertionError("scope not checked");}
        catch(GeneralSecurityException expected){}
        byte[] tampered=bytes.clone();tampered[tampered.length-1]^=1;
        Files.write(blob,tampered);
        try{reopened.load(row);throw new AssertionError("accepted corruption");}
        catch(Engine.Problem expected){}
        Files.write(blob,bytes);
        System.out.println("PASS A2 encrypted write, identical replica, cold read, random IV, node scope and tamper checks");

        SecretKey original=keys.saved;
        byte[] before=Files.readAllBytes(main);
        keys.saved=new MemoryKeys().key(true);
        try{reopened.catalog.save(Catalog.empty());throw new AssertionError("live key replacement accepted");}
        catch(Engine.Problem expected){}
        require(reopened.catalog.locked&&Arrays.equals(before,Files.readAllBytes(main)),"stale session overwrote index");
        keys.saved=original;
        System.out.println("PASS A2 key replaced during session, write refused without changing primary");

        byte[] damaged=Files.readAllBytes(main);
        damaged[damaged.length-1]^=1;
        Files.write(main,damaged);
        Profiles broken=new Profiles(app,keys);
        require(broken.catalog.locked&&Arrays.equals(damaged,Files.readAllBytes(main)),"overwrote damaged main");
        require(broken.recover(false)==1&&Arrays.equals(data,broken.load(broken.active())),"replica recovery");
        same(main,copy);
        for(boolean missing:new boolean[]{false,true}){
            byte[] prior=Files.readAllBytes(main);
            MemoryKeys changed=new MemoryKeys();
            if(!missing)changed.key(true);
            Profiles locked=new Profiles(app,changed);
            require(locked.catalog.locked&&locked.active()==null,"key change accepted");
            try{locked.recover(false);throw new AssertionError("foreign key recovered");}
            catch(Engine.Problem expected){}
            require(Arrays.equals(prior,Files.readAllBytes(main))&&(!missing||changed.saved==null),"silent reset");
            same(main,copy);
            require(locked.recover(true)==0&&Files.exists(blob)&&!locked.catalog.locked,"explicit reset failed");
            sealed(main);same(main,copy);
            require(!new Profiles(app,changed).catalog.locked,"empty reopen");
        }
        System.out.println("PASS A2 damaged primary recovered, wrong/missing key locked, explicit reset preserves old files");

        Path old=Files.createTempDirectory(app.getCacheDir().toPath(),"legacy-");
        Context legacy=app(old.toFile());
        Path folder=Files.createDirectory(old.resolve("sources"));
        Path index=folder.resolve("index.json"),replica=folder.resolve("index.recovery.json");
        byte[] plain=Engine.obj("active",row.getString("id"),"sources",new JSONArray().put(row)).toString().getBytes(StandardCharsets.UTF_8);
        Files.write(index,plain);Files.write(replica,plain);
        Path archive=folder.resolve("saved-old.bak"),orphan=folder.resolve("keep.nodes");
        Files.write(archive,plain);Files.write(orphan,data);
        Path node=folder.resolve(row.getString("blob"));
        Files.write(node,data);
        Profiles migrated=new Profiles(legacy,keys);
        require(!migrated.catalog.locked&&Arrays.equals(data,migrated.load(migrated.active())),"migration failed");
        same(index,replica);
        for(Path path:new Path[]{archive,index,replica,orphan,node})sealed(path);
        byte[] fixed=Files.readAllBytes(index);
        require(Arrays.equals(data,new Profiles(legacy,keys).load(row))&&Arrays.equals(fixed,Files.readAllBytes(index)),"migration repeated");
        System.out.println("PASS A2 legacy indexes, .nodes, orphan and .bak migrated, second startup byte-stable");
    }
    public static void main(String[] args)throws Exception{
        if(args.length==1&&"child".equals(args[0])){
            System.out.write(42);System.out.flush();Thread.sleep(15000);return;
        }
        if("Dalvik".equals(System.getProperty("java.vm.name")))throw new IllegalStateException("host test only");
        File root=Files.createTempDirectory("hardening-").toFile();
        try{
            Context app=app(root);
            Profiles db=new Profiles(app,new MemoryKeys());
            inputs(db);
            repair();
            cleanup(app);
            storage(app);
            CatalogChecks.run(app,db);
            System.out.println("PASS CatalogChecks.run");
            RecoveryChecks.run(app);
            System.out.println("PASS RecoveryChecks.run");
        }finally{
            ProfileIO.jobs.shutdownNow();
            Tunnel.worker.shutdownNow();
            Engine.erase(root);
        }
        require(!root.exists(),"leaked test files");
        System.out.println("PASS Wave3AndroidHardeningChecks");
    }
}
