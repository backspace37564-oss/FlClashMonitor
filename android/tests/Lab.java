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
    public void onStart(){
        Bundle out=new Bundle();
        String step="start";
        Context app=getTargetContext();
        try(ServerSocket dest=new ServerSocket(0,5,InetAddress.getByName("127.0.0.1"))){
            Profiles db=Profiles.get(app);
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
            step="import";
            while(db.active()!=null)db.remove(db.active().getString("id"));
            String sub="mixed-port: 8081\nexternal-controller: 0.0.0.0:9999\nrules: [MATCH,REJECT]\nproxies:\n  - {name: 东京, type: http, server: 127.0.0.1, port: 1}\n  - {name: Portland, type: http, server: 127.0.0.1, port: "+dest.getLocalPort()+"}\n";
            JSONObject p=db.add(app,"Sample","","expire=1876543210; total=12345",sub.getBytes("UTF-8"),null);
            require(p.getJSONArray("nodes").length()==2,"count");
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
            }else if(args==null||!"probe".equals(args.getString("mode"))){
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
                out.putString("PICK","PASS bulk switch and individual live selection");
                String mode=args.getString("mode","");
                if("route".equals(mode)||"dns".equals(mode)){
                    step="traffic";dest.setSoTimeout(20000);
                    Bundle ready=new Bundle();ready.putString("READY","request");sendStatus(1,ready);
                    boolean seen=false;
                    while(!seen)try(Socket client=dest.accept()){
                        client.setSoTimeout(3000);
                        String line=new BufferedReader(new InputStreamReader(client.getInputStream())).readLine();
                        seen=line!=null&&line.contains("dns".equals(mode)?"fixture.routewatch.invalid":"192.0.2.52");
                        client.getOutputStream().write("HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n".getBytes());
                    }
                    out.putString("FLOW","dns".equals(mode)?"PASS DNS to domain routing to loopback proxy":"PASS VPN to loopback proxy");
                }
                // Simulate a busy worker during disconnect. Both the native child and
                // system VPN descriptor must be releasable without the worker.
                step="stop";
                CountDownLatch blocked=new CountDownLatch(1),resume=new CountDownLatch(1);
                Tunnel.worker.execute(()->{
                    blocked.countDown();
                    try{resume.await(8,TimeUnit.SECONDS);}catch(InterruptedException ignored){}
                });
                require(blocked.await(3,TimeUnit.SECONDS),"worker not blocked");
                try{
                    app.startService(new Intent(app,Tunnel.class).setAction(Tunnel.STOP));
                    for(int n=0;n<100&&(e.alive()||Tunnel.running!=null);n++)Thread.sleep(20);
                    require(!e.alive()&&Tunnel.running==null,"worker held VPN");
                    out.putString("CANCEL","PASS core stopped while worker blocked");
                }finally{resume.countDown();}
                for(int n=0;n<80&&(e.alive()||Tunnel.busy);n++)Thread.sleep(100);
                require(!e.alive()&&!Tunnel.online(),"remaining core");
                step="restart";
                app.startForegroundService(start);
                for(int n=0;n<100&&!Tunnel.online();n++)Thread.sleep(100);
                require(Tunnel.online()&&Tunnel.running.healthy(),"reconnect");
                Tunnel.running.close();
                for(int n=0;n<100&&(Tunnel.message.isEmpty()||Tunnel.busy);n++)Thread.sleep(100);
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
            recoverable.delete();
            out.putString("RECOVERY","PASS missing index keeps recoverable blobs");
            finish(Activity.RESULT_OK,out);
        }catch(Throwable err){
            out.putString("STEP",step);out.putString("ISSUE",err.toString());
            for(int i=0;i<Math.min(4,err.getStackTrace().length);i++)out.putString("AT_"+i,err.getStackTrace()[i].toString());
            finish(Activity.RESULT_CANCELED,out);
        }
    }
}
