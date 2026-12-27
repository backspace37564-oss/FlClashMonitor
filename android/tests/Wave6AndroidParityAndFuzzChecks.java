package io.routewatch.mobile;

import android.content.Context;
import android.content.ContextWrapper;
import android.content.Intent;
import android.content.SharedPreferences;
import android.net.VpnService;
import android.os.ParcelFileDescriptor;
import java.io.*;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.security.*;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.*;
import org.json.*;

/** Host JVM only. All catalogs, child processes and loopback listeners are private to this run. */
public final class Wave6AndroidParityAndFuzzChecks {
    private static final String[] SLOTS={"google","codex","claude","muse","other"};
    private static final String HK="香港 01",LOCAL="香港 02",FAR="日本 01",OUT="美国 01";
    private static final List<String> FIRST=Arrays.asList(HK,LOCAL,FAR,OUT);
    private static final List<String> SECOND=Arrays.asList(HK,"日本 02");
    private static final ExecutorService pool=Executors.newFixedThreadPool(4);
    private static Path root;
    private static int cases;

    private interface Action {void run()throws Exception;}
    private static void test(String name,Action run)throws Exception{
        run.run();
        cases++;
        System.out.println("PASS W6 "+name);
    }
    private static void check(boolean ok,String reason){
        if(!ok)throw new AssertionError(reason);
    }
    private static void refused(Action operation)throws Exception{
        try{operation.run();throw new AssertionError("unsafe operation accepted");}
        catch(IOException|GeneralSecurityException expected){}
    }
    private static Field field(Class<?> type,String name)throws Exception{
        Field f=type.getDeclaredField(name);f.setAccessible(true);return f;
    }
    private static void put(Object target,String name,Object value)throws Exception{
        field(target.getClass(),name).set(target,value);
    }
    private static byte[] utf8(String text){return text.getBytes(StandardCharsets.UTF_8);}
    private static String string(byte[] data){return new String(data,StandardCharsets.UTF_8);}
    private static Context app()throws IOException{
        File dir=Files.createTempDirectory(root,"app-").toFile();
        return new ContextWrapper(null){
            @Override public File getCacheDir(){return dir;}
            @Override public File getNoBackupFilesDir(){return dir;}
            @Override public String getPackageName(){return "io.routewatch.mobile.preview.lab";}
        };
    }
    private static byte[] payload(List<String> names,int port)throws Exception{
        JSONArray rows=new JSONArray();
        for(String name:names)rows.put(Engine.obj("name",name,"type","http","server","127.0.0.1","port",port));
        return utf8(Engine.obj("proxies",rows).toString());
    }
    private static JSONObject row(Path dir,String id,List<String> names,int port)throws Exception{
        byte[] data=payload(names,port);
        String blob=id+".nodes";
        Files.write(dir.resolve(blob),data);
        return Engine.obj("id",id,"name","同名订阅","blob",blob,"nodes",new JSONArray(names),
            "chosen",Profiles.retainedPicks(null,names),"sha256",Catalog.digest(data));
    }
    private static Profiles seeded(Context app)throws Exception{
        Path dir=Files.createDirectory(app.getNoBackupFilesDir().toPath().resolve("sources"));
        JSONArray sources=new JSONArray().put(row(dir,"a",FIRST,101)).put(row(dir,"b",SECOND,102));
        Files.write(dir.resolve("index.json"),utf8(Engine.obj("active","a","sources",sources).toString()));
        Profiles db=new Profiles(app,new AndroidKeyStoreVault());
        check(!db.catalog.locked&&db.active()==db.find("a")&&db.list().length()==2,"seed migration");
        field(Profiles.class,"singleton").set(null,db);
        return db;
    }

    private static void vault()throws Exception{
        KeyVault keys=new AndroidKeyStoreVault();
        ProfileVault vault=new ProfileVault(keys);
        byte[] data=utf8("订阅 fixture-password");
        String scope=ProfileVault.nodes("a.nodes");
        byte[] stored=vault.protect(data,scope);
        check(ProfileVault.sealed(stored)&&!string(stored).contains("fixture-password")
            &&!Arrays.equals(stored,vault.protect(data,scope)),"envelope or nonce reuse");
        check(Arrays.equals(data,new ProfileVault(keys).open(stored,scope)),"cold vault read");
        refused(()->vault.open(stored,"catalog"));
        refused(()->vault.open(stored,ProfileVault.nodes("b.nodes")));
        refused(()->vault.protect(new byte[Profiles.LIMIT+1],scope));
        refused(()->vault.open(data,scope));
        for(int i=0;i<stored.length;i++){
            byte[] damaged=stored.clone();damaged[i]^=1;
            refused(()->vault.open(damaged,scope));
            byte[] shortFile=Arrays.copyOf(stored,i);
            refused(()->vault.open(shortFile,scope));
        }
        Field fault=field(Class.forName("LabProvider"),"fault");
        for(int code:new int[]{1,2}){
            fault.setInt(null,code);
            try{refused(()->vault.open(stored,scope));refused(()->vault.protect(data,scope));}
            finally{fault.setInt(null,0);}
            check(Arrays.equals(data,vault.open(stored,scope)),"temporary fault changed the key");
        }
        check(field(Class.forName("LabProvider"),"deletes").getInt(null)==0,"key deleted");

        Context app=app();
        Profiles db=seeded(app);
        Path dir=db.dir.toPath();
        byte[] original=Files.readAllBytes(dir.resolve("a.nodes"));
        for(int i=0;i<4;i++){
            byte[] damaged=original.clone();damaged[i]^=1;
            Files.write(dir.resolve("a.nodes"),damaged);
            refused(()->db.load(db.active()));
        }
        Files.write(dir.resolve("a.nodes"),original);
        for(String name:new String[]{"../a.nodes","..\\a.nodes","/a.nodes","a.nodes.bak"}){
            JSONObject forged=new JSONObject(db.active().toString()).put("blob",name);
            refused(()->db.load(forged));
        }
        byte[] damaged=Files.readAllBytes(dir.resolve("index.json"));damaged[damaged.length-1]^=1;
        Files.write(dir.resolve("index.json"),damaged);
        Profiles locked=new Profiles(app,new AndroidKeyStoreVault());
        check(locked.catalog.locked&&locked.active()==null&&Arrays.equals(damaged,Files.readAllBytes(dir.resolve("index.json"))),
            "corrupt primary accepted or silently overwritten");
        check(locked.recover(false)==2&&Arrays.equals(locked.load(locked.active()),payload(FIRST,101)),"replica recovery");
    }

