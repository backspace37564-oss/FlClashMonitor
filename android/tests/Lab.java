package io.routewatch.mobile;
import android.app.*;
import android.content.*;
import android.os.Bundle;
import java.net.*;
import java.io.*;
import java.lang.reflect.Field;
import java.nio.file.Files;
import java.util.*;
import java.util.concurrent.atomic.AtomicBoolean;
import org.json.*;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

public class Lab extends Instrumentation {
    private Bundle args;
    public void onCreate(Bundle args){this.args=args;start();}
    static void require(boolean ok,String desc){if(!ok)throw new AssertionError(desc);}
    private static String readRequest(BufferedReader in)throws IOException{
        String first=in.readLine();
        if(first==null)return "";
        for(int count=0;count<64;count++){
            String line=in.readLine();
            if(line==null||line.isEmpty())return first;
        }
        throw new IOException("too many request headers");
    }
    private static boolean serve(Socket client,String host)throws IOException{
        client.setSoTimeout(5500);
        BufferedReader in=new BufferedReader(new InputStreamReader(client.getInputStream(),"US-ASCII"));
        OutputStream out=client.getOutputStream();
        String first=readRequest(in);
        String target=java.util.regex.Pattern.quote(host);
        boolean tunnel=first.matches("CONNECT "+target+":80 HTTP/1[.][01]");
        if(tunnel){
            out.write("HTTP/1.1 200 Connection Established\r\n\r\n".getBytes("US-ASCII"));
            out.flush();
            first=readRequest(in);
        }
        boolean seen=tunnel?first.matches("GET /local HTTP/1[.][01]"):
            first.matches("GET http://"+target+"(?::80)?/local HTTP/1[.][01]");
        if(!seen)return false;
        byte[] proof="RW618CB-local-response".getBytes("US-ASCII");
        out.write(("HTTP/1.1 200 OK\r\nContent-Length: "+proof.length+"\r\nConnection: close\r\n\r\n").getBytes("US-ASCII"));
        out.write(proof);out.flush();
        return true;
    }
    private interface Condition {boolean ok()throws Exception;}
    private static void await(Condition condition,long timeout,String reason)throws Exception{
        long end=android.os.SystemClock.elapsedRealtime()+timeout;
        while(!condition.ok()){
            if(android.os.SystemClock.elapsedRealtime()>=end)throw new AssertionError(reason);
            Thread.sleep(25);
        }
    }
    private static Tunnel service()throws Exception{
        Field owner=Tunnel.class.getDeclaredField("owner");
        owner.setAccessible(true);
        return (Tunnel)owner.get(null);
    }
    private static Object read(Tunnel t,String name)throws Exception{
        Field field=Tunnel.class.getDeclaredField(name);
        field.setAccessible(true);
        synchronized(t){return field.get(t);}
    }
    private static void deliver(Context app,Tunnel t,Intent command)throws Exception{
        require(t!=null&&service()==t,"service changed before delivery");
        int before=(Integer)read(t,"latestId");
        if(Tunnel.STOP.equals(command.getAction()))app.startService(command);
        else app.startForegroundService(command);
        await(()->(Integer)read(t,"latestId")!=before,4000,"command not delivered");
    }
    private static void cycle(Context app,Profiles db,JSONObject inactive,String action)throws Exception{
        Tunnel t=service();
        Engine old=Tunnel.running;
        JSONObject profile=db.active();
        String target=Tunnel.target(profile);
        Intent connect=new Intent(app,Tunnel.class).putExtra(Tunnel.TARGET,target);
        Intent stop=new Intent(app,Tunnel.class).setAction(Tunnel.STOP);
        require(t!=null&&old!=null&&Tunnel.online(),"missing service");
        String token=(String)read(t,"stopToken");
        FileDescriptor fd=((android.os.ParcelFileDescriptor)read(t,"tun")).getFileDescriptor();
        require(token!=null&&fd.valid(),"missing live session");
        CountDownLatch blocked=new CountDownLatch(1),release=new CountDownLatch(1);
        Tunnel.worker.execute(()->{
            blocked.countDown();
            try{release.await(30,TimeUnit.SECONDS);}catch(InterruptedException e){Thread.currentThread().interrupt();}
        });
        try{
            require(blocked.await(4,TimeUnit.SECONDS),"worker not blocked");
            if("revoke".equals(action))t.onRevoke();
            else deliver(app,t,stop);
            deliver(app,t,stop);
            await(()->!old.alive()&&!fd.valid()&&Tunnel.running==null,3000,"old VPN survived");
            Intent stale=new Intent(app,Tunnel.class).putExtra(Tunnel.TARGET,Tunnel.target(inactive));
            if("resume".equals(action))deliver(app,t,stale);
            deliver(app,t,connect);
            deliver(app,t,new Intent(connect));
            deliver(app,t,stale);
            Intent kept=(Intent)read(t,"restart");
            require(kept!=null&&target.equals(kept.getStringExtra(Tunnel.TARGET)),"stale target won");
            deliver(app,t,new Intent(app,Tunnel.class));
            deliver(app,t,new Intent(stop).putExtra("stopSession",token));
            Intent queued=(Intent)read(t,"restart");
            require(queued!=null&&target.equals(queued.getStringExtra(Tunnel.TARGET))
                &&Tunnel.busy&&Tunnel.running==null,"lost targeted restart");
            if("cancel".equals(action)){
                deliver(app,t,stop);
                deliver(app,t,stop);
            }else if("revoke".equals(action)){
                t.onRevoke();
            }
            if(!"resume".equals(action))require(read(t,"restart")==null&&read(t,"disconnect")==null
                &&"正在断开".equals(Tunnel.state),"cancel left pending work");
        }finally{release.countDown();}
        if(!"resume".equals(action)){
            await(()->!Tunnel.busy&&service()==null,10000,"cancel cleanup");
            require(Tunnel.running==null&&!Tunnel.online()&&!fd.valid(),"unexpected restart");
            require("revoke".equals(action)?Tunnel.message.contains("收回"):Tunnel.message.isEmpty(),"wrong stop reason");
            app.startForegroundService(connect);
        }
        await(()->Tunnel.online()&&!Tunnel.busy,18000,"reconnect "+action);
        Engine current=Tunnel.running;
        require(current!=old&&profile==db.active()&&profile.getString("id").equals(Tunnel.runningId),"wrong session");
        java.lang.reflect.Method health=Tunnel.class.getDeclaredMethod("checkHealth",Engine.class);
        health.setAccessible(true);
        health.invoke(t,old);
        require(current==Tunnel.running&&Tunnel.online()&&current.healthy(),"late health callback");
        for(String key:Engine.KEYS)if(!"domestic".equals(key))
            require(current.selected(key).equals(profile.getJSONObject("chosen").getString(key)),"lost "+key);
    }
    public void onStart(){
        Bundle out=new Bundle();
        String step="start";
        Context app=getTargetContext();
        try(ServerSocket dest=new ServerSocket(0,5,InetAddress.getByName("127.0.0.1"))){
            require("io.routewatch.mobile.preview.lab".equals(app.getPackageName()),"unsafe lab target");
            require("io.routewatch.tests.preview.lab".equals(getContext().getPackageName()),"unsafe instrumentation package");
            require(args!=null&&"yes".equals(args.getString("disposable")),"missing disposable test authorization");
            require(Arrays.asList("probe","denied","route","dns","vpn","panel","lifecycle").contains(args.getString("mode")),"unknown mode");
            Profiles db=Profiles.get(app);
            step="catalog-contract";
            CatalogChecks.run(app,db);
            step="recheck";
            RecoveryChecks.run(app);
            out.putString("BACKUP","PASS retry of uncertain commit, replica conflict and authorization target");
            out.putString("CATALOG","PASS index conflict, read-back and oversized index recovery");
            step="notice";
            for(String file:MainActivity.NOTICES){
                require(Engine.text(app.getAssets().open(file),131072).length()>100,"empty notice");
            }
            require("VPN down".equals(MainActivity.feedback(0,"","","old speed","VPN down")),"masked disconnect");
            out.putString("UI","PASS notices and disconnect priority");
            require("https://example.invalid/sub?token=fixture".equals(
                Profiles.extractLink("复制这段文字 https://example.invalid/sub?token=fixture）。")),"share link extraction");
            require(Profiles.extractLink("http://example.invalid/sub").isEmpty(),"cleartext link accepted");
            Intent shared=new Intent(Intent.ACTION_SEND).setType("text/plain")
                .putExtra(Intent.EXTRA_TEXT,"请看这个订阅 https://example.invalid/share");
            require("https://example.invalid/share".equals(MainActivity.sharedLink(shared)),"send intent link");
            Map<String,Integer> rank=new LinkedHashMap<>();
            rank.put("Tokyo",90);rank.put("Portland",41);rank.put("剩余流量：10 GB",5);rank.put("Osaka",73);
            require("Portland".equals(Engine.bestReplacement(rank,"Failed")),"replacement ranking");
            require(Engine.bestReplacement(rank,"Tokyo")==null,"replaced healthy current unexpectedly");
            out.putString("LINK","PASS share extraction and replacement ranking");
            require("星港节点 2".equals(MainActivity.fileTitle("星港节点 2.yaml")),"file title");
            for(String unsafe:new String[]{"https://host.invalid/a?key=abc","abc1234567890123456789.yml","a/b.yaml","a\nb.conf"})
                require(MainActivity.fileTitle(unsafe).isEmpty(),"unsafe file title");
            step="import";
            require(!db.catalog.locked&&db.active()==null&&db.list().length()==0,"refusing nonempty test profile");
            require(!Tunnel.online()&&Tunnel.running==null&&!Tunnel.busy,"test target in use");
            if("panel".equals(args.getString("mode"))){
                step="first import feedback";
                require(MainActivity.feedback(0,"","","部分更新失败","VPN down").equals("VPN down\n部分更新失败"),"hidden update failure");
                PanelChecks.emptyImport(this,db);
                step="import";
            }
            String sub="mixed-port: 8081\nexternal-controller: 0.0.0.0:9999\nrules: [MATCH,REJECT]\nproxies:\n  - {name: 东京, type: http, server: 127.0.0.1, port: 1}\n  - {name: Portland, type: http, server: 127.0.0.1, port: "+dest.getLocalPort()+"}\n";
            JSONObject p=db.add(app,"Sample","","expire=1876543210; total=12345",sub.getBytes("UTF-8"),null);
            require(p.getJSONArray("nodes").length()==2,"count");
            step="favorites";
            SharedPreferences prefs=app.getSharedPreferences(Tunnel.PREFS,Context.MODE_PRIVATE);
            NodeBook book=new NodeBook(prefs);
            book.bind(p,null);
            require(book.names.size()==2&&book.filter("po land",false).equals(Arrays.asList("Portland")),"node filter");
            book.toggle("Portland");
            require(book.filter("",true).equals(Arrays.asList("Portland")),"starred filter");
            book.favoritesFirst=true;
            require("Portland".equals(book.filter("",false).get(0)),"favorite before subscription order");
            book.favoritesFirst=false;
            book.record("Portland",34,50);book.order=1;
            require("Portland".equals(book.filter("",false).get(0)),"delay sort");
            require(!book.expire(NodeBook.TTL+49)&&book.expire(NodeBook.TTL+50)&&book.delay("Portland")==null,"stale delay");
            JSONObject clone=new JSONObject(p.toString()).put("id","different");
            book.bind(clone,null);require(!book.starred("Portland"),"cross-source star");
            book.bind(p,null);require(book.starred("Portland"),"lost star");
            book.toggle("Portland");
            prefs.edit().putBoolean(Tunnel.AUTO_SWITCH,true).putInt(Tunnel.INTERVAL,120)
                .putBoolean(Tunnel.holdKey(p,"codex"),true).apply();
            require(Tunnel.interval(prefs)==120&&!Tunnel.automatic(prefs,p,"codex")&&Tunnel.automatic(prefs,p,"google")
                &&!Tunnel.automatic(prefs,p,"domestic")&&Tunnel.automatic(prefs,clone,"codex"),"guard scope");
            prefs.edit().putBoolean(Tunnel.AUTO_SWITCH,false).remove(Tunnel.INTERVAL)
                .remove(Tunnel.holdKey(p,"codex")).remove(NodeBook.key(p.optString("id"))).apply();
            require(!Tunnel.automatic(prefs,p,"google"),"global switch");
            out.putString("NODES","PASS search, source-specific stars, order, expiry, per-group hold");
            step="catalog";
            if("panel".equals(args.getString("mode"))){
                step="ui-recreate";
                PanelChecks.run(this,db);
                out.putString("PANEL","PASS inline node settings, back, recreation, draft, retry, measurements and feedback");
                step="catalog";
            }
            File nodes=new File(db.dir,p.getString("blob"));
            // Restore the exact envelope, never the decrypted return value of load().
            byte[] intact=Files.readAllBytes(nodes.toPath());
            require(ProfileVault.sealed(intact),"unprotected fixture");
            byte[] swapped=intact.clone();swapped[swapped.length-1]^=1;
            Files.write(nodes.toPath(),swapped);
            try{db.load(p);throw new AssertionError("accepted different blob");}
            catch(IOException expected){}finally{Files.write(nodes.toPath(),intact);}
            JSONObject provider=new JSONObject(new String(db.load(p),"UTF-8"));
            require(provider.length()==1&&provider.getJSONArray("proxies").length()==2,"imported non-provider fields");
            JSONObject corrupt=new JSONObject(p.toString());
            corrupt.getJSONObject("chosen").put("codex","missing-node");
            require(db.invalidPicks(corrupt)==1,"invalid pick not detected");
            String id=p.getString("id");
            step="rollback";
            try{db.add(app,"Broken","","","proxies: []".getBytes(),p);throw new AssertionError("accepted empty");}catch(Engine.Problem expected){}
            require(db.active().getString("id").equals(id),"lost old source");
            step="retain";
            String changed=sub.replace("东京","Osaka");
            try{db.add(app,"Update","","",changed.getBytes("UTF-8"),p);throw new AssertionError("lost selection");}catch(Engine.Problem expected){}
            require(db.active().optLong("expire")==1876543210L,"lost metadata");
            p=db.add(app,"Sample","","upload=25",sub.getBytes("UTF-8"),db.active());
            require(p.optLong("expire")==1876543210L&&p.optLong("upload")==25&&p.optLong("total")==12345,"partial usage");
            byte[] uri=android.util.Base64.encode("trojan://example@127.0.0.1:9#Mock".getBytes(),android.util.Base64.NO_WRAP);
            JSONObject other=db.add(app,"Extra","","total=67890",uri,null);
            require(other.getJSONArray("nodes").length()==1&&db.list().length()==2,"base64");
            db.use(id);require(db.active().optString("id").equals(id),"profile switch");
            db.choose(id,"other","Portland");
            out.putString("SOURCES","PASS metadata, removed node protection, Base64, switch and delete");
            step="validate";
            try(Engine e=new Engine(app)){
                e.open(app,db.load(p),null);
                require(e.get("/configs").getInt("mixed-port")==0,"unsafe configuration");
                for(String k:Engine.KEYS)if(!k.equals("domestic"))e.select(k,"东京");
                e.select("codex","Portland");require(e.selected("google").equals("东京"),"interference");
                JSONObject inspected=e.inspectRoutes();
                require(inspected.getBoolean("mode")&&inspected.getBoolean("rules")&&inspected.getBoolean("selected"),
                    "route inspection failed");
                require(inspected.getInt("ruleCount")==inspected.getInt("expectedRules")&&inspected.getInt("ruleCount")>40,
                    "rule count mismatch");
                require("Portland".equals(inspected.getJSONObject("selections").getString("codex")),"wrong inspected selection");
            }
            out.putString("IMPORT","PASS 2 nodes, refused empty, isolated configuration & selectors");
            if(args!=null&&"denied".equals(args.getString("mode"))){
                require(android.net.VpnService.prepare(app)!=null,"unexpected authorization");
                app.startForegroundService(new Intent(app,Tunnel.class));
                for(int n=0;n<100&&(Tunnel.message.isEmpty()||Tunnel.busy);n++)Thread.sleep(50);
                require(Tunnel.running==null&&!Tunnel.busy&&Tunnel.message.contains("授权"),"permission denial");
                out.putString("DENIED","PASS no service remains after denied authorization");
            }else if(args==null||!Arrays.asList("probe","panel").contains(args.getString("mode"))){
                step="prepare";
                require(android.net.VpnService.prepare(app)==null,"no simulated authorization");
                Intent start=new Intent(app,Tunnel.class);
                step="service";
                app.startForegroundService(start);
                for(int n=0;n<150&&!Tunnel.online()&&Tunnel.message.isEmpty();n++)Thread.sleep(100);
                require(Tunnel.online(),"service "+Tunnel.state+" "+Tunnel.message);
                step="tun";
                Engine e=Tunnel.running;
                require(e.healthy()&&e.selected("other").equals("Portland"),"tun selection");
                JSONObject live=e.inspectRoutes();
                require(live.getBoolean("tun")&&live.getBoolean("rules")&&live.getBoolean("selected"),
                    "live route inspection failed");
                require(id.equals(Tunnel.runningId),"wrong active source");
                try{db.use(other.getString("id"));throw new AssertionError("switched during VPN");}catch(Engine.Problem expected){}
                try{db.remove(id);throw new AssertionError("deleted active source");}catch(Engine.Problem expected){}
                require(id.equals(db.active().getString("id")),"live profile changed");
                step="pending subscription";
                Tunnel.worker.submit(()->{
                    JSONObject pending=db.add(app,"Pending","","",sub.getBytes("UTF-8"),null);
                    String inactive=pending.getString("id");
                    require(id.equals(db.active().getString("id")),"adding replaced active profile");
                    db.preselect(pending,"codex","Portland");
                    require("Portland".equals(db.find(inactive).getJSONObject("chosen").getString("codex")),"missing inactive pick");
                    try{db.preselect(db.active(),"all","Portland");throw new AssertionError("edited live profile");}
                    catch(Engine.Problem expected){}
                    db.remove(inactive);
                    JSONObject current=db.active();
                    JSONObject same=db.add(app,"Sample","","total=1234",sub.getBytes("UTF-8"),current);
                    require(current.getString("blob").equals(same.getString("blob")),"refreshed unchanged source");
                    try{db.switchTo(other.getString("id"));throw new AssertionError("unreachable source enabled");}
                    catch(Engine.Problem expected){}
                    require(e==Tunnel.running&&e.healthy()&&"Portland".equals(e.selected("other"))&&
                            id.equals(Tunnel.runningId)&&id.equals(db.active().getString("id")),"live switch rollback failed");
                    return null;
                }).get(35,TimeUnit.SECONDS);
                out.putString("TUN","PASS with active profile protection");
                step="bulk selection";
                db.route(e,db.active(),"all","Portland",()->{throw new AssertionError("rollback");});
                for(String k:Engine.KEYS)if(!"domestic".equals(k))require("Portland".equals(e.selected(k)),"missing "+k);
                db.route(e,db.active(),"google","东京",()->{throw new AssertionError("rollback");});
                require("Portland".equals(e.selected("codex"))&&"东京".equals(e.selected("google")),"individual selection");
                try{
                    db.route(e,db.active(),"google","Portland",()->{},"Portland");
                    throw new AssertionError("stale automatic switch accepted");
                }catch(Engine.Problem expected){}
                require("东京".equals(e.selected("google")),"stale switch overwrote manual selection");
                deliver(app,service(),new Intent(start).putExtra(Tunnel.TARGET,Tunnel.target(db.active())));
                require(Tunnel.online()&&Tunnel.running==e&&"东京".equals(e.selected("google")),"duplicate start changed session");
                out.putString("PICK","PASS bulk switch and individual live selection");
                String mode=args.getString("mode","");
                if("route".equals(mode)||"dns".equals(mode)){
                    step="traffic";dest.setSoTimeout(20000);
                    Bundle ready=new Bundle();ready.putString("READY","request");sendStatus(1,ready);
                    boolean seen=false;
                    long end=android.os.SystemClock.elapsedRealtime()+30000;
                    while(!seen&&android.os.SystemClock.elapsedRealtime()<end)try(Socket client=dest.accept()){
                        seen=serve(client,"dns".equals(mode)?"fixture.routewatch.invalid":"192.0.2.52");
                    }
                    require(seen,"expected VPN traffic never arrived");
                    Bundle proof=new Bundle();
                    proof.putString("FLOW_SEEN",mode+" reached expected loopback proxy");
                    sendStatus(2,proof);
                    // Give the external client time to receive the body before tearing down the VPN.
                    Thread.sleep(1600);
                    out.putString("FLOW","dns".equals(mode)?"PASS DNS to domain routing to loopback proxy":"PASS VPN to loopback proxy");
                }
                // Simulate a busy worker during disconnect. Both the native child and
                // system VPN descriptor must be releasable without the worker.
                step="stop";
                Field owner=Tunnel.class.getDeclaredField("owner"),descriptor=Tunnel.class.getDeclaredField("tun");
                owner.setAccessible(true);descriptor.setAccessible(true);
                java.io.FileDescriptor rawFd=((android.os.ParcelFileDescriptor)descriptor.get(owner.get(null))).getFileDescriptor();
                require(rawFd.valid()&&Tunnel.ownsDescriptor(e),"VPN descriptor was not active");
                CountDownLatch blocked=new CountDownLatch(1),resume=new CountDownLatch(1);
                Tunnel.worker.execute(()->{
                    blocked.countDown();
                    try{resume.await(30,TimeUnit.SECONDS);}catch(InterruptedException ignored){}
                });
                require(blocked.await(3,TimeUnit.SECONDS),"worker not blocked");
                try{
                    app.startService(new Intent(app,Tunnel.class).setAction(Tunnel.STOP));
                    for(int n=0;n<100&&(e.alive()||Tunnel.running!=null);n++)Thread.sleep(20);
                    require(!e.alive()&&Tunnel.running==null&&!rawFd.valid(),"worker held VPN");
                    out.putString("CANCEL","PASS core stopped while worker blocked");
                    if("vpn".equals(mode)){
                        step="restart while draining";
                        app.startForegroundService(new Intent(start).putExtra(Tunnel.TARGET,Tunnel.target(db.active())));
                        for(int n=0;n<100&&!"正在连接".equals(Tunnel.state);n++)Thread.sleep(30);
                        require("正在连接".equals(Tunnel.state)&&Tunnel.busy,"restart not accepted");
                        Thread.sleep(11500);
                        require(Tunnel.running==null&&Tunnel.busy&&!rawFd.valid(),"overlapping engines");
                    }
                }finally{resume.countDown();}
                if(!"vpn".equals(mode)){
                    for(int n=0;n<100&&(e.alive()||Tunnel.busy);n++)Thread.sleep(100);
                    require(!e.alive()&&!Tunnel.online()&&!Tunnel.busy,"cleanup timeout");
                    step="restart";
                    app.startForegroundService(start);
                }
                for(int n=0;n<180&&!Tunnel.online();n++)Thread.sleep(100);
                require(Tunnel.online()&&Tunnel.running.healthy(),"reconnect");
                if("lifecycle".equals(mode)){
                    try{
                        for(String action:new String[]{"resume","cancel","revoke"}){
                            step="lifecycle "+action;
                            cycle(app,db,other,action);
                        }
                        out.putString("LIFECYCLE","PASS duplicate stop, queued restart, cancel, simulated revoke and late callback");
                    }catch(Throwable failure){
                        Tunnel current=service();
                        if(current!=null)current.onRevoke();
                        throw failure;
                    }
                    step="watchdog";
                }
                Engine dying=Tunnel.running;
                java.io.FileDescriptor lateFd=((android.os.ParcelFileDescriptor)descriptor.get(owner.get(null))).getFileDescriptor();
                CountDownLatch hold=new CountDownLatch(1),go=new CountDownLatch(1);
                Tunnel.worker.execute(()->{hold.countDown();try{go.await(24,TimeUnit.SECONDS);}catch(InterruptedException ignored){}});
                require(hold.await(5,TimeUnit.SECONDS),"worker hold failed");
                try{
                    dying.abort();
                    for(int n=0;n<160&&lateFd.valid();n++)Thread.sleep(100);
                    require(!lateFd.valid()&&Tunnel.running==null,"watchdog blocked on subscriber");
                }finally{go.countDown();}
                for(int n=0;n<150&&(Tunnel.message.isEmpty()||Tunnel.busy);n++)Thread.sleep(100);
                require(!Tunnel.online()&&!Tunnel.message.isEmpty(),"death not detected");
                out.putString("STOP","PASS disconnect, reconnect and crash");
            }
            db.remove(other.getString("id"));db.remove(id);
            step="corrupt-index";
            File recoverable=new File(db.dir,"recoverable.nodes");
            Files.write(recoverable.toPath(),sub.getBytes("UTF-8"));
            File indexFile=new File(db.dir,"index.json");
            if(indexFile.exists())require(indexFile.delete(),"cannot remove fixture index");
            Field singleton=Profiles.class.getDeclaredField("singleton");
            singleton.setAccessible(true);singleton.set(null,null);
            Profiles reopened=Profiles.get(app);
            require(recoverable.exists(),"missing index deleted recoverable blobs");
            require(reopened.list().length()==0,"missing index hidden state");
            require(reopened.catalog.locked,"missing index should lock writes");
            require(reopened.recover(false)==0&&!reopened.catalog.locked,"restore failed");
            singleton.set(null,null);
            require(!Profiles.get(app).catalog.locked&&recoverable.exists(),"second boot lost orphan");
            require(recoverable.delete(),"cannot clean lab fixture");
            out.putString("RECOVERY","PASS missing index, explicit restore, preserved blobs after restart");
            finish(Activity.RESULT_OK,out);
        }catch(Throwable err){
            out.putString("STEP",step);out.putString("ISSUE",err.toString());
            for(int i=0;i<Math.min(4,err.getStackTrace().length);i++)out.putString("AT_"+i,err.getStackTrace()[i].toString());
            finish(Activity.RESULT_CANCELED,out);
        }
    }
}
