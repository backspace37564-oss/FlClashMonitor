package io.routewatch.mobile;

import android.app.*;
import android.content.Intent;
import android.net.VpnService;
import android.os.ParcelFileDescriptor;
import org.json.JSONObject;
import java.util.*;
import java.util.concurrent.*;

public final class Tunnel extends VpnService {
    static final String STOP="io.routewatch.mobile.DISCONNECT";
    static final String PREFS="routewatch";
    static final String AUTO_SWITCH="auto_switch";
    static final ScheduledExecutorService worker=Executors.newSingleThreadScheduledExecutor();
    static volatile String state="未连接",message="";
    static volatile String notice="";
    static volatile Engine running;
    private static volatile Tunnel owner;
    static volatile String runningId="";
    static volatile boolean busy;
    static volatile boolean maintaining;
    static volatile long manualTouchAt;
    static volatile long since;
    private volatile boolean stopping;
    private volatile ParcelFileDescriptor tun;
    private volatile Engine owned;
    private ScheduledFuture<?> watch;
    private int misses;
    private int healthyTicks;
    static boolean online(){Engine e=running;return e!=null&&e.alive();}
    static String explain(Exception e,String fallback){
        return e instanceof Engine.Problem?e.getMessage():fallback;
    }
    private Notification notice(String body){
        String channel="connection";
        NotificationManager manager=getSystemService(NotificationManager.class);
        manager.createNotificationChannel(new NotificationChannel(channel,"VPN 连接",NotificationManager.IMPORTANCE_LOW));
        PendingIntent show=PendingIntent.getActivity(this,1,new Intent(this,MainActivity.class),PendingIntent.FLAG_IMMUTABLE);
        PendingIntent stop=PendingIntent.getService(this,2,new Intent(this,Tunnel.class).setAction(STOP),PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Builder(this,channel).setSmallIcon(android.R.drawable.ic_lock_lock)
                .setContentTitle("节点监控 · 本机 VPN").setContentText(body).setContentIntent(show)
                .setOngoing(true).addAction(new Notification.Action.Builder(null,"断开",stop).build()).build();
    }
    @Override public synchronized int onStartCommand(Intent intent,int flags,int id){
        if(intent==null||STOP.equals(intent.getAction())){
            stop("");return START_NOT_STICKY;
        }
        if(stopping||busy||online())return START_NOT_STICKY;
        if(running!=null){stop("内核已退出，清理完成后请重新连接");return START_NOT_STICKY;}
        busy=true;message="";notice="";state="正在连接";
        try{startForeground(73,notice("正在连接"));}
        catch(Exception ex){stop("请允许前台服务后重试");return START_NOT_STICKY;}
        worker.execute(()->{
            try {
                if(stopping)return;
                Profiles store=Profiles.get(this);
                JSONObject p=store.active();
                if(p==null)throw new Engine.Problem("请先导入订阅");
                if(prepare(this)!=null)throw new Engine.Problem("尚未授权 VPN，请重新连接");
                if(stopping)return;
                // Our own UID (including the native process) must be outside the
                // VPN so outbound proxy sockets cannot loop back into the tunnel.
                tun=new Builder().setSession("节点监控").setMtu(1500)
                        .addAddress("198.18.0.1",30).addRoute("0.0.0.0",0)
                        .addDnsServer("198.18.0.2").addDisallowedApplication(getPackageName()).establish();
                if(tun==null)throw new Engine.Problem("VPN 授权失效，请重试");
                if(stopping){releaseVpn();return;}
                owned=new Engine(this);
                if(stopping)return;
                owned.open(this,store.load(p),tun);
                JSONObject choices=p.getJSONObject("chosen");
                for(String key:Engine.KEYS)if(!"domestic".equals(key)){
                    if(stopping)return;
                    String name=choices.optString(key,owned.names.get(0));
                    if(!owned.names.contains(name))throw new Engine.Problem("原节点已移除，请重新选择");
                    owned.select(key,name);
                }
                if(stopping)return;
                owned.confirmVpn();
                publish(p);
            }catch(Exception e){stop(explain(e,"VPN 启动失败，请核对订阅和系统授权"));}
        });
        return START_NOT_STICKY;
    }

    private synchronized void publish(JSONObject p){
        if(stopping)return;
        startForeground(73,notice(p.optString("name")+" · 已连接"));
        since=android.os.SystemClock.elapsedRealtime();
        manualTouchAt=since;
        runningId=p.optString("id");
        owner=this;
        running=owned;state="已连接";busy=false;
        healthyTicks=0;misses=0;
        watch=worker.scheduleWithFixedDelay(this::checkHealth,2,3,TimeUnit.SECONDS);
    }

    static void switched(Engine session,JSONObject item){
        Tunnel tunnel=owner;
        if(tunnel==null)return;
        synchronized(tunnel){
            if(tunnel.stopping||session!=running||tunnel.owned!=session)return;
            runningId=item.optString("id");
            manualTouchAt=android.os.SystemClock.elapsedRealtime();
            tunnel.healthyTicks=0;
            notice="";
            try{tunnel.startForeground(73,tunnel.notice(item.optString("name")+" · 已连接"));}
            catch(RuntimeException ignored){/* Selection already committed. */}
        }
    }

    private void checkHealth(){
        if(stopping)return;
        boolean healthy=false;
        try{healthy=owned.healthy();}catch(Exception ignored){}
        boolean maintainNow=false;
        synchronized(this){
            if(stopping)return;
            if(healthy){
                misses=0;state="已连接";
                if(++healthyTicks>=20){
                    healthyTicks=0;
                    maintainNow=getSharedPreferences(PREFS,MODE_PRIVATE).getBoolean(AUTO_SWITCH,false);
                }
            }
            else if(!owned.alive()||++misses>=2)stop("内核连接中断，已释放 VPN，请重新连接");
            else state="正在核对";
        }
        if(maintainNow&&!stopping&&online()&&!busy)maintain();
    }

    // Opt-in guard: keep healthy selected nodes untouched and only replace a
    // failed route after confirming a reachable in-pool candidate.
    private void maintain(){
        if(stopping||!online())return;
        if(android.os.SystemClock.elapsedRealtime()-manualTouchAt<120000L)return;
        maintaining=true;
        try{
            Profiles store=Profiles.get(this);
            JSONObject profile=store.active();
            if(profile==null)return;
            Map<String,Integer> tested=new LinkedHashMap<>();
            String changed="";
            for(int i=0;i<Engine.KEYS.length;i++){
                if(stopping||!online()||busy)return;
                String key=Engine.KEYS[i];
                if("domestic".equals(key))continue;
                JSONObject currentProfile=store.active();
                if(currentProfile==null)return;
                String current=owned.selected(key);
                if(!tested.containsKey(current)){
                    try{tested.put(current,owned.delay(current,3200));}
                    catch(Exception failed){tested.put(current,-1);}
                }
                if(tested.get(current)>0)continue;
                Map<String,Integer> candidates=owned.groupDelays(key,3200);
                String best=Engine.bestReplacement(candidates,current);
                if(best==null||best.equals(current))continue;
                store.route(owned,currentProfile,key,best,()->stop("自动切换失败，已断开以保护连接"),current);
                manualTouchAt=android.os.SystemClock.elapsedRealtime();
                changed=Engine.TITLES[i]+" → "+best;
            }
            if(!changed.isEmpty()&&!stopping)notice="节点失联，已自动切换到 "+changed;
        }catch(Exception failure){
            if(!stopping)notice="自动巡检未完成："+explain(failure,"请稍后重试");
        }finally{
            maintaining=false;
        }
    }

    private synchronized void releaseVpn(){
        ParcelFileDescriptor current=tun;
        tun=null;
        if(current!=null)try{current.close();}catch(Exception ignored){}
    }

    private synchronized void stop(String reason){
        if(stopping)return;
        stopping=true;busy=true;owner=null;state="正在断开";running=null;runningId="";
        maintaining=false;notice="";
        if(watch!=null)watch.cancel(false);
        // Drop both copies of the VPN descriptor immediately. Cleanup is
        // serialized with the import and selection worker only afterwards.
        releaseVpn();
        Engine e=owned;
        if(e!=null)e.abort();
        worker.execute(()->{
            try{
                if(owned!=null)owned.close();
            }finally{
                releaseVpn();
                stopForeground(STOP_FOREGROUND_REMOVE);
                running=null;runningId="";
                state=reason.isEmpty()?"未连接":"连接中断";message=reason;
                stopSelf();busy=false;
            }
        });
    }
    @Override public void onRevoke(){stop("系统已收回 VPN 权限");}
    @Override public void onDestroy(){stop("");super.onDestroy();}
}