    private static void transactions()throws Exception{
        Context app=app();
        Profiles db=seeded(app);
        JSONObject original=db.active();
        Path dir=db.dir.toPath(),index=dir.resolve("index.json"),copy=dir.resolve("index.recovery.json");
        byte[] snapshot=Files.readAllBytes(index);
        // A directory at AtomicFile's staging path forces real I/O failure before rename.
        Path obstacle=Files.createDirectory(dir.resolve("index.json.new"));
        try{
            refused(()->db.switchTo("b"));
            refused(()->db.remove("a"));
            refused(()->db.remove("b"));
            check(db.active()==original&&db.list().length()==2&&!db.catalog.uncertain&&!db.catalog.locked
                &&Arrays.equals(snapshot,Files.readAllBytes(index))&&Arrays.equals(snapshot,Files.readAllBytes(copy))
                &&Arrays.equals(payload(FIRST,101),db.load(original))
                &&Arrays.equals(payload(SECOND,102),db.load(db.find("b"))),"partial offline mutation");
        }finally{Files.delete(obstacle);}
        Path blob=dir.resolve("b.nodes");
        byte[] good=Files.readAllBytes(blob);
        Files.write(blob,Arrays.copyOf(good,good.length-1));
        refused(()->db.switchTo("b"));
        refused(()->db.remove("a"));
        check(db.active()==original&&Files.isRegularFile(dir.resolve("a.nodes")),"unusable fallback promoted");
        Files.write(blob,good);
        JSONObject stale=db.find("b");
        db.preselect(stale,"codex",SECOND.get(1));
        refused(()->db.preselect(stale,"codex",HK));
        db.switchTo("b");
        check(db.active()==db.find("b")&&SECOND.get(1).equals(db.active().getJSONObject("chosen").getString("codex"))
            &&HK.equals(db.find("a").getJSONObject("chosen").getString("codex")),"cross-source picks");
        db.remove("b");
        Profiles cold=new Profiles(app,new AndroidKeyStoreVault());
        check(cold.active()==cold.find("a")&&cold.list().length()==1&&!Files.exists(blob)
            &&Arrays.equals(cold.load(cold.active()),payload(FIRST,101))&&Arrays.equals(Files.readAllBytes(index),
            Files.readAllBytes(copy)),"delete not durable");
    }

    private static void replica()throws Exception{
        Context app=app();
        Profiles db=seeded(app);
        Path dir=db.dir.toPath(),index=dir.resolve("index.json"),copy=dir.resolve("index.recovery.json");
        Path obstacle=Files.createDirectory(dir.resolve("index.recovery.json.new"));
        JSONObject before=db.active();
        byte[] old=Files.readAllBytes(copy);
        try{
            db.remove("a");
            check(db.catalog.unsynced&&!db.catalog.locked&&Arrays.equals(old,Files.readAllBytes(copy))
                &&db.find("a")==null&&db.active()==db.find("b")&&Arrays.equals(db.load(before),payload(FIRST,101)),
                "replica outage lost a referenced blob");
        }finally{Files.delete(obstacle);}
        db.resync();
        check(!db.catalog.unsynced&&Arrays.equals(Files.readAllBytes(index),Files.readAllBytes(copy))
            &&!Files.exists(dir.resolve("write.pending"))&&!Files.exists(dir.resolve("a.nodes")),
            "replica did not recover or kept obsolete payload");
    }

    private static void summaries()throws Exception{
        Context app=app();
        Profiles db=seeded(app);
        JSONObject a=db.find("a"),b=db.find("b");
        check(!Profiles.sourceTitle(a,db.list()).equals(Profiles.sourceTitle(b,db.list())),"ambiguous source title");
        SharedPreferences prefs=prefs();
        NodeBook book=new NodeBook(prefs);
        JSONObject bundle=new JSONObject(b.toString()).put("sourceGroups",new JSONArray()
            .put(Engine.obj("name","A","count",1)).put(Engine.obj("name","B","count",1)));
        book.bind(bundle,null);
        check(book.sources.equals(Arrays.asList("A","B"))
            &&book.filter("",false,1,null).equals(SECOND.subList(1,2)),"source filter crossed group boundary");
        RoutePolicy.save(prefs,bundle,"google",RoutePolicy.STABLE,Collections.singleton(RoutePolicy.region(HK)));
        RoutePolicy policy=RoutePolicy.read(prefs,bundle,"google");
        check(book.filter("",false,1,policy).isEmpty()
            &&book.filter("",false,-1,policy).equals(Collections.singletonList(HK)),"source and region intersection");
        bundle.getJSONArray("sourceGroups").getJSONObject(1).put("count",Integer.MAX_VALUE);
        book.bind(bundle.put("blob","changed.nodes"),null);
        check(book.sources.isEmpty()&&book.filter("",false).equals(SECOND),"malformed source map");
        refused(()->db.aggregate(new ProfileIO(),app,Arrays.asList(a,a)));
        db.choose("a","google",LOCAL);
        refused(()->db.aggregate(new ProfileIO(),app,Arrays.asList(a,b)));
        check(db.list().length()==2,"published stale aggregate");
        JSONObject metadata=Engine.obj("upload",512,"download",512,"total",2048,"expire",1800000000L);
        String line=Profiles.usageSummary(metadata);
        check(line.contains("1.00 KiB")&&line.contains("2.00 KiB")&&line.contains("剩余"),"byte units");
        check(Profiles.usageSummary(metadata.put("download",3072)).contains("超出"),"over-quota traffic");
        metadata.remove("upload");
        check(!Profiles.usageSummary(metadata).contains("剩余"),"remaining inferred from missing upload");
        check(Profiles.expirySummary(metadata,1799999999999L).matches("到期日\\s+\\d{4}-\\d{2}-\\d{2}")
            &&Profiles.expirySummary(metadata,1800000000000L).startsWith("已过期")
            &&Profiles.expirySummary(metadata.put("expire",Long.MAX_VALUE),0L).isEmpty(),"expiry boundary");
    }

