package io.routewatch.mobile;
import android.app.*;
import android.content.*;
import android.os.Bundle;
import java.net.*;
import java.io.*;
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
            step="import";
            while(db.active()!=null)db.remove(db.active().getString("id"));
            String sub="mixed-port: 8081\nexternal-controller: 0.0.0.0:9999\nrules: [MATCH,REJECT]\nproxies:\n  - {name: 东京, type: http, server: 127.0.0.1, port: 1}\n  - {name: Portland, type: http, server: 127.0.0.1, port: "+dest.getLocalPort()+"}\n";
            JSONObject p=db.add(app,"Sample","","expire=1876543210; total=12345",sub.getBytes("UTF-8"),null);
            require(p.getJSONArray("nodes").length()==2,"count");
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
                require(id.equals(Tunnel.runningId),"wrong active source");
                try{db.use(other.getString("id"));throw new AssertionError("switched during VPN");}catch(Engine.Problem expected){}
                try{db.remove(id);throw new AssertionError("deleted active source");}catch(Engine.Problem expected){}
                require(id.equals(db.active().getString("id")),"live profile changed");
                out.putString("TUN","PASS with active profile protection");
                step="bulk selection";
                db.route(e,db.active(),"all","Portland",()->{throw new AssertionError("rollback");});
                for(String k:Engine.KEYS)if(!"domestic".equals(k))require("Portland".equals(e.selected(k)),"missing "+k);
                db.route(e,db.active(),"google","东京",()->{throw new AssertionError("rollback");});
                require("Portland".equals(e.selected("codex"))&&"东京".equals(e.selected("google")),"individual selection");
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
            db.remove(other.getString("id"));db.remove(id);finish(Activity.RESULT_OK,out);
        }catch(Throwable err){
            out.putString("STEP",step);out.putString("ISSUE",err.toString());
            for(int i=0;i<Math.min(4,err.getStackTrace().length);i++)out.putString("AT_"+i,err.getStackTrace()[i].toString());
            finish(Activity.RESULT_CANCELED,out);
        }
    }
}
