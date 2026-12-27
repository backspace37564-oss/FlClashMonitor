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
    private static ScheduledExecutorService serial(String name,boolean expire){
        ScheduledThreadPoolExecutor executor=new ScheduledThreadPoolExecutor(1,r->new Thread(r,name));
        executor.setRemoveOnCancelPolicy(true);
        executor.setKeepAliveTime(20,TimeUnit.SECONDS);
        executor.allowCoreThreadTimeOut(expire);
        return executor;
    }
    // Linux PDEATHSIG follows the thread that spawned the relay, even after exec.
    static final ScheduledExecutorService worker=serial("vpn-worker",false);
    // Session liveness and stop must never queue behind a subscription download.
    private static final ScheduledExecutorService watchdog=serial("vpn-watchdog",true);
    // Accessed only on worker. A replacement Service must also wait for the old child.
    private static Engine retiring;
    private volatile Object attempt;
    private static final java.util.concurrent.atomic.AtomicLong policyEpoch=new java.util.concurrent.atomic.AtomicLong();
    static final String INTERVAL="guard_interval";
    static int interval(android.content.SharedPreferences prefs){
        int seconds=prefs.getInt(INTERVAL,60);
        return seconds==30||seconds==120||seconds==300?seconds:60;
    }
    static String holdKey(JSONObject p,String key){return "hold."+p.optString("id")+"."+key;}
    static boolean automatic(android.content.SharedPreferences prefs,JSONObject p,String key){
        return p!=null&&!p.optString("id").isEmpty()&&!"domestic".equals(key)
            &&Arrays.asList(Engine.KEYS).contains(key)&&prefs.getBoolean(AUTO_SWITCH,false)
            &&!prefs.getBoolean(holdKey(p,key),false)&&!RoutePolicy.cleared(prefs,p,key);
    }
    static void policyChanged(){policyEpoch.incrementAndGet();notice="";}
    static void manualChoice(){
        manualTouchAt=android.os.SystemClock.elapsedRealtime();
        policyChanged();
    }
    static boolean ownsDescriptor(Engine engine){
        Tunnel current=owner;
        ParcelFileDescriptor file=current==null?null:current.tun;
        if(engine==null||current==null||current.stopping||engine!=running||engine!=current.owned||file==null)return false;
        try{return file.getFileDescriptor().valid();}
        catch(RuntimeException closed){return false;}
    }
    static void rollbackFailed(Engine session){
        Tunnel current=owner;
        if(current!=null&&current.owned==session&&session==running)
            current.stop("线路回退未完成，已释放 VPN。请重新核对订阅后连接");
        else session.abortSafely();
    }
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
    static boolean isStopping(){
        Tunnel current=owner;
        return current!=null&&current.stopping;
    }
    private volatile ParcelFileDescriptor tun;
    private volatile Engine owned;
    private ScheduledFuture<?> watch;
    private int misses;
    private volatile long lastMaintenance;
    private volatile boolean maintenanceQueued;
    static boolean online(){Engine e=running;return e!=null&&e.alive()&&ownsDescriptor(e);}
    static String explain(Exception e,String fallback){
        return e instanceof Engine.Problem?e.getMessage():fallback;
    }
    static final String CHANNEL="connection", TARGET="expectedSource";
    static String target(JSONObject p){
        if(p==null||p.optString("id").isEmpty()||p.optString("blob").isEmpty())return "";
        return p.optString("id")+"/"+p.optString("blob");
    }
    static boolean matches(String requested,JSONObject p){
        return requested!=null&&!requested.isEmpty()&&requested.equals(target(p));
    }
    private static final String STOP_TOKEN="stopSession";
    private String stopToken;
    private PendingIntent disconnect;
    private Notification foreground;
    private int latestId;
    private Intent restart;
    private boolean destroyed,superseded;
    private String startingTarget,stopReason;
    private void trace(String event){
        android.util.Log.i("RouteWatchVPN","svc="+System.identityHashCode(this)+" id="+latestId+" "+event);
    }
    private Notification notice(String body){
        String channel=CHANNEL;
        NotificationManager manager=getSystemService(NotificationManager.class);
        manager.createNotificationChannel(new NotificationChannel(channel,"VPN 连接",NotificationManager.IMPORTANCE_LOW));
        PendingIntent show=PendingIntent.getActivity(this,1,new Intent(this,MainActivity.class),PendingIntent.FLAG_IMMUTABLE);
        if(disconnect==null){
            stopToken=UUID.randomUUID().toString();
            Intent action=new Intent(this,Tunnel.class).setAction(STOP).putExtra(STOP_TOKEN,stopToken);
            disconnect=PendingIntent.getService(this,2,action,PendingIntent.FLAG_CANCEL_CURRENT|PendingIntent.FLAG_IMMUTABLE);
        }
        PendingIntent stop=disconnect;
        return foreground=new Notification.Builder(this,channel).setSmallIcon(android.R.drawable.ic_lock_lock)
                .setContentTitle("节点监控 · 本机 VPN").setContentText(body).setContentIntent(show)
                .setOngoing(true).addAction(new Notification.Action.Builder(null,"断开",stop).build()).build();
    }
    @Override public int onStartCommand(Intent intent,int flags,int id){
        // Serialize ownership transfers as well as commands on one service.
        // A late onDestroy from the old instance cannot drain the new session.
        synchronized(Tunnel.class){
            synchronized(this){return accept(intent,id);}
        }
    }
    private int accept(Intent intent,int id){
        if(destroyed||superseded)return START_NOT_STICKY;
        latestId=id;
        trace("start stopping="+stopping+" busy="+busy+" mine="+(owner==this));
        if(intent==null||STOP.equals(intent.getAction())){
            boolean stale=intent!=null&&intent.hasExtra(STOP_TOKEN)
                &&(stopToken==null||!stopToken.equals(intent.getStringExtra(STOP_TOKEN)));
            if(owner!=this)stopSelfResult(id);
            else if(!stale)cancel("");
            return START_NOT_STICKY;
        }
        Tunnel old=owner;
        if(old!=null&&old!=this){
            synchronized(old){
                old.superseded=true;
                old.cancel("");
                // Its drain is now ahead of our begin on the serial worker.
                owner=this;
            }
        }
        boolean mine=old==this;
        if(mine&&running!=null&&!online())stop("内核已退出");
        boolean duplicate=mine&&!stopping;
        if(mine&&running==null&&(!stopping||restart!=null)){
            String pending=stopping?restart.getStringExtra(TARGET):startingTarget;
            String requested=intent.getStringExtra(TARGET);
            // A late or untargeted duplicate cannot replace a pending connection.
            boolean replace=requested!=null&&!requested.equals(pending)
                &&matches(requested,Profiles.cachedActive());
            duplicate=!replace;
            if(replace&&!stopping)stop("已收到新的连接请求");
        }
        owner=this;
        try{
            startForeground(73,duplicate&&foreground!=null?foreground:notice("正在连接"));
        }catch(RuntimeException failure){
            trace("foreground failed "+failure.getClass().getSimpleName());
            cancel("无法进入前台，请重新连接");
            stopSelfResult(id);
            return START_NOT_STICKY;
        }
        trace("foreground ok queued="+stopping+" duplicate="+duplicate);
        if(duplicate)return START_NOT_STICKY;
        busy=true;message="";notice="";state="正在连接";
        if(stopping)restart=new Intent(intent);
        else begin(intent);
        return START_NOT_STICKY;
    }

    private void begin(Intent intent){
        startingTarget=intent.getStringExtra(TARGET);
        Object ticket=new Object();
        attempt=ticket;
        trace("begin");
        worker.execute(()->startWhenReady(intent,ticket));
    }
    private void startWhenReady(Intent intent,Object ticket){
        if(owner!=this||stopping||attempt!=ticket)return;
        if(retiring!=null&&!retiring.exited()){
            worker.schedule(()->startWhenReady(intent,ticket),150,TimeUnit.MILLISECONDS);
            return;
        }
        retiring=null;
        try {
            Profiles store=Profiles.get(this);
            JSONObject p=store.active();
            if(p==null)throw new Engine.Problem("请先导入订阅");
            if(store.catalog.locked)throw new Engine.Problem("请先恢复订阅目录");
            if(intent.hasExtra(TARGET)&&!matches(intent.getStringExtra(TARGET),p))
                throw new Engine.Problem("授权期间订阅已变化，请核对后重新连接");
            if(store.invalidPicks(p)>0)throw new Engine.Problem("订阅选点不完整，请先在自查中修复");
            if(prepare(this)!=null)throw new Engine.Problem("尚未授权 VPN，请重新连接");
            if(stopping||owner!=this||attempt!=ticket)return;
            // Our own UID (including the native process) must be outside the
            // VPN so outbound proxy sockets cannot loop back into the tunnel.
            tun=new Builder().setSession("节点监控").setMtu(1500)
                    .addAddress("198.18.0.1",30).addRoute("0.0.0.0",0)
                    .addDnsServer("198.18.0.2").addDisallowedApplication(getPackageName()).establish();
            if(tun==null)throw new Engine.Problem("VPN 授权失效，请重试");
            if(stopping||owner!=this||attempt!=ticket){releaseVpn();return;}
            owned=new Engine(this);
            if(stopping)return;
            byte[] nodes=store.load(p);
            try{
                if(stopping||owner!=this||attempt!=ticket)return;
                owned.open(this,nodes,tun);
            }finally{Arrays.fill(nodes,(byte)0);}
            org.json.JSONArray expected=p.getJSONArray("nodes");
            if(expected.length()!=owned.names.size())throw new Engine.Problem("节点数量与订阅不一致，请更新订阅");
            Set<String> remaining=new HashSet<>(owned.names);
            for(int n=0;n<expected.length();n++){
                if(!remaining.remove(expected.getString(n)))
                    throw new Engine.Problem("节点与订阅记录不一致，请核对文件后重试");
            }
            JSONObject choices=p.getJSONObject("chosen");
            for(String key:Engine.KEYS)if(!"domestic".equals(key)){
                if(stopping)return;
                String name=choices.getString(key);
                if(!owned.names.contains(name))throw new Engine.Problem("原节点已移除，请重新选择");
                owned.select(key,name);
            }
            if(stopping)return;
            owned.confirmVpn();
            publish(p);
        }catch(Exception e){stop(explain(e,"VPN 启动失败，请核对订阅和系统授权"));}
    }

    private synchronized void publish(JSONObject p){
        if(stopping||owner!=this)return;
        if(p!=Profiles.cachedActive()){stop("启动期间订阅已变化，请重新连接");return;}
        if(!owned.alive()){stop("内核已退出");return;}
        startForeground(73,notice(p.optString("name")+" · 已连接"));
        since=android.os.SystemClock.elapsedRealtime();
        manualTouchAt=since;
        runningId=p.optString("id");
        owner=this;
        running=owned;state="已连接";busy=false;
        lastMaintenance=since;misses=0;
        final Engine session=owned;
        watch=watchdog.scheduleWithFixedDelay(()->checkHealth(session),2,3,TimeUnit.SECONDS);
    }

    static void switched(Engine session,JSONObject item){
        Tunnel tunnel=owner;
        if(tunnel==null)return;
        synchronized(tunnel){
            if(tunnel.stopping||session!=running||tunnel.owned!=session)return;
            runningId=item.optString("id");
            manualChoice();
            tunnel.lastMaintenance=manualTouchAt;
            try{tunnel.startForeground(73,tunnel.notice(item.optString("name")+" · 已连接"));}
            catch(RuntimeException ignored){/* Selection already committed. */}
        }
    }

    private void checkHealth(Engine session){
        if(stopping||owner!=this||session!=running)return;
        boolean healthy=false;
        try{healthy=ownsDescriptor(session)&&session.healthy();}catch(Exception ignored){}
        synchronized(this){
            if(stopping||owner!=this||session!=running||session!=owned)return;
            if(!healthy){
                if(!session.alive()||!ownsDescriptor(session)||++misses>=2)
                    stop("内核连接中断，已释放 VPN，请重新连接");
                else state="正在核对";
                return;
            }
            misses=0;state="已连接";
            try{queueMaintenance(session);}
            catch(RuntimeException failure){
                // An invalid preference must not cancel the periodic health task.
                Engine.cleanupLog("maintenance policy",failure);
            }
        }
    }
    private void queueMaintenance(Engine session){
        android.content.SharedPreferences prefs=getSharedPreferences(PREFS,MODE_PRIVATE);
        long now=android.os.SystemClock.elapsedRealtime();
        if(maintenanceQueued||busy||!prefs.getBoolean(AUTO_SWITCH,false)
                ||now-lastMaintenance<1000L*interval(prefs)||now-manualTouchAt<120000L)return;
        lastMaintenance=now;
        maintenanceQueued=true;
        final long epoch=policyEpoch.get();
        worker.execute(()->{
            try{maintain(session,epoch,prefs);}
            finally{maintenanceQueued=false;}
        });
    }
    private boolean allowed(Engine e,long epoch,android.content.SharedPreferences prefs){
        return !stopping&&!busy&&running==e&&online()&&policyEpoch.get()==epoch
            &&prefs.getBoolean(AUTO_SWITCH,false)&&"已连接".equals(state);
    }

    // Only an explicit timeout/failed measurement counts. A controller failure,
    // rate limit or cancellation must never authorize a change of route.
    private static int probe(Engine e,String node)throws Exception{
        try{return e.delay(node,3200);}
        catch(Engine.ResponseProblem response){
            if(!response.possibleProbeFailure())throw response;
            return 0;
        }
    }
    private static final int PARALLEL=8;
    // One sweep may cover five different policies. Reuse measurements, never
    // a verdict: one 1800 ms response is healthy in stable mode, over threshold
    // in another slot. Do not issue an all-provider probe for a restricted pool.
    private static final class Sweep implements AutoCloseable {
        final Engine engine;
        final java.util.function.BooleanSupplier current;
        final Map<String,Integer> first=new HashMap<>(),second=new HashMap<>(),delays=new HashMap<>();
        private boolean complete;
        private ExecutorService probes;
        private long deadline;
        Sweep(Engine engine,java.util.function.BooleanSupplier current){
            this.engine=engine;this.current=current;
        }
        private void check(){
            if(!current.getAsBoolean())throw new CancellationException();
        }
        String choose(String key,String node,RoutePolicy policy)throws Exception{
            check();
            if(!first.containsKey(node))first.put(node,probe(engine,node));
            int a=first.get(node),b=a;
            if(a<0)return null;
            if(!policy.healthy(a)){
                if(!second.containsKey(node)){
                    check();
                    if(!engine.healthy())return null;
                    check();
                    second.put(node,probe(engine,node));
                }
                b=second.get(node);
            }
            if(!policy.needsCandidates(node,a,b))return null;
            check();
            if(!complete&&engine.names.stream().allMatch(policy::eligible)){
                delays.clear();
                delays.putAll(engine.groupDelays(key,3200));
                complete=true;
            }
            if(!complete){
                if(RoutePolicy.STABLE.equals(policy.mode)){
                    String known=policy.replacement(delays,node,a,b);
                    if(known!=null&&RoutePolicy.region(node).equals(RoutePolicy.region(known)))return known;
                    measure(policy,node,true);
                    String local=policy.replacement(delays,node,a,b);
                    if(local!=null&&RoutePolicy.region(node).equals(RoutePolicy.region(local)))return local;
                }
                measure(policy,node,false);
            }
            return policy.replacement(delays,node,a,b);
        }
        private void measure(RoutePolicy policy,String node,boolean localOnly)throws Exception{
            String region=RoutePolicy.region(node);
            List<String> batch=new ArrayList<>(PARALLEL);
            for(String name:engine.names){
                if(node.equals(name)||delays.containsKey(name)||!policy.eligible(name)
                        ||localOnly&&!region.equals(RoutePolicy.region(name)))continue;
                batch.add(name);
                if(batch.size()==PARALLEL){
                    // Stable IP needs one reachable peer. Do not hold a known
                    // good same-region switch behind thousands of slower peers.
                    if(measureBatch(batch)&&RoutePolicy.STABLE.equals(policy.mode))return;
                    batch.clear();
                }
            }
            if(!batch.isEmpty())measureBatch(batch);
        }
        private boolean measureBatch(List<String> batch)throws Exception{
            check();
            if(probes==null){
                probes=Executors.newFixedThreadPool(PARALLEL,r->new Thread(r,"vpn-probe"));
                deadline=System.nanoTime()+TimeUnit.SECONDS.toNanos(12);
            }
            // If the sweep times out, don't infer that the untested local
            // candidates failed. Leave the previous selector intact.
            List<Future<Integer>> pending=new ArrayList<>();
            for(String name:batch)pending.add(probes.submit(()->{check();return probe(engine,name);}));
            boolean reachable=false;
            for(int i=0;i<batch.size();i++){
                int ms=awaitProbe(pending.get(i));
                if(ms<0)throw new Engine.Problem("候选节点测速未确认");
                delays.put(batch.get(i),ms);
                reachable|=ms>0;
            }
            return reachable;
        }
        private int awaitProbe(Future<Integer> task)throws Exception{
            for(;;){
                check();
                long left=deadline-System.nanoTime();
                if(left<=0)throw new TimeoutException();
                try{return task.get(Math.min(left,TimeUnit.MILLISECONDS.toNanos(100)),TimeUnit.NANOSECONDS);}
                catch(TimeoutException pending){/* Check stop and policy changes between polls. */}
            }
        }
        @Override public void close(){if(probes!=null)probes.shutdownNow();}
    }
    private void maintain(Engine e,long epoch,android.content.SharedPreferences prefs){
        if(!allowed(e,epoch,prefs)||android.os.SystemClock.elapsedRealtime()-manualTouchAt<120000L)return;
        maintaining=true;
        try(Sweep sweep=new Sweep(e,()->allowed(e,epoch,prefs))){
            Profiles store=Profiles.get(this);
            List<String> changed=new ArrayList<>();
            for(int i=0;i<Engine.KEYS.length;i++){
                if(!allowed(e,epoch,prefs))return;
                String key=Engine.KEYS[i];
                JSONObject p=store.active();
                if(!automatic(prefs,p,key))continue;
                RoutePolicy policy=RoutePolicy.read(prefs,p,key);
                if(policy.regions.isEmpty())continue;
                String current=e.selected(key);
                if(!current.equals(p.getJSONObject("chosen").optString(key)))continue;
                String best=sweep.choose(key,current,policy);
                if(best==null||best.equals(current)||!allowed(e,epoch,prefs)||!e.healthy())continue;
                store.route(e,p,key,best,()->rollbackFailed(e),current,
                    ()->allowed(e,epoch,prefs)&&automatic(prefs,p,key));
                manualTouchAt=android.os.SystemClock.elapsedRealtime();
                changed.add(Engine.TITLES[i]+" → "+best);
            }
            if(!changed.isEmpty()&&allowed(e,epoch,prefs))notice="已自动切换  "+String.join("、",changed);
        }catch(Exception failure){
            if(allowed(e,epoch,prefs))notice="本次巡检未完成，"+explain(failure,"请稍后重试");
        }finally{maintaining=false;}
    }

    private synchronized void releaseVpn(){
        ParcelFileDescriptor current=tun;
        tun=null;
        if(current!=null)try{current.close();}catch(Exception failure){Engine.cleanupLog("TUN close",failure);}
    }

    private void dropForeground(){
        if(disconnect!=null){
            try{disconnect.cancel();}catch(RuntimeException ignored){}
        }
        disconnect=null;stopToken=null;foreground=null;
        try{stopForeground(STOP_FOREGROUND_REMOVE);}catch(RuntimeException ignored){}
    }
    // Only a later explicit stop, revocation or destruction cancels a queued restart.
    private synchronized void cancel(String reason){
        if(owner!=this)return;
        restart=null;
        if(stopping){
            if(!reason.isEmpty())stopReason=reason;
            state="正在断开";
            dropForeground();
        }else stop(reason);
    }
    private synchronized void stop(String reason){
        if(stopping||owner!=this)return;
        stopReason=reason;
        attempt=null;
        stopping=true;busy=true;state="正在断开";running=null;runningId="";
        ProfileIO.stopped();
        maintaining=false;policyChanged();
        if(watch!=null)watch.cancel(false);
        // Release the interface before stopping the native child. No input
        // reader, HTTP disconnect or provider close runs on this worker.
        releaseVpn();
        Engine e=owned;
        if(e!=null)e.abortSafely();
        dropForeground();
        worker.execute(this::drain);
    }
    private void drain(){
        try{
            if(owned!=null){
                retiring=owned;
                owned.close();
            }
        }finally{
            releaseVpn();
            awaitExit();
        }
    }
    private void awaitExit(){
        if(owned!=null&&!owned.exited())worker.schedule(this::awaitExit,1,TimeUnit.SECONDS);
        else{
            if(retiring==owned)retiring=null;
            new android.os.Handler(getMainLooper()).post(this::finishStop);
        }
    }
    private synchronized void finishStop(){
        trace("cleanup pending="+(restart!=null)+" mine="+(owner==this));
        owned=null;watch=null;maintenanceQueued=false;
        if(owner!=this)return;
        stopping=false;
        Intent next=restart;restart=null;
        if(!destroyed&&next!=null){
            begin(next);
            return;
        }
        owner=null;
        state=stopReason.isEmpty()?"未连接":"连接中断";message=stopReason;
        if(!destroyed)trace("stopSelfResult="+stopSelfResult(latestId));
        busy=false;
    }
    @Override public void onRevoke(){cancel("系统已收回 VPN 权限");}
    @Override public synchronized void onDestroy(){
        destroyed=true;
        cancel("");
        super.onDestroy();
    }
}
