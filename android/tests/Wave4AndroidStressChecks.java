package io.routewatch.mobile;

import android.content.*;
import android.os.ParcelFileDescriptor;
import android.os.SystemClock;
import java.io.*;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.net.*;
import java.nio.channels.FileChannel;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.security.*;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.*;
import java.util.function.BooleanSupplier;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import org.json.*;

/** Host only. No Android permissions, user data or public probes. */
public final class Wave4AndroidStressChecks {
    private static final int THREADS=12;
    // Keep a slot for the loopback responder while all participants wait at a barrier.
    private static final ExecutorService pool=Executors.newFixedThreadPool(THREADS+1);
    private static final byte[] DATA="proxies: [{name: A}]".getBytes(StandardCharsets.UTF_8);
    private static Path root;
    private static void check(boolean good,String reason){
        if(!good)throw new AssertionError(reason);
    }
    private interface Action {void run()throws Exception;}
    private static void refused(Action fn)throws Exception{
        try{fn.run();throw new AssertionError("operation should have failed");}
        catch(Engine.Problem expected){}
    }
    private static void until(BooleanSupplier success,long timeout,String reason)throws InterruptedException{
        long end=System.nanoTime()+TimeUnit.MILLISECONDS.toNanos(timeout);
        while(!success.getAsBoolean()){
            check(System.nanoTime()<end,reason);
            Thread.sleep(15);
        }
    }
    private static void race(Action fn)throws Exception{
        CyclicBarrier start=new CyclicBarrier(THREADS);
        List<Future<?>> futures=new ArrayList<>();
        for(int n=0;n<THREADS;n++)futures.add(pool.submit(()->{
            start.await(5,TimeUnit.SECONDS);fn.run();return null;
        }));
        for(Future<?> f:futures)f.get(20,TimeUnit.SECONDS);
    }
    private static Field field(Class<?> type,String name)throws Exception{
        Field f=type.getDeclaredField(name);f.setAccessible(true);return f;
    }
    private static void put(Object instance,String name,Object value)throws Exception{
        field(instance.getClass(),name).set(instance,value);
    }
    private static File home(Engine e)throws Exception{return (File)field(Engine.class,"home").get(e);}
    private static Context app()throws IOException{
        File dir=Files.createTempDirectory(root,"context-").toFile();
        return new ContextWrapper(null){
            @Override public File getCacheDir(){return dir;}
            @Override public File getNoBackupFilesDir(){return dir;}
            @Override public String getPackageName(){return "io.routewatch.mobile.preview.lab";}
        };
    }
    private static JSONObject row(List<String> names)throws Exception{
        return Engine.obj("id","item","blob","a.nodes","nodes",new JSONArray(names),
            "chosen",Profiles.retainedPicks(null,names),"sha256",Catalog.digest(DATA));
    }
    private static byte[] legacy(JSONObject row)throws Exception{
        return Engine.obj("active","item","sources",new JSONArray().put(row)).toString().getBytes(StandardCharsets.UTF_8);
    }
    private static Profiles seeded(Context ctx)throws Exception{
        Path d=Files.createDirectory(ctx.getNoBackupFilesDir().toPath().resolve("sources"));
        Files.write(d.resolve("index.json"),legacy(row(Arrays.asList("A","B"))));
        Files.write(d.resolve("a.nodes"),DATA);
        Profiles db=new Profiles(ctx,new AndroidKeyStoreVault());
        check(!db.catalog.locked&&db.active()!=null,"seed migration");return db;
    }
    private static void drain()throws Exception{Tunnel.worker.submit(()->{}).get(5,TimeUnit.SECONDS);}
    private static void session(Tunnel t,Engine e)throws Exception{
        field(Tunnel.class,"owner").set(null,t);
        put(t,"owned",e);
        File file=new File(home(e),"test-tun");
        Files.write(file.toPath(),DATA);
        put(t,"tun",ParcelFileDescriptor.open(file,ParcelFileDescriptor.MODE_READ_ONLY));
        Tunnel.running=e;Tunnel.runningId="item";Tunnel.busy=false;
    }
    private static AtomicInteger prepares()throws Exception{
        return (AtomicInteger)field(android.net.VpnService.class,"prepares").get(null);
    }
    private static void commands(Profiles db)throws Exception{
        field(Profiles.class,"singleton").set(null,db);
        ScheduledThreadPoolExecutor worker=(ScheduledThreadPoolExecutor)Tunnel.worker;
        check(!worker.allowsCoreThreadTimeOut(),"PDEATHSIG parent may expire");
        Thread creating=worker.submit(Thread::currentThread).get();
        AtomicInteger calls=prepares(),id=new AtomicInteger();
        String target=Tunnel.target(db.active());
        Intent start=new Intent().putExtra(Tunnel.TARGET,target);
        Intent stale=new Intent().putExtra(Tunnel.TARGET,"old/old.nodes");
        Intent stop=new Intent(Tunnel.STOP);
        for(int round=0;round<8;round++){
            CountDownLatch release=new CountDownLatch(1);
            worker.submit(()->{release.await(15,TimeUnit.SECONDS);return null;});
            Tunnel t=new Tunnel();
            try{
                t.onStartCommand(start,0,id.incrementAndGet());
                String token=(String)field(Tunnel.class,"stopToken").get(t);
                race(()->{
                    for(int i=0;i<60;i++){
                        int n=id.incrementAndGet();
                        if(n%4==0)t.onRevoke();
                        else t.onStartCommand(n%4==1?stop:n%4==2?start:stale,0,n);
                    }
                });
                t.onRevoke();
                t.onStartCommand(stale,0,id.incrementAndGet());
                t.onStartCommand(start,0,id.incrementAndGet());
                t.onStartCommand(new Intent(),0,id.incrementAndGet());
                t.onStartCommand(new Intent(stop).putExtra("stopSession",token),0,id.incrementAndGet());
                Intent queued=(Intent)field(Tunnel.class,"restart").get(t);
                check(queued!=null&&target.equals(queued.getStringExtra(Tunnel.TARGET)),"stale command won");
                t.onRevoke();
            }finally{release.countDown();}
            drain();
            check(!Tunnel.busy&&Tunnel.running==null&&Tunnel.message.contains("收回")&&calls.get()==0,"late restart");
        }
        check(creating==worker.submit(Thread::currentThread).get(),"worker changed");
        System.out.println("PASS W4 commands 12 threads x 60 x 8, stale token/target, final revoke, zero late prepares");
    }
    private static final class HeldChild extends Process {
        final Process child;
        volatile boolean hold=true;
        HeldChild(Process child){this.child=child;}
        public OutputStream getOutputStream(){return child.getOutputStream();}
        public InputStream getInputStream(){return child.getInputStream();}
        public InputStream getErrorStream(){return child.getErrorStream();}
        public int waitFor()throws InterruptedException{return child.waitFor();}
        public int exitValue(){return child.exitValue();}
        public boolean isAlive(){return child.isAlive();}
        public void destroy(){if(hold)throw new IllegalStateException();child.destroy();}
        public Process destroyForcibly(){if(hold)throw new IllegalStateException();return child.destroyForcibly();}
    }
    private static void healthPolicy(Tunnel service,Engine e)throws Exception{
        Method health=Tunnel.class.getDeclaredMethod("checkHealth",Engine.class);
        health.setAccessible(true);
        try(ServerSocket server=new ServerSocket(0,1,InetAddress.getByName("127.0.0.1"))){
            server.setSoTimeout(3000);
            put(e,"endpoint","http://127.0.0.1:"+server.getLocalPort());
            Future<?> reply=pool.submit(()->{
                try(Socket socket=server.accept()){
                    socket.setSoTimeout(3000);
                    BufferedReader in=new BufferedReader(new InputStreamReader(socket.getInputStream(),StandardCharsets.US_ASCII));
                    String head;
                    while((head=in.readLine())!=null&&!head.isEmpty()){}
                    String body="{\"tun\":{\"enable\":true}}";
                    socket.getOutputStream().write(("HTTP/1.1 200 OK\r\nContent-Length: "+body.length()+
                        "\r\nConnection: close\r\n\r\n"+body).getBytes(StandardCharsets.US_ASCII));
                }
                return null;
            });
            // The JVM VpnService throws from getSharedPreferences on purpose.
            health.invoke(service,e);reply.get(4,TimeUnit.SECONDS);
            check("已连接".equals(Tunnel.state)&&Tunnel.running==e,"policy error stopped health checks");
        }
        health.invoke(service,e);
        check("正在核对".equals(Tunnel.state),"lost subsequent heartbeat");
        System.out.println("PASS W4 watchdog survives preference exception, next failed heartbeat counted");
    }
    private static void recreated(Profiles db)throws Exception{
        AtomicInteger calls=prepares();
        for(boolean revoke:new boolean[]{true,false}){
            int before=calls.get();
            Tunnel first=new Tunnel(),second=new Tunnel();
            Engine e=new Engine(app());
            Process child=new ProcessBuilder(new File(System.getProperty("java.home"),"bin/java").getPath(),
                "-XX:-UsePerfData","-Djava.io.tmpdir="+root,"-Duser.home="+root,"-cp",System.getProperty("java.class.path"),
                Wave3AndroidHardeningChecks.class.getName(),"child").start();
            HeldChild held=new HeldChild(child);
            try{
                check(child.getInputStream().read()==42,"child failed");
                put(e,"process",held);session(first,e);
                if(revoke)healthPolicy(first,e);
                FileDescriptor fd=((ParcelFileDescriptor)field(Tunnel.class,"tun").get(first)).getFileDescriptor();
                first.onDestroy();
                second.onStartCommand(new Intent().putExtra(Tunnel.TARGET,Tunnel.target(db.active())),0,1);
                drain();Thread.sleep(320);
                check(!fd.valid()&&held.isAlive()&&!e.exited()&&calls.get()==before&&Tunnel.busy,"recreation crossed exit gate");
                if(revoke)second.onRevoke();
                held.hold=false;
                until(()->e.closed()&&!Tunnel.busy,5000,"stalled restart");
                drain();Thread.sleep(220);
                check(!child.isAlive()&&calls.get()==before+(revoke?0:1)&&Tunnel.running==null,"resurrected service");
                if(!revoke)check(Tunnel.message.contains("授权"),"consent denial");
            }finally{
                held.hold=false;
                if(child.isAlive())child.destroyForcibly().waitFor();
                e.close();
            }
        }
        System.out.println("PASS W4 service recreation: real child held across failed kill, TUN stand-in closed, cancelled or resumed once");
    }
    private static void cache()throws Exception{
        File outside=Files.createTempDirectory(root,"preserve-").toFile();
        Path sentinel=Files.write(outside.toPath().resolve("sentinel"),DATA);
        try{
            Path tree=Files.createTempDirectory(root,"links-");
            Files.createSymbolicLink(tree.resolve("nested"),outside.toPath());
            Engine.erase(tree.toFile());
            Path link=Files.createSymbolicLink(root.resolve("root-link"),outside.toPath());
            Engine.erase(link.toFile());
            check(Files.exists(sentinel)&&!Files.exists(tree)&&!Files.exists(link,LinkOption.NOFOLLOW_LINKS),"followed link");
            System.out.println("PASS W4 cache symlink root + descendant preserve sentinel");
        }catch(FileSystemException|UnsupportedOperationException denied){
            System.out.println("SKIP cache symlinks: "+denied.getClass().getSimpleName());
        }
        if(File.separatorChar=='\\'){
            Engine e=new Engine(app());
            Path dir=home(e).toPath(),file=Files.write(dir.resolve("nodes.yaml"),DATA);
            OpenOption exclusive=(OpenOption)Class.forName("com.sun.nio.file.ExtendedOpenOption").getField("NOSHARE_DELETE").get(null);
            try(FileChannel lock=FileChannel.open(file,StandardOpenOption.READ,exclusive)){
                race(()->{for(int n=0;n<100;n++)e.close();});
                check(lock.isOpen()&&Files.exists(file)&&!e.closed()&&e.exited(),"close retries exhausted");
                Thread.sleep(1200);
                check(Files.exists(file)&&!e.closed(),"lock unexpectedly released");
            }
            until(e::closed,5500,"cache removal never retried");
            check(!Files.exists(dir),"cache survived unlock");
            System.out.println("PASS W4 Windows NOSHARE_DELETE: 1200 concurrent close calls, timed retry after unlock");
        }else System.out.println("SKIP Windows NOSHARE_DELETE on non-Windows host");
        Thread.currentThread().interrupt();
        try{
            Engine.closeHandoff(()->{throw new IOException("first");},null,()->{throw new IOException("second");});
            throw new AssertionError("handoff failure lost");
        }catch(IOException first){
            check(Thread.interrupted()&&"first".equals(first.getMessage())&&first.getSuppressed().length==1,"handoff cleanup");
        }
    }