    private static SharedPreferences prefs(){
        Map<String,Object> values=new HashMap<>();
        ClassLoader loader=SharedPreferences.class.getClassLoader();
        SharedPreferences.Editor editor=(SharedPreferences.Editor)Proxy.newProxyInstance(loader,
            new Class<?>[]{SharedPreferences.Editor.class},(self,method,args)->{
                String name=method.getName();
                if(name.startsWith("put"))values.put((String)args[0],args[1]);
                else if("remove".equals(name))values.remove(args[0]);
                else if("apply".equals(name))return null;
                else if("commit".equals(name))return true;
                else throw new UnsupportedOperationException(name);
                return self;
            });
        return (SharedPreferences)Proxy.newProxyInstance(loader,new Class<?>[]{SharedPreferences.class},
            (self,method,args)->{
                String name=method.getName();
                if("edit".equals(name))return editor;
                if("contains".equals(name))return values.containsKey(args[0]);
                if("getAll".equals(name))return new HashMap<>(values);
                if(name.startsWith("get"))return values.getOrDefault(args[0],args[1]);
                throw new UnsupportedOperationException(name);
            });
    }
    private static void policy(SharedPreferences prefs,Profiles db,String slot)throws Exception{
        JSONObject a=db.find("a"),b=db.find("b");
        prefs.edit().putBoolean(Tunnel.AUTO_SWITCH,true).apply();
        Set<String> all=RoutePolicy.available(a);
        Set<String> pair=new LinkedHashSet<>(Arrays.asList(RoutePolicy.region(HK),RoutePolicy.region(FAR)));
        check(all.size()==3&&pair.size()==2&&RoutePolicy.region(HK).equals(RoutePolicy.region(LOCAL)),"region inference");
        check(RoutePolicy.read(prefs,a,slot).regions.equals(all),"default regions");
        for(String mode:RoutePolicy.MODES){
            RoutePolicy.save(prefs,a,slot,mode,all);
            check(RoutePolicy.read(prefs,a,slot).regions.equals(all),"select all");
            RoutePolicy.save(prefs,a,slot,mode,Collections.emptySet());
            RoutePolicy empty=RoutePolicy.read(prefs,a,slot);
            check(!Tunnel.automatic(prefs,a,slot)&&empty.regions.isEmpty()
                &&empty.replacement(Collections.singletonMap(FAR,4),HK,0,0)==null,
                "clear became unrestricted");
            RoutePolicy.save(prefs,a,slot,mode,pair);
            for(String other:RoutePolicy.MODES){
                RoutePolicy.save(prefs,a,slot,other,RoutePolicy.read(prefs,a,slot).regions);
                RoutePolicy read=RoutePolicy.read(prefs,a,slot);
                check(read.mode.equals(other)&&read.regions.equals(pair),"mode changed selected regions");
            }
        }
        RoutePolicy.save(prefs,a,slot,RoutePolicy.STABLE,pair);
        RoutePolicy stable=RoutePolicy.read(prefs,a,slot);
        Map<String,Integer> ms=new LinkedHashMap<>();
        ms.put("香港 99",1);ms.put(OUT,2);ms.put(FAR,5);ms.put(LOCAL,550);
        check(stable.replacement(ms,HK,999,999)==null,"healthy sticky route moved");
        check(stable.replacement(ms,HK,0,80)==null&&stable.replacement(ms,HK,0,-1)==null
            &&stable.replacement(ms,HK,-1,0)==null,"unconfirmed failure moved route");
        ms.put(HK,1100);
        check(stable.replacement(ms,HK,0,0)==null,"ignored healthy group recheck");
        ms.remove(HK);
        check(LOCAL.equals(stable.replacement(ms,HK,0,0)),"faster foreign node displaced healthy local");
        ms.put(LOCAL,0);
        check(FAR.equals(stable.replacement(ms,HK,0,0)),"missing cross-region fallback");
        ms.put(FAR,-1);
        check(stable.replacement(ms,HK,0,0)==null,"unselected or foreign source chosen");
        ms.put(FAR,120);
        RoutePolicy.save(prefs,a,slot,RoutePolicy.SPEED,pair);
        RoutePolicy speed=RoutePolicy.read(prefs,a,slot);
        check(speed.replacement(ms,HK,199,199)==null&&FAR.equals(speed.replacement(ms,HK,200,200))
            &&speed.replacement(ms,HK,-1,300)==null,"80 ms speed hysteresis");
        RoutePolicy.save(prefs,a,slot,RoutePolicy.THRESHOLD,pair);
        RoutePolicy threshold=RoutePolicy.read(prefs,a,slot);
        check(threshold.replacement(ms,HK,1500,1500)==null&&threshold.replacement(ms,HK,1501,1500)==null
            &&FAR.equals(threshold.replacement(ms,HK,1501,1501)),"1500 ms threshold");
        ms.put(FAR,1501);
        check(threshold.replacement(ms,HK,0,0)==null,"threshold exceeded by replacement");
        RoutePolicy.save(prefs,a,slot,RoutePolicy.STABLE,pair);
        check(RoutePolicy.read(prefs,b,slot).regions.equals(RoutePolicy.available(b)),"cross-source preference leak");
    }

    private static void aliases(){
        check("日本".equals(RoutePolicy.region("Ｔｏｋｙｏ 01 〔香港订阅〕 (2)")),"NFKC or source suffix");
        check("美国".equals(RoutePolicy.region("🇺🇸 东京"))&&"日本".equals(RoutePolicy.region("NRT-1"))
            &&"其他".equals(RoutePolicy.region("Huskies"))&&"印尼".equals(RoutePolicy.region("印度尼西亚")),
            "flag precedence, airport, inside-word or country alias");
        Map<String,Integer> ms=new LinkedHashMap<>();
        ms.put("Portland",15);ms.put("Osaka",500);
        check("Osaka".equals(Engine.bestReplacement(ms,"Tokyo")),"unrestricted same-region fallback");
    }

    private static void failedOpen()throws Exception{
        Context ctx=app();
        for(boolean cancelled:new boolean[]{false,true}){
            Engine e=new Engine(ctx);
            File home=(File)field(Engine.class,"home").get(e);
            if(cancelled)e.abort();
            refused(()->e.open(ctx,utf8("proxies: []"),null));
            check(e.exited()&&e.closed()&&!home.exists()&&!e.alive(),"failed launch left cache or core");
            refused(()->e.open(ctx,payload(FIRST,80),null));
            check(e.closed()&&!home.exists(),"retired engine reopened");
        }
    }

    private static void reject(byte[] raw)throws Exception{
        try{Subscription.sanitize(raw);throw new AssertionError("invalid document accepted ("+raw.length+" bytes)");}
        catch(Engine.Problem expected){
            check(!expected.getMessage().contains("private-text"),"source details leaked in validation error");
        }
    }
    private static String repeat(String s,int count){
        StringBuilder out=new StringBuilder();
        for(int i=0;i<count;i++)out.append(s);
        return out.toString();
    }
    private static JSONArray onlyNodes(byte[] raw)throws Exception{
        JSONObject result=new JSONObject(string(raw));
        JSONArray nodes=result.getJSONArray("proxies");
        check(result.length()==1&&nodes.length()>0&&nodes.length()<=Engine.MAX_NODES,"unsafe document root");
        Set<String> names=new HashSet<>();
        for(int i=0;i<nodes.length();i++){
            JSONObject p=nodes.getJSONObject(i);
            String name=p.getString("name");
            check(names.add(name)&&Engine.validName(name)&&p.getInt("port")>0&&p.getInt("port")<=65535
                &&!p.getString("server").isEmpty(),"invalid or duplicate proxy");
            for(String field:new String[]{"script","rules","tun","external-controller","proxy-providers","dialer-proxy"})
                check(!p.has(field),"unsafe node field retained");
        }
        return nodes;
    }
    private static void extraction()throws Exception{
        String yaml="mixed-port: 99\nrules: [MATCH,REJECT]\nexternal-controller: 0.0.0.0:9090\n"
            +"script: {code: private-text}\ntun: {enable: true}\nproxies:\n"
            +"  - name: 香港 A\n    type: trojan\n    server: server.invalid\n    port: 443\n    password: demo\n"
            +"    network: ws\n    ws-opts:\n      path: /test\n      headers: {Host: portal.invalid, script: private-text}\n"
            +"    dialer-proxy: private-text\n    external-controller: private-text\n"
            +"  - {name: 香港 A, type: http, server: test.invalid, port: 1}\n"
            +"  - {name: DIRECT, type: direct}\nproxy-providers: {remote: private-text}\n";
        byte[] clean=Subscription.sanitize(utf8(yaml));
        JSONArray rows=onlyNodes(clean);
        check(rows.length()==2&&!string(clean).contains("private-text")&&"portal.invalid".equals(rows.getJSONObject(0)
            .getJSONObject("ws-opts").getJSONObject("headers").getString("Host")),"unsafe field or lost transport");
        check(Arrays.equals(clean,Subscription.sanitize(clean)),"normalization changed on reload");
        JSONArray expected=new JSONArray();
        for(int i=0;i<rows.length();i++)expected.put(rows.getJSONObject(i).getString("name"));
        Subscription.checkNames(clean,expected);
        refused(()->Subscription.checkNames(clean,new JSONArray().put(expected.get(1)).put(expected.get(0))));
        refused(()->Subscription.checkNames(clean,new JSONArray().put(expected.get(0))));
        byte[] single=utf8("trojan://demo@host.invalid:443#%E9%A6%99%E6%B8%AF");
        check(Subscription.nodeLink(string(single))&&!Subscription.nodeLink(string(single)+"\n")
            &&!Subscription.nodeLink("http://host.invalid")&&!Subscription.nodeLink("https://host.invalid"),
            "local node dispatch accepted a web URL or multiline input");
        check(Arrays.equals(Subscription.sanitize(single),Subscription.sanitize(Base64.getEncoder().encode(single))),
            "share URI Base64 parity");
        byte[] joined=Subscription.combine(Arrays.asList(single,single,payload(FIRST,101)),Arrays.asList("来源","来源","二"));
        rows=onlyNodes(joined);
        check(rows.length()==FIRST.size()+2&&rows.getJSONObject(0).getString("name").contains("来源")
            &&rows.getJSONObject(2).getString("name").contains("二"),"source labels missing from aggregate");
        byte[] tagged=Subscription.combine(Arrays.asList(payload(Collections.singletonList("Tokyo"),80),single),
            Arrays.asList("香港","东京"));
        check("日本".equals(RoutePolicy.region(onlyNodes(tagged).getJSONObject(0).getString("name")))
            &&"日本".equals(RoutePolicy.region("🇯🇵 美国中转")),"source or alias overrode exit region");
        refused(()->Subscription.combine(Arrays.asList(single,single),Arrays.asList("A","bad\nlabel")));
        refused(()->Subscription.combine(Arrays.asList(single,single),Arrays.asList("A","https://host.invalid")));
    }
    private static void malformed()throws Exception{
        String ok="{name: test, type: http, server: server.invalid, port: 80}";
        for(String bad:new String[]{
            "proxies: []","rules: [MATCH,REJECT]","script: {code: private-text}",
            "http://host.invalid/sub","HTTP://host.invalid","trojan://private-text@host.invalid:443#bad%00name",
            "proxies: [!!map "+ok+"]","proxies: [&a [*a,*a,*a], *a]",
            "proxies: ["+ok+"]\nproxies: ["+ok+"]","proxies: [{<<: *defaults}]",
            "proxies: ["+ok.replace("80","0")+"]","proxies: ["+ok.replace("80","65536")+"]",
            "proxies: ["+ok.replace("80","1.9")+"]","proxies: ["+ok.replace("80","80, port: 81")+"]",
            "proxies: ["+ok.replace("http","trojan")+"]","proxies: ["+ok.replace("server.invalid","http://private-text")+"]",
            "proxies: ["+ok.replace("test",repeat("x",257))+"]","proxies: ["+ok.replace("test",repeat("x",65536))+"]",
            "proxies: "+repeat("[",12000)+ok+repeat("]",12000),
            "proxies:\n"+repeat("  - "+ok+"\n",Engine.MAX_NODES+1)})reject(utf8(bad));
        reject(new byte[Profiles.LIMIT+1]);
        byte[] invalidText=utf8("proxies: ["+ok+"]");
        invalidText[invalidText.length-3]=(byte)0xff;
        reject(invalidText);
        reject(Base64.getEncoder().encode(utf8("http://private-text")));
        refused(()->Profiles.checked("http://host.invalid/sub"));
        check(Profiles.extractLink("http://host.invalid/sub").isEmpty(),"plaintext URL extracted");
        String valid="proxies: ["+ok+"]";
        for(int c=0;c<=159;c++)if(Character.isISOControl(c)){
            reject(utf8(valid.replace("test","\"a"+String.format(Locale.ROOT,"\\u%04x",c)+"b\"")));
        }
    }