    private static final class Keys implements KeyVault {
        int failAfter=-1;
        SecretKey value;
        public SecretKey key(boolean create)throws Exception{
            if(failAfter==0){failAfter=-1;throw new ProviderException("transient");}
            if(failAfter>0)failAfter--;
            if(value==null){
                if(!create)throw new InvalidKeyException();
                KeyGenerator g=KeyGenerator.getInstance("AES");g.init(256);value=g.generateKey();
            }
            return value;
        }
    }
    private static void storage(Profiles db)throws Exception{
        Class<?> provider=Class.forName("LabProvider");
        AndroidKeyStoreVault android=new AndroidKeyStoreVault();
        for(int code:new int[]{1,2}){
            field(provider,"fault").setInt(null,code);
            try{android.prepareReset();throw new AssertionError("temporary failure accepted");}
            catch(InvalidKeyException|UnrecoverableKeyException expected){}
            finally{field(provider,"fault").setInt(null,0);}
        }
        check(field(provider,"deletes").getInt(null)==0,"alias deleted");
        android.prepareReset();
        Keys keys=new Keys();
        byte[] plain=legacy(row(Arrays.asList("A","B")));
        byte[] sealed=new ProfileVault(keys).protect(DATA,"nodes/a.nodes");
        Context ctx=app();
        Path dir=Files.createDirectory(ctx.getNoBackupFilesDir().toPath().resolve("sources"));
        Path main=Files.write(dir.resolve("index.json"),plain),copy=Files.write(dir.resolve("index.recovery.json"),plain);
        Files.write(dir.resolve("a.nodes"),sealed);
        Path orphan=Files.write(dir.resolve("keep.nodes"),DATA);
        for(boolean missing:new boolean[]{true,false}){
            Keys wrong=new Keys();
            if(!missing)wrong.key(true);
            check(new Profiles(ctx,wrong).catalog.locked&&(!missing||wrong.value==null)
                &&Arrays.equals(plain,Files.readAllBytes(main))&&Arrays.equals(DATA,Files.readAllBytes(orphan)),"partial migration mutated");
        }
        Profiles resumed=new Profiles(ctx,keys);
        check(!resumed.catalog.locked&&Arrays.equals(DATA,resumed.load(resumed.active())),"migration resume");
        byte[] v1=Files.readAllBytes(main);
        check(ProfileVault.sealed(v1)&&ProfileVault.sealed(Files.readAllBytes(orphan)),"legacy index or orphan");
        resumed.choose("item","all","B");
        byte[] v2=Files.readAllBytes(main);
        Files.write(main,v1);
        Path marker=Files.createFile(dir.resolve("write.pending"));
        Catalog conflict=new Catalog(dir.toFile(),Catalog::bytes,keys);
        conflict.open();
        refused(()->conflict.save(Catalog.empty()));
        check(conflict.locked&&Arrays.equals(v1,Files.readAllBytes(main))&&Arrays.equals(v2,Files.readAllBytes(copy))
            &&Files.exists(marker),"pending newer replica lost");
        check("B".equals(conflict.recover(resumed,false).getJSONArray("sources").getJSONObject(0)
            .getJSONObject("chosen").getString("google")),"newer replica not recovered");
        Files.write(main,v2);Files.write(copy,v1);Files.createFile(marker);
        Catalog stale=new Catalog(dir.toFile(),Catalog::bytes,keys);
        stale.open();
        check(!stale.locked&&stale.unsynced,"older pending replica");
        keys.failAfter=1;
        try{stale.resync();throw new AssertionError("transient replica failure accepted");}
        catch(ProviderException expected){}
        check(Arrays.equals(v1,Files.readAllBytes(copy))&&Files.exists(marker),"transient replica overwritten");
        stale.resync();
        check(Arrays.equals(v2,Files.readAllBytes(copy))&&!Files.exists(marker),"replica retry");
        Files.write(copy,v1);
        Catalog transientOpen=new Catalog(dir.toFile(),Catalog::bytes,keys);
        keys.failAfter=0;
        transientOpen.open();
        check(transientOpen.locked&&"B".equals(transientOpen.recover(resumed,false).getJSONArray("sources")
            .getJSONObject(0).getJSONObject("chosen").getString("google")),"transient open discarded newer primary");
        Files.write(main,plain);Files.write(copy,plain);
        AtomicInteger failures=new AtomicInteger(2);
        Catalog interrupted=new Catalog(dir.toFile(),file->{
            if(failures.getAndDecrement()>0){Files.write(main,plain);throw new IOException("readback");}
            return Catalog.bytes(file);
        },keys);
        JSONObject original=interrupted.open();
        refused(()->interrupted.migrate(original));
        check(interrupted.uncertain&&interrupted.locked,"unknown write not locked");
        interrupted.recheck();interrupted.resync();
        check(ProfileVault.sealed(Files.readAllBytes(main))&&Arrays.equals(Files.readAllBytes(main),Files.readAllBytes(copy))
            &&!Files.exists(marker)&&!interrupted.locked,"recheck republished plaintext");
        // Concurrent immutable readers and serialized profile commits hit the actual filesystem.
        AtomicInteger serial=new AtomicInteger();
        race(()->{
            for(int i=0;i<4;i++){
                db.choose("item","all",serial.getAndIncrement()%2==0?"A":"B");
                JSONObject snapshot=db.active().getJSONObject("chosen");
                for(String k:Engine.KEYS)if(!"domestic".equals(k))check(snapshot.getString(k).equals(snapshot.getString("google")),"torn picks");
            }
        });
        Catalog cold=new Catalog(db.dir);
        check("item".equals(cold.open().getString("active"))&&!cold.locked&&!cold.unsynced,"concurrent commit mismatch");
        System.out.println("PASS W4 partial migration, alias faults, replica conflict/outage, uncertain legacy recheck, 48 concurrent saves");
    }
    private static String repeat(char ch,int count){char[] chars=new char[count];Arrays.fill(chars,ch);return new String(chars);}
    private static void boundaries(Profiles db)throws Exception{
        String url="https://example.invalid/";
        String full=url+repeat('a',Profiles.LINK_LIMIT-url.length());
        check(full.equals(Profiles.extractLink(full))&&Profiles.extractLink(full+"b").isEmpty(),"link truncation");
        check(url.equals(Profiles.extractLink(url+repeat('。',50000)))&&Profiles.extractLink(url+repeat('a',65536)).isEmpty(),"share budget");
        Intent send=new Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT,url);
        check(url.equals(MainActivity.sharedLink(send))&&MainActivity.sharedLink(send.setType("image/png")).isEmpty(),"MIME gate");
        Intent broken=new Intent(Intent.ACTION_SEND){
            @Override public CharSequence getCharSequenceExtra(String key){throw new IllegalArgumentException();}
        };
        check(MainActivity.sharedLink(broken.setType("text/plain")).isEmpty(),"bad extras");
        MainActivity.Requests requests=new MainActivity.Requests();
        int vpn=field(MainActivity.class,"VPN").getInt(null),file=field(MainActivity.class,"FILE").getInt(null);
        requests.vpnTarget="item/a.nodes";requests.fileLabel="";
        requests.receive(vpn,-1,null);requests.receive(file,-1,null);requests.receive(vpn,-1,null);
        check(requests.pending.size()==2&&requests.pending.remove().value.equals("item/a.nodes"),"lost or duplicated result");
        requests.vpnTarget="item/a.nodes";requests.failedOpen();requests.receive(vpn,-1,null);
        check(requests.pending.isEmpty(),"old result revived");
        for(String host:new String[]{"127.0.0.1","127.1","localhost.","192.168.2.3","10.5.0.2","[::1]","[fd00::1]",
                "[::ffff:127.0.0.1]","169.254.3.4","example.invalid:0","example.invalid:65536","224.0.0.1","100.65.0.2"})
            refused(()->Profiles.checked("https://"+host+"/"));
        refused(()->Profiles.checkAddresses(InetAddress.getByName("1.1.1.1"),InetAddress.getByName("192.168.1.1")));
        AtomicInteger opens=new AtomicInteger();
        refused(()->new ProfileIO().read(input->db.fetchOnly(input,url,u->{
            opens.incrementAndGet();
            return new HttpURLConnection(u){
                public int getResponseCode(){return 302;}
                public String getHeaderField(String key){return "https://[::1]/";}
                public void connect(){}
                public void disconnect(){}
                public boolean usingProxy(){return false;}
            };
        })));
        check(opens.get()==1,"opened redirect");
        CountDownLatch entered=new CountDownLatch(1),closed=new CountDownLatch(1),done=new CountDownLatch(1);
        AtomicInteger releases=new AtomicInteger();
        ProfileIO job=new ProfileIO();
        Future<?> task=pool.submit(()->{
            try{
                job.read(input->{
                    try{return db.fetchOnly(input,url,u->new HttpURLConnection(u){
                        public int getResponseCode(){
                            entered.countDown();
                            try{closed.await(3,TimeUnit.SECONDS);}catch(InterruptedException ignored){}
                            return 429;
                        }
                        public void connect(){}
                        public void disconnect(){releases.incrementAndGet();closed.countDown();}
                        public boolean usingProxy(){return false;}
                    });}finally{done.countDown();}
                });
                throw new AssertionError("cancelled response returned");
            }catch(CancellationException expected){return null;}
        });
        check(entered.await(3,TimeUnit.SECONDS),"status test stalled");
        ProfileIO.stopped();task.get(3,TimeUnit.SECONDS);
        check(done.await(3,TimeUnit.SECONDS)&&closed.await(3,TimeUnit.SECONDS)&&releases.get()==1
            &&!new File(db.dir,"cooldowns.json").exists(),"late cooldown or double disconnect");
        System.out.println("PASS W4 share/MIME/permission queue, address and redirect checks, cancelled 429 single disconnect");
    }
    private static List<String> names(int n){
        List<String> list=new ArrayList<>();
        for(int i=0;i<n;i++)list.add("Node-"+i);
        return list;
    }
    private static void largeTable()throws Exception{
        SharedPreferences prefs=(SharedPreferences)java.lang.reflect.Proxy.newProxyInstance(
            SharedPreferences.class.getClassLoader(),new Class<?>[]{SharedPreferences.class},(p,m,args)->args[1]);
        NodeBook book=new NodeBook(prefs);
        List<String> names=names(3500);
        JSONObject row=row(names);
        long start=System.nanoTime();
        check(book.bind(row,null)&&book.names.size()==3500&&book.filter("noDE 3499",false).equals(Collections.singletonList("Node-3499")),"filter");
        for(int i=0;i<3500;i++)book.record(names.get(i),3500-i,i);
        book.order=1;
        check(book.filter("",false).get(0).equals("Node-3499")&&book.expire(NodeBook.TTL)&&book.delay("Node-0")==null
            &&book.delay("Node-3499")==1,"sort or TTL");
        long ms=TimeUnit.NANOSECONDS.toMillis(System.nanoTime()-start);
        for(List<String> table:Arrays.asList(names,names(3501),Collections.singletonList(repeat('x',256)),
                Collections.singletonList(repeat('x',257)),Collections.singletonList("bad\nname"),Collections.singletonList("bad\rname"))){
            Path d=Files.createTempDirectory(root,"index-");
            Files.write(d.resolve("index.json"),legacy(row(table)));
            Catalog c=new Catalog(d.toFile());c.open();
            check(c.locked==(table.size()>3500||table.get(0).length()>256||table.get(0).contains("\n")
                ||table.get(0).contains("\r")),"catalog bounds");
        }
        refused(()->Profiles.retainedPicks(null,Arrays.asList("剩余流量","套餐到期")));
        check("A".equals(Engine.firstUsableNode(Arrays.asList("剩余流量","A"))),"info selected");
        System.out.println("PASS W4 3500 nodes bind/filter/sort/TTL="+ms+" ms, 3501/257/CRLF and info-only rejected");
    }

    private static JSONObject groups()throws Exception{
        JSONObject groups=new JSONObject();
        for(String key:Engine.KEYS)groups.put(key,key);
        return groups;
    }
    private static void rollback(Profiles db)throws Exception{
        Tunnel service=new Tunnel();
        Engine engine=new Engine(app());
        engine.names=Arrays.asList("A","B");
        session(service,engine);
        Map<String,String> now=new LinkedHashMap<>();
        for(String k:Engine.KEYS)if(!k.equals("domestic"))now.put(k,"REJECT");
        AtomicInteger writes=new AtomicInteger();
        AtomicBoolean failRestore=new AtomicBoolean();
        LiveNodes.Api api=(path,method,body,timeout)->{
            String k=path.substring(path.lastIndexOf('/')+1);
            if(method.equals("PUT")){
                int i=writes.incrementAndGet();
                if(i==3&&failRestore.get())throw new IOException("restore failed");
                now.put(k,body.getString("name"));
                if(i==2)throw new IOException("ack lost");
            }
            return Engine.obj("now",now.get(k),"all",new JSONArray(Arrays.asList("REJECT","RW-A:A","RW-A:B")));
        };
        put(engine,"live",new LiveNodes(api,home(engine),groups(),Engine.KEYS,""));
        JSONObject before=db.active();
        try{
            for(boolean fail:new boolean[]{false,true}){
                writes.set(0);failRestore.set(fail);
                refused(()->db.route(engine,before,"all","B",()->Tunnel.rollbackFailed(engine)));
                check(writes.get()==4&&db.active()==before&&now.get("google").equals("REJECT"),"route partial");
                if(!fail)check(Tunnel.running==engine&&now.get("codex").equals("REJECT"),"guard not restored");
                else{
                    drain();
                    check(Tunnel.running==null&&engine.closed()&&Tunnel.message.contains("回退"),"unsafe rollback left service");
                }
            }
        }finally{service.onRevoke();drain();engine.close();}
        System.out.println("PASS W4 Profiles.route lost ACK restores REJECT, failed rollback stops VPN service");
    }
    private static void deadline()throws Exception{
        try(Engine e=new Engine(app());ServerSocket server=new ServerSocket(0,2,InetAddress.getByName("127.0.0.1"))){
            put(e,"endpoint","http://127.0.0.1:"+server.getLocalPort());
            server.setSoTimeout(3000);
            Future<?> reply=pool.submit(()->{
                try(Socket socket=server.accept()){
                    OutputStream out=socket.getOutputStream();
                    out.write("HTTP/1.1 200 OK\r\nContent-Length: 8\r\nConnection: close\r\n\r\n{".getBytes(StandardCharsets.US_ASCII));
                    for(int n=0;n<7;n++){
                        Thread.sleep(85);
                        out.write(n==6?'}':' ');out.flush();
                    }
                }catch(SocketException closed){/* deadline closed the caller */}
                return null;
            });
            put(e,"startingUntil",SystemClock.elapsedRealtime()+350);
            refused(()->e.get("/configs"));
            reply.get(3,TimeUnit.SECONDS);
        }
        System.out.println("PASS W4 fragmented loopback response rejected after startup budget");
    }
    private static byte[] payload(List<String> nodes,int port)throws Exception{
        JSONArray rows=new JSONArray();
        for(String name:nodes)rows.put(Engine.obj("name",name,"type","http","server","127.0.0.1","port",port));
        return Engine.obj("proxies",rows).toString().getBytes(StandardCharsets.UTF_8);
    }
    private static void serve(ServerSocket server,AtomicInteger probes)throws IOException{
        while(!server.isClosed()){
            try(Socket s=server.accept()){
                s.setSoTimeout(3000);
                BufferedReader in=new BufferedReader(new InputStreamReader(s.getInputStream(),StandardCharsets.US_ASCII));
                OutputStream out=s.getOutputStream();
                for(int i=0;i<2;i++){
                    String head=in.readLine();
                    if(head==null)break;
                    String header;
                    while((header=in.readLine())!=null&&!header.isEmpty()){}
                    if(head.startsWith("CONNECT ")){
                        out.write("HTTP/1.1 200 Connection Established\r\n\r\n".getBytes(StandardCharsets.US_ASCII));
                    }else{
                        check(head.contains("/local"),"unexpected probe");
                        try{Thread.sleep(12);}catch(InterruptedException stop){return;}
                        probes.incrementAndGet();
                        out.write("HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n".getBytes(StandardCharsets.US_ASCII));
                        break;
                    }
                }
            }catch(SocketException closed){if(!server.isClosed())throw closed;}
        }
    }
    private static void core(String binary)throws Exception{
        InetAddress loop=InetAddress.getByName("127.0.0.1");
        AtomicInteger probes=new AtomicInteger();
        Future<?> responder;
        try(Engine e=new Engine(app());ServerSocket server=new ServerSocket(0,8,loop)){
            responder=pool.submit(()->{serve(server,probes);return null;});
            File dir=home(e);
            String bind;
            try(ServerSocket port=new ServerSocket(0,1,loop)){bind="127.0.0.1:"+port.getLocalPort();}
            put(e,"endpoint","http://"+bind);
            JSONObject groups=groups();
            put(e,"groups",groups);
            JSONArray selectors=new JSONArray();
            for(String key:Engine.KEYS)if(!"domestic".equals(key))
                selectors.put(Engine.obj("type","select","name",key,"proxies",new JSONArray().put("REJECT")));
            JSONObject cfg=Engine.obj("mode","rule","allow-lan",false,"mixed-port",0,"ipv6",false,
                "external-controller",bind,"secret",field(Engine.class,"secret").get(e),
                "profile",Engine.obj("store-selected",false),"log-level","error",
                "proxy-providers",Engine.obj("nodes",Engine.obj("type","file","path","./nodes.yaml",
                    "health-check",Engine.obj("enable",false))),"proxy-groups",selectors,
                "rules",new JSONArray().put("MATCH,other"));
            String probe="http://127.0.0.1:"+server.getLocalPort()+"/local";
            AtomicBoolean pause=new AtomicBoolean();
            CountDownLatch committing=new CountDownLatch(1),resume=new CountDownLatch(1);
            LiveNodes live=new LiveNodes((path,method,body,timeout)->{
                JSONObject response=e.api(path,method,body,timeout);
                if(pause.get()&&path.equals("/proxies/other")&&"RW-A:Node-0".equals(response.optString("now"))){
                    committing.countDown();
                    check(resume.await(10,TimeUnit.SECONDS),"commit stalled");
                }
                return response;
            },dir,groups,Engine.KEYS,probe);
            live.prepare(cfg,selectors);
            put(e,"live",live);
            List<String> first=names(3500),second=new ArrayList<>(first);
            Collections.reverse(second);
            // Exercise the same bounded provider format that reaches the Android core.
            byte[] a=Subscription.sanitize(payload(first,server.getLocalPort()));
            byte[] b=Subscription.sanitize(payload(second,server.getLocalPort()));
            Files.write(dir.toPath().resolve("nodes.yaml"),a);
            Files.write(dir.toPath().resolve("config.yaml"),Engine.configBytes(cfg));
            File log=new File(dir,"core.log");
            ProcessBuilder pb=new ProcessBuilder(binary,"-d",dir.getAbsolutePath(),"-f","config.yaml");
            for(String key:new String[]{"USERPROFILE","APPDATA","LOCALAPPDATA","HOME","TEMP","TMP"})pb.environment().put(key,dir.getAbsolutePath());
            Process child=pb.directory(dir).redirectErrorStream(true).redirectOutput(log).start();
            try{
                put(e,"process",child);
                long start=System.nanoTime();
                while(true){
                    check(e.alive(),"local core exited");
                    try{if(live.loaded(e.get("/proxies").getJSONObject("proxies"),first,0))break;}
                    catch(ConnectException booting){/* local control socket not bound yet */}
                    check(System.nanoTime()-start<TimeUnit.SECONDS.toNanos(10),"provider not ready");
                    Thread.sleep(60);
                }
                for(String key:Engine.KEYS)if(!key.equals("domestic"))live.select(key,first.get(0));
                AtomicInteger commits=new AtomicInteger();
                AtomicBoolean unsafe=new AtomicBoolean();
                JSONObject picks=Profiles.retainedPicks(null,second);
                live.swap(b,second,picks,commits::incrementAndGet,()->unsafe.set(true));
                long ms=TimeUnit.NANOSECONDS.toMillis(System.nanoTime()-start);
                check(commits.get()==1&&!unsafe.get()&&probes.get()==1,"wrong probe or commit count");
                for(String k:Engine.KEYS)if(!"domestic".equals(k))check(second.get(0).equals(live.selected(k)),"wrong bank");
                try{
                    live.swap(a,first,Profiles.retainedPicks(null,first),()->{throw new IOException("commit");},()->unsafe.set(true));
                    throw new AssertionError("commit accepted");
                }catch(IOException failure){check("commit".equals(failure.getMessage())&&!unsafe.get(),"rollback failed");}
                for(String k:Engine.KEYS)if(!"domestic".equals(k))check(second.get(0).equals(live.selected(k)),"failed restore");
                check(!new File(dir,"next.tmp").exists(),"staging file leaked");
                // Revoke after the last PUT has been read back, before metadata can commit.
                Tunnel service=new Tunnel();
                session(service,e);
                pause.set(true);
                Future<?> changing=Tunnel.worker.submit(()->{
                    try{
                        e.swap(a,row(first),commits::incrementAndGet);
                        throw new AssertionError("lost failure");
                    }catch(LiveNodes.RollbackFailure expected){return expected.getMessage();}
                });
                try{
                    check(committing.await(12,TimeUnit.SECONDS),"missing commit");
                    race(()->check(e.get("/configs").has("mode"),"concurrent controller reads"));
                }finally{service.onRevoke();resume.countDown();}
                check(changing.get(10,TimeUnit.SECONDS).toString().contains("停止 VPN"),"rollback error masked");
                drain();
                check(commits.get()==1&&probes.get()==3&&Tunnel.running==null&&!child.isAlive()
                    &&e.exited()&&!Tunnel.busy,"revoke during swap failed");
                // Windows may still be releasing the redirected log handle after waitFor().
                until(()->e.closed()&&!dir.exists(),6500,"core cache survived retry");
                System.out.println("PASS W4 real Mihomo 3500+3500 nodes, 5 groups, load+swap="+ms+
                    " ms, 3 loopback probes, commit rollback + revoke before commit, 12 concurrent reads");
            }catch(Throwable failure){
                if(log.length()>0)System.err.println("Local fixture: "+Engine.text(new FileInputStream(log),8192));
                throw failure;
            }finally{
                if(child.isAlive())child.destroyForcibly().waitFor();
            }
        }
        responder.get(4,TimeUnit.SECONDS);
    }
    public static void main(String[] args)throws Exception{
        if("Dalvik".equals(System.getProperty("java.vm.name")))throw new IllegalStateException("host only");
        root=Files.createTempDirectory("wave4-");
        try{
            Profiles db=seeded(app());
            commands(db);
            recreated(db);
            cache();
            storage(db);
            boundaries(db);
            largeTable();
            rollback(db);
            deadline();
            if(args.length>0)core(args[0]);
            else System.out.println("SKIP optional real controller, pass -CoreExe to run");
        }finally{
            pool.shutdownNow();Tunnel.worker.shutdownNow();ProfileIO.jobs.shutdownNow();
            Engine.erase(root.toFile());
        }
        check(!Files.exists(root),"workspace leak");
        System.out.println("PASS Wave4AndroidStressChecks");
    }
}