    // Fixed seed. Truncation, replacement and insertion may still form valid records.
    // Every accepted mutation must normalize to a bounded, reloadable provider.
    private static void mutations()throws Exception{
        Random random=new Random(0x6b2026);
        byte[] original=payload(FIRST,443);
        int accepted=0;
        for(int i=0;i<512;i++){
            byte[] candidate=original.clone();
            int at=random.nextInt(candidate.length);
            if(i%3==0)candidate=Arrays.copyOf(candidate,at);
            else if(i%3==1)candidate[at]=(byte)random.nextInt(256);
            else{
                byte[] split=new byte[candidate.length+1];
                System.arraycopy(candidate,0,split,0,at);
                split[at]=(byte)random.nextInt(128);
                System.arraycopy(candidate,at,split,at+1,candidate.length-at);
                candidate=split;
            }
            byte[] clean;
            try{clean=Subscription.sanitize(candidate);}
            catch(Engine.Problem rejected){continue;}
            accepted++;
            onlyNodes(clean);
            check(Arrays.equals(clean,Subscription.sanitize(clean)),"mutation normalization drift at "+i);
        }
        check(accepted>0&&accepted<512,"mutator did not exercise both outcomes");
        System.out.println("W6 mutation seed=0x6b2026 accepted="+accepted+" rejected="+(512-accepted));
    }

    private static void drain()throws Exception{
        Tunnel.worker.submit(()->{}).get(5,TimeUnit.SECONDS);
    }
    private static void await(CountDownLatch latch){
        try{check(latch.await(5,TimeUnit.SECONDS),"worker stalled");}
        catch(InterruptedException e){Thread.currentThread().interrupt();throw new AssertionError(e);}
    }
    private static void consent(Runnable hook)throws Exception{
        field(VpnService.class,"beforeConsent").set(null,hook);
    }
    private static Intent connect(Profiles db){
        return new Intent().putExtra(Tunnel.TARGET,Tunnel.target(db.active()));
    }
    private static void startup()throws Exception{
        Profiles db=seeded(app());
        Tunnel t=new Tunnel();
        CountDownLatch entered=new CountDownLatch(1),release=new CountDownLatch(1);
        AtomicInteger attempts=new AtomicInteger();
        try{
            consent(()->{attempts.incrementAndGet();entered.countDown();await(release);throw new SecurityException();});
            t.onStartCommand(connect(db),0,1);
            await(entered);
            ProfileIO pending=new ProfileIO();
            Future<?> stop=pool.submit(()->t.onStartCommand(new Intent(Tunnel.STOP),0,2));
            Future<?> revoke=pool.submit(t::onRevoke);
            stop.get(3,TimeUnit.SECONDS);revoke.get(3,TimeUnit.SECONDS);
            t.onStartCommand(connect(db),0,3);
            t.onRevoke();
            release.countDown();
            drain();
            check(!Tunnel.busy&&Tunnel.running==null&&attempts.get()==1,"late startup after cancellation");
            try{pending.commit(()->{throw new AssertionError("stale commit");});throw new AssertionError("stale job");}
            catch(CancellationException expected){}
            consent(()->{attempts.incrementAndGet();throw new SecurityException();});
            t.onStartCommand(connect(db),0,4);
            drain();drain();
            check(!Tunnel.busy&&Tunnel.running==null&&attempts.get()==2&&!Tunnel.message.isEmpty(),"prepare error leaked state");
            consent(null);
            t.onStartCommand(connect(db),0,5);
            drain();drain();
            check(!Tunnel.busy&&Tunnel.message.contains("授权"),"service did not recover after exception");
        }finally{consent(null);release.countDown();t.onDestroy();drain();}
    }

    // An in-memory selector API controls acknowledgment order. Engine.healthy still
    // uses the real HTTP client, and Engine.close must reap a real JVM child.
    private static final class Bank implements LiveNodes.Api {
        final Map<String,String> now=new LinkedHashMap<>();
        final JSONArray all=new JSONArray(),second=new JSONArray();
        int writes,probes,groups;
        final List<String> checked=new ArrayList<>();
        boolean fail,local=true;
        Runnable checkingLocal;
        Bank(){
            for(String key:SLOTS)now.put(key,"RW-A:"+HK);
            for(String name:FIRST)all.put("RW-A:"+name);
            for(String name:SECOND){all.put("RW-B:"+name);second.put("RW-B:"+name);}
        }
        public JSONObject call(String path,String method,JSONObject body,int timeout)throws Exception{
            if(path.equals("/providers/proxies/reserve"))return new JSONObject();
            if(path.equals("/proxies")){
                JSONObject table=Engine.obj("RW-test-B",Engine.obj("all",second));
                for(String slot:SLOTS)table.put(slot,Engine.obj("all",all));
                return Engine.obj("proxies",table);
            }
            if(path.contains("/healthcheck?")){
                String raw=URLDecoder.decode(path.substring(0,path.indexOf("/healthcheck?")),"UTF-8");
                String node=raw.substring(raw.lastIndexOf(':')+1);
                synchronized(this){probes++;checked.add(node);}
                check(FIRST.contains(node),"unrecognized probe");
                if(LOCAL.equals(node)&&checkingLocal!=null)checkingLocal.run();
                return Engine.obj("delay",HK.equals(node)?(fail?0:800):LOCAL.equals(node)?(local?900:0):FAR.equals(node)?20:1);
            }
            if(path.startsWith("/group/")){
                groups++;
                return Engine.obj("RW-A:"+LOCAL,local?900:0,"RW-A:"+FAR,20,"RW-A:"+OUT,1);
            }
            String slot=path.substring(path.lastIndexOf('/')+1);
            check(path.startsWith("/proxies/")&&now.containsKey(slot),"unexpected controller endpoint");
            if("PUT".equals(method)){writes++;now.put(slot,body.getString("name"));}
            return Engine.obj("now",now.get(slot),"all",all);
        }
    }
    private static void heartbeat(ServerSocket server)throws IOException{
        while(!server.isClosed()){
            try(Socket peer=server.accept()){
                peer.setSoTimeout(3000);
                BufferedReader in=new BufferedReader(new InputStreamReader(peer.getInputStream(),StandardCharsets.US_ASCII));
                String header=in.readLine();
                check(header!=null&&header.startsWith("GET /configs "),"unexpected loopback request");
                while((header=in.readLine())!=null&&!header.isEmpty()){}
                String json="{\"tun\":{\"enable\":true}}";
                peer.getOutputStream().write(utf8("HTTP/1.1 200 OK\r\nContent-Length: "+json.length()+
                    "\r\nConnection: close\r\n\r\n"+json));
            }catch(SocketException closed){if(!server.isClosed())throw closed;}
        }
    }
    private interface Scenario {
        void run(Profiles db,Tunnel t,Engine e,Bank bank,Process child,FileDescriptor fd)throws Exception;
    }
    private static void session(Scenario scenario)throws Exception{
        Context ctx=app();
        Profiles db=seeded(ctx);
        Tunnel service=new Tunnel();
        Future<?> responder;
        try(Engine e=new Engine(ctx);ServerSocket server=new ServerSocket(0,8,InetAddress.getByName("127.0.0.1"))){
            responder=pool.submit(()->{heartbeat(server);return null;});
            File home=(File)field(Engine.class,"home").get(e);
            put(e,"endpoint","http://127.0.0.1:"+server.getLocalPort());
            Bank bank=new Bank();
            JSONObject groups=new JSONObject();
            for(String key:Engine.KEYS)groups.put(key,key);
            put(e,"groups",groups);
            put(e,"live",new LiveNodes(bank,home,groups,Engine.KEYS,""));
            e.names=FIRST;
            File stub=Files.write(home.toPath().resolve("tun"),utf8("tun")).toFile();
            Process child=new ProcessBuilder(new File(System.getProperty("java.home"),"bin/java").getPath(),
                "-XX:-UsePerfData","-Djava.io.tmpdir="+root,"-Duser.home="+root,"-cp",System.getProperty("java.class.path"),
                Wave3AndroidHardeningChecks.class.getName(),"child").start();
            try(ParcelFileDescriptor pfd=ParcelFileDescriptor.open(stub,ParcelFileDescriptor.MODE_READ_ONLY)){
                check(child.getInputStream().read()==42,"child startup");
                put(e,"process",child);
                field(Tunnel.class,"owner").set(null,service);
                put(service,"owned",e);put(service,"tun",pfd);
                Tunnel.running=e;Tunnel.runningId="a";Tunnel.busy=false;Tunnel.state="已连接";
                check(Tunnel.online(),"session setup");
                scenario.run(db,service,e,bank,child,pfd.getFileDescriptor());
            }finally{
                service.onDestroy();drain();
                if(child.isAlive())child.destroyForcibly().waitFor();
            }
            check(e.closed()&&!home.exists()&&!Tunnel.busy&&Tunnel.running==null,"session cleanup incomplete");
        }
        responder.get(3,TimeUnit.SECONDS);
    }

    private static void liveSwitch(Profiles db,Tunnel t,Engine e,Bank bank,Process child,FileDescriptor fd)throws Exception{
        Path dir=db.dir.toPath(),index=dir.resolve("index.json");
        byte[] original=Files.readAllBytes(index);
        Path obstacle=Files.createDirectory(dir.resolve("index.json.new"));
        try{
            refused(()->db.switchTo("b"));
            check(bank.writes==2*SLOTS.length&&db.active()==db.find("a")&&"a".equals(Tunnel.runningId)
                &&Arrays.equals(original,Files.readAllBytes(index))&&FIRST.equals(e.names),"partial live commit");
            for(String key:SLOTS)check(("RW-A:"+HK).equals(bank.now.get(key))&&HK.equals(e.selected(key)),"bank rollback");
            File home=(File)field(Engine.class,"home").get(e);
            check(!new File(home,"next.tmp").exists()&&!string(Files.readAllBytes(home.toPath().resolve("reserve.yaml")))
                .contains(SECOND.get(1)),"inactive provider leaked");
        }finally{Files.delete(obstacle);}
        db.switchTo("b");
        refused(()->db.remove("b"));
        check("b".equals(Tunnel.runningId)&&db.active()==db.find("b")&&SECOND.equals(e.names)&&Tunnel.online(),"live retry");
        for(String key:SLOTS)check(("RW-B:"+HK).equals(bank.now.get(key))&&HK.equals(e.selected(key)),"new provider");
        child.destroyForcibly().waitFor();
        Method health=Tunnel.class.getDeclaredMethod("checkHealth",Engine.class);
        health.setAccessible(true);health.invoke(t,e);
        drain();
        check(!fd.valid()&&!Tunnel.busy&&Tunnel.running==null&&e.exited(),"crashed child retained TUN");
    }

    private static void overlap(Profiles db,Tunnel old,Engine e,Bank bank,Process child,FileDescriptor fd)throws Exception{
        Tunnel next=new Tunnel();
        CountDownLatch ready=new CountDownLatch(1),release=new CountDownLatch(1);
        try{
            consent(()->{ready.countDown();await(release);});
            next.onStartCommand(connect(db),0,11);
            check(!fd.valid()&&Tunnel.running!=e,"replacement service did not release old VPN");
            await(ready);
            check(e.exited()&&!child.isAlive(),"new prepare raced the old core");
            old.onStartCommand(new Intent(Tunnel.STOP),0,12);
            old.onDestroy();old.onRevoke();
            check(field(Tunnel.class,"owner").get(null)==next&&Tunnel.busy&&!Tunnel.isStopping(),"late callback stopped replacement");
            release.countDown();drain();drain();
            check(!Tunnel.busy&&Tunnel.message.contains("授权"),"replacement did not finish");
        }finally{consent(null);release.countDown();next.onDestroy();drain();}
    }

    private static Future<?> sweep(Tunnel t,Engine e,SharedPreferences prefs)throws Exception{
        Method maintain=Tunnel.class.getDeclaredMethod("maintain",Engine.class,long.class,SharedPreferences.class);
        maintain.setAccessible(true);
        AtomicLong epoch=(AtomicLong)field(Tunnel.class,"policyEpoch").get(null);
        Tunnel.manualTouchAt=android.os.SystemClock.elapsedRealtime()-121000;
        return Tunnel.worker.submit(()->maintain.invoke(t,e,epoch.get(),prefs));
    }
    private static SharedPreferences automatic(Profiles db,Set<String> regions){
        SharedPreferences prefs=prefs();
        prefs.edit().putBoolean(Tunnel.AUTO_SWITCH,true).apply();
        for(String slot:SLOTS)RoutePolicy.save(prefs,db.active(),slot,RoutePolicy.STABLE,regions);
        return prefs;
    }
    private static void guard(Profiles db,Tunnel t,Engine e,Bank bank,Process child,FileDescriptor fd)throws Exception{
        SharedPreferences prefs=automatic(db,new HashSet<>(Arrays.asList(RoutePolicy.region(HK),RoutePolicy.region(FAR))));
        int stage=0;
        for(String expected:new String[]{HK,LOCAL,FAR}){
            bank.fail=stage>0;bank.local=stage<2;bank.probes=bank.writes=bank.groups=0;
            bank.checked.clear();
            sweep(t,e,prefs).get(10,TimeUnit.SECONDS);
            check(!Tunnel.maintaining&&Tunnel.online()&&bank.probes>=(stage==0?1:2)
                &&bank.writes==(stage==0?0:SLOTS.length),"maintenance probes, writes or health");
            check(bank.groups==0&&!bank.checked.contains(OUT)&&bank.checked.contains(FAR)==(stage==2)
                &&bank.checked.contains(LOCAL)==(stage>0),"probed an unnecessary region");
            if(stage>0)check(Collections.frequency(bank.checked,stage==1?HK:LOCAL)>=2,"not two consecutive failures");
            for(String slot:SLOTS)check(expected.equals(e.selected(slot))
                &&expected.equals(db.active().getJSONObject("chosen").getString(slot)),"route not committed: "+slot);
            stage++;
        }
        t.onRevoke();drain();
        check(!child.isAlive()&&!fd.valid()&&e.exited(),"guard teardown");
    }
    private static void allRegions(Profiles db,Tunnel t,Engine e,Bank bank,Process child,FileDescriptor fd)throws Exception{
        bank.fail=true;
        sweep(t,e,automatic(db,RoutePolicy.available(db.active()))).get(10,TimeUnit.SECONDS);
        check(bank.groups==1&&bank.probes==2&&bank.writes==SLOTS.length,"duplicate all-region probes");
        for(String slot:SLOTS)check(LOCAL.equals(e.selected(slot)),"group probe lost same-region preference");
        t.onStartCommand(new Intent(Tunnel.STOP),0,6);drain();
        check(!child.isAlive()&&!fd.valid()&&e.exited(),"all-region teardown");
    }
    private static void mixedModes(Profiles db,Tunnel t,Engine e,Bank bank,Process child,FileDescriptor fd)throws Exception{
        JSONObject p=db.active();
        Set<String> selected=new HashSet<>(Arrays.asList("香港","日本"));
        SharedPreferences prefs=automatic(db,selected);
        RoutePolicy.save(prefs,p,"google",RoutePolicy.SPEED,selected);
        RoutePolicy.save(prefs,p,"codex",RoutePolicy.THRESHOLD,selected);
        RoutePolicy.save(prefs,p,"muse",RoutePolicy.SPEED,Collections.emptySet());
        RoutePolicy.save(prefs,p,"other",RoutePolicy.SPEED,selected);
        prefs.edit().putBoolean(Tunnel.holdKey(p,"other"),true).apply();
        sweep(t,e,prefs).get(5,TimeUnit.SECONDS);
        check(bank.writes==1&&bank.groups==0&&!bank.checked.contains(OUT),"mixed policy scope");
        for(String key:SLOTS){
            String expected=key.equals("google")?FAR:HK;
            check(expected.equals(e.selected(key))&&expected.equals(db.active().getJSONObject("chosen").getString(key)),
                "mixed mode changed wrong selector");
        }
        t.onRevoke();drain();
    }
    private static void changedPolicy(Profiles db,Tunnel t,Engine e,Bank bank,Process child,FileDescriptor fd)throws Exception{
        JSONObject snapshot=db.active();
        SharedPreferences prefs=automatic(db,Collections.singleton("香港"));
        CountDownLatch started=new CountDownLatch(1),release=new CountDownLatch(1),finished=new CountDownLatch(1);
        bank.fail=true;
        bank.checkingLocal=()->{
            started.countDown();
            try{release.await(5,TimeUnit.SECONDS);}
            catch(InterruptedException stop){Thread.currentThread().interrupt();}
            finally{finished.countDown();}
        };
        Future<?> running=sweep(t,e,prefs);
        try{
            await(started);
            RoutePolicy.save(prefs,snapshot,"google",RoutePolicy.STABLE,Collections.emptySet());
            // The running sweep must notice the policy epoch without a probe response.
            running.get(2,TimeUnit.SECONDS);
            check(finished.await(2,TimeUnit.SECONDS),"obsolete probe still running");
            check(Tunnel.online()&&!Tunnel.maintaining&&bank.writes==0&&db.active()==snapshot,
                "obsolete probe committed after a policy edit");
        }finally{release.countDown();}
        t.onRevoke();drain();
    }
    private static void cancelProbe(Profiles db,Tunnel t,Engine e,Bank bank,Process child,FileDescriptor fd)throws Exception{
        JSONObject snapshot=db.active();
        CountDownLatch started=new CountDownLatch(1),release=new CountDownLatch(1);
        bank.fail=true;
        bank.checkingLocal=()->{started.countDown();await(release);};
        Future<?> running=sweep(t,e,automatic(db,Collections.singleton(RoutePolicy.region(HK))));
        try{
            await(started);
            t.onRevoke();
            check(!fd.valid()&&Tunnel.running==null,"revoke queued behind an active probe");
        }finally{release.countDown();}
        running.get(5,TimeUnit.SECONDS);drain();
        check(!child.isAlive()&&e.closed()&&db.active()==snapshot&&bank.writes==0,"late publication after revoke");
        long deadline=System.nanoTime()+TimeUnit.SECONDS.toNanos(3);
        while(Thread.getAllStackTraces().keySet().stream().anyMatch(x->"vpn-probe".equals(x.getName())&&x.isAlive())){
            check(System.nanoTime()<deadline,"probe thread leaked");
            Thread.sleep(10);
        }
    }

    public static void main(String[] args)throws Exception{
        if("Dalvik".equals(System.getProperty("java.vm.name")))throw new IllegalStateException("host only");
        root=Files.createTempDirectory("wave6-");
        try{
            test("vault integrity, missing key and recovery",Wave6AndroidParityAndFuzzChecks::vault);
            test("offline switch and delete rollback",Wave6AndroidParityAndFuzzChecks::transactions);
            test("replica outage and recovery",Wave6AndroidParityAndFuzzChecks::replica);
            test("source, expiry and traffic summaries",Wave6AndroidParityAndFuzzChecks::summaries);
            test("node extraction and multi-source aggregation",Wave6AndroidParityAndFuzzChecks::extraction);
            test("bounded YAML, malformed URI and controls",Wave6AndroidParityAndFuzzChecks::malformed);
            test("deterministic input mutations",Wave6AndroidParityAndFuzzChecks::mutations);
            test("region aliases and aggregation labels",Wave6AndroidParityAndFuzzChecks::aliases);
            test("failed and cancelled engine open",Wave6AndroidParityAndFuzzChecks::failedOpen);
            Profiles db=seeded(app());
            SharedPreferences settings=prefs();
            for(String slot:SLOTS)test("regions and stable-IP "+slot,()->policy(settings,db,slot));
            test("online switch rollback and core crash",()->session(Wave6AndroidParityAndFuzzChecks::liveSwitch));
            test("concurrent stop, revoke and consent error recovery",Wave6AndroidParityAndFuzzChecks::startup);
            test("replacement service before old destroy",()->session(Wave6AndroidParityAndFuzzChecks::overlap));
            test("five-slot watchdog integration",()->session(Wave6AndroidParityAndFuzzChecks::guard));
            test("all-region bulk probes",()->session(Wave6AndroidParityAndFuzzChecks::allRegions));
            test("mixed modes, empty regions and hold",()->session(Wave6AndroidParityAndFuzzChecks::mixedModes));
            test("policy edit interrupts pending probes",()->session(Wave6AndroidParityAndFuzzChecks::changedPolicy));
            test("revoke while candidate probe blocked",()->session(Wave6AndroidParityAndFuzzChecks::cancelProbe));
        }finally{
            pool.shutdownNow();Tunnel.worker.shutdownNow();ProfileIO.jobs.shutdownNow();
            Engine.erase(root.toFile());
        }
        check(!Files.exists(root),"leaked workspace");
        System.out.println("PASS Wave6AndroidParityAndFuzzChecks ("+cases+" cases)");
    }
}
