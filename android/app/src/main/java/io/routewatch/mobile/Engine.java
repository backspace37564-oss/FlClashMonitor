package io.routewatch.mobile;

import android.content.Context;
import android.net.LocalServerSocket;
import android.net.LocalSocket;
import android.os.ParcelFileDescriptor;
import org.json.JSONArray;
import org.json.JSONObject;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.nio.file.attribute.BasicFileAttributes;
import java.util.*;
import java.util.concurrent.*;

final class Engine implements Closeable {
    static final String[] KEYS={"google","codex","claude","muse","domestic","other"};
    static final String[] TITLES={"Google · 反重力","ChatGPT · Codex","Claude","Muse · Meta","国产模型","其他流量"};
    private static final String PROBE="https://www.gstatic.com/generate_204";
    static final int MAX_NODES=3500;
    private static final java.util.regex.Pattern INFO_NODE=java.util.regex.Pattern.compile(
        "剩余流量|过期时间|到期时间|距离下次|重置时间|套餐到期|官网地址|订阅到期");
    static class Problem extends IOException {
        private static final long serialVersionUID=1L;
        Problem(String message) { super(message); }
    }
    static final class ResponseProblem extends Problem {
        private static final long serialVersionUID=1L;
        final int status,retry;
        ResponseProblem(int code,int wait){
            super("本机内核响应 "+code+"，请稍后重试");
            status=code;
            retry=wait>0?Math.min(3600,wait):code==429?60:0;
        }
        boolean possibleProbeFailure(){return retry==0&&(status==503||status==504||status==408);}
    }
    private final File home;
    private final String secret=UUID.randomUUID().toString();
    private String endpoint;
    private volatile Process process;
    private volatile boolean cancelled;
    private volatile long startingUntil;
    private int ruleTotal;
    private int budget(int requested) throws Problem {
        if(cancelled)throw new Problem("连接已取消");
        long limit=startingUntil;
        if(limit==0)return requested;
        long left=limit-android.os.SystemClock.elapsedRealtime();
        if(left<=0)throw new Problem("内核启动超时，请重新连接");
        return (int)Math.min(requested,left);
    }
    private JSONObject groups;
    volatile List<String> names=Collections.emptyList();
    // Publish order and membership together, including during a live bank switch.
    private static final class Nodes extends AbstractList<String> implements RandomAccess {
        private final List<String> ordered;
        private final Set<String> members;
        Nodes(Collection<String> source){
            ordered=new ArrayList<>(source);
            members=new HashSet<>(ordered);
        }
        @Override public String get(int index){return ordered.get(index);}
        @Override public int size(){return ordered.size();}
        @Override public boolean contains(Object value){return members.contains(value);}
    }
    private LiveNodes live;
    Engine(Context ctx) throws Exception {
        home=Files.createTempDirectory(ctx.getCacheDir().toPath(),"core-").toFile();
    }
    static JSONObject obj(Object... kv) throws Exception {
        JSONObject o=new JSONObject();
        for(int i=0;i<kv.length;i+=2)o.put((String)kv[i],kv[i+1]);
        return o;
    }
    static String text(InputStream in,int limit) throws IOException {
        return new String(bytes(in,limit), StandardCharsets.UTF_8);
    }
    static byte[] bytes(InputStream in,int limit) throws IOException {
        return bytes(in,limit,null);
    }
    static byte[] bytes(InputStream in,int limit,ProfileIO.Input input) throws IOException {
        return bytes(in,limit,input,null,0);
    }
    private static byte[] bytes(InputStream in,int limit,ProfileIO.Input input,Engine controller,long deadline)throws IOException{
        try (InputStream s=in; ByteArrayOutputStream sink=new ByteArrayOutputStream()) {
            byte[] buf=new byte[16384];
            int n;
            while((n=s.read(buf))!=-1){
                if(input!=null)input.check();
                if(controller!=null)controller.checkResponse(deadline);
                if(n>limit-sink.size())throw new Problem("文件太大，请选用小于 8 MB 的节点订阅");
                sink.write(buf,0,n);
            }
            return sink.toByteArray();
        }
    }
    private void checkResponse(long deadline)throws Problem{
        budget(1);
        if(android.os.SystemClock.elapsedRealtime()>=deadline)throw new Problem("本机内核响应超时");
    }
    JSONObject api(String path,String method,JSONObject payload,int timeout) throws Exception {
        long deadline=android.os.SystemClock.elapsedRealtime()+budget(timeout)+900L;
        HttpURLConnection c=(HttpURLConnection)new URL(endpoint+path).openConnection(Proxy.NO_PROXY);
        try {
            c.setConnectTimeout(budget(900)); c.setReadTimeout(budget(timeout));
            c.setInstanceFollowRedirects(false); c.setUseCaches(false);
            c.setRequestProperty("Authorization","Bearer "+secret);
            c.setRequestMethod(method);
            if(payload!=null) {
                c.setDoOutput(true); c.setRequestProperty("Content-Type","application/json");
                try(OutputStream out=c.getOutputStream()){out.write(payload.toString().getBytes("UTF-8"));}
            }
            int code=c.getResponseCode();
            checkResponse(deadline);
            if(code<200 || code>=300){
                int retry=c.getHeaderFieldInt("Retry-After",0);
                if(retry<=0&&c.getHeaderField("Retry-After")!=null){
                    long date=c.getHeaderFieldDate("Retry-After",0);
                    retry=(int)Math.min(3600,Math.max(1,(date-System.currentTimeMillis()+999)/1000));
                }
                throw new ResponseProblem(code,retry);
            }
            if(code==204)return new JSONObject();
            String data=new String(bytes(c.getInputStream(),16*1024*1024,null,this,deadline),StandardCharsets.UTF_8);
            JSONObject result=data.isEmpty()?new JSONObject():new JSONObject(data);
            checkResponse(deadline);
            return result;
        } finally { c.disconnect(); }
    }
    JSONObject get(String path) throws Exception {return api(path,"GET",null,2500);}

    // Serialize process publication with close(). abort() remains lock-free so
    // revoke can stop an in-flight launch even while a controller read blocks.
    synchronized void open(Context ctx,byte[] nodes,ParcelFileDescriptor vpn)throws Exception{
        if(process!=null)throw new Problem("内核已经启动");
        boolean ready=false;
        byte[] clean=null;
        try{
            budget(1);
            clean=Subscription.sanitize(nodes);
            start(ctx,clean,vpn);
            ready=true;
        }finally{
            if(clean!=null)Arrays.fill(clean,(byte)0);
            if(!ready)close();
        }
    }
    private void start(Context ctx, byte[] nodes, ParcelFileDescriptor vpn) throws Exception {
        budget(1);
        startingUntil=android.os.SystemClock.elapsedRealtime()+12000;
        String bind="127.0.0.1";
        try (ServerSocket s=new ServerSocket(0,1,InetAddress.getByName(bind))) {bind+=":"+s.getLocalPort();}
        endpoint="http://"+bind;
        JSONObject routes=new JSONObject(text(ctx.getAssets().open("routes.json"),1024*512));
        groups=routes.getJSONObject("groups");
        JSONArray configuredRules=routes.getJSONArray("rules");
        ruleTotal=configuredRules.length();
        JSONArray selectors=new JSONArray();
        for(String key:KEYS)if(!key.equals("domestic"))
            selectors.put(obj("name",groups.getString(key),"type","select","proxies",new JSONArray().put("REJECT"),"use",new JSONArray().put("nodes")));
        JSONObject provider=obj("type","file","path","./nodes.yaml",
                "exclude-type","direct|reject|reject-drop|pass|dns|compatible","health-check",obj("enable",false));
        JSONObject cfg=obj("mode","rule","ipv6",false,"allow-lan",false,"mixed-port",0,
            "external-controller",bind,"secret",secret,"find-process-mode","off","log-level","error",
            "profile",obj("store-selected",false),"proxy-providers",obj("nodes",provider),
            "proxy-groups",selectors,"rules",configuredRules);
        live=new LiveNodes(this::api,home,groups,KEYS,PROBE);
        live.prepare(cfg,selectors);
        if(vpn!=null){
            JSONArray dns=new JSONArray().put("223.5.5.5").put("119.29.29.29");
            cfg.put("dns",obj("enable",true,"ipv6",false,"enhanced-mode","fake-ip",
                "fake-ip-range","198.18.0.1/16","nameserver",dns,"default-nameserver",dns));
            cfg.put("tun",obj("enable",true,"auto-route",false,"auto-detect-interface",false,
                "stack","gvisor","mtu",1500,"file-descriptor",100,"dns-hijack",
                new JSONArray().put("any:53").put("tcp://any:53")));
        }
        Files.write(new File(home,"nodes.yaml").toPath(),nodes);
        Files.write(new File(home,"config.yaml").toPath(),configBytes(cfg));
        launch(ctx,vpn);
        for(int i=0;i<90;i++){
            budget(1);
            if(!alive())throw new Problem("内核启动失败，请检查设备支持和订阅格式");
            try {
                JSONObject all=get("/proxies").getJSONObject("proxies");
                JSONArray list=all.getJSONObject(groups.getString("other")).getJSONArray("all");
                LinkedHashSet<String> found=new LinkedHashSet<>();
                for(int j=0;j<list.length();j++){
                    String n=live.logical(list.getString(j));
                    if(!n.isEmpty()&&!validName(n))throw new Problem("订阅含不支持的节点名称");
                    if(!n.isEmpty()&&!Arrays.asList("COMPATIBLE","DIRECT","REJECT","REJECT-DROP","PASS","GLOBAL").contains(n))
                        found.add(n);
                    if(found.size()>MAX_NODES)throw new Problem("本机最多导入 3500 个节点，请精简订阅");
                }
                if(live.loaded(all,found,0)){
                    names=new Nodes(found);
                    if(vpn==null)finishStartup();
                    return;
                }
            } catch(Problem issue){throw issue;}
            catch(IOException|org.json.JSONException pending) { /* Local controller is starting. */ }
            Thread.sleep(65);
        }
        throw new Problem("没有读到节点，请用含 proxies 的 Clash 订阅或节点链接列表");
    }

    static byte[] configBytes(JSONObject cfg){
        return cfg.toString().replace("\\/", "/").getBytes(StandardCharsets.UTF_8);
    }
    // Hand one file descriptor to our child. Neither the relay nor the controller
    // reads the subscription link. Validation also uses parent-death protection.
    private void launch(Context ctx,ParcelFileDescriptor vpn) throws Exception {
        String nonce="rw."+UUID.randomUUID();
        String libs=ctx.getApplicationInfo().nativeLibraryDir+"/";
        int parent=android.os.Process.myPid();
        LocalServerSocket server=new LocalServerSocket(nonce);
        ParcelFileDescriptor dummy=null;
        Thread sender=null;
        try{
            budget(1);
            process=new ProcessBuilder(libs+"librelay.so",nonce,libs+"libmihomo.so",home.getAbsolutePath(),""+parent)
                    .directory(home).redirectErrorStream(true).redirectOutput(new File("/dev/null")).start();
            if(cancelled){abortSafely();throw new Problem("连接已取消");}
            if(vpn==null)dummy=ParcelFileDescriptor.open(new File("/dev/null"),ParcelFileDescriptor.MODE_READ_ONLY);
            final FileDescriptor fd=(vpn!=null?vpn:dummy).getFileDescriptor();
            FutureTask<Void> pass=new FutureTask<>(()->{
                try(LocalSocket peer=server.accept()){
                    if(cancelled||!fd.valid()||peer.getPeerCredentials().getUid()!=android.os.Process.myUid())
                        throw new IOException();
                    peer.setSoTimeout(budget(1000));
                    peer.setFileDescriptorsForSend(new FileDescriptor[]{fd});
                    peer.getOutputStream().write(42);
                } return null;
            });
            sender=new Thread(pass,"vpn-fd");sender.setDaemon(true);sender.start();
            try{
                long end=android.os.SystemClock.elapsedRealtime()+4000;
                for(;;){
                    if(!alive()||android.os.SystemClock.elapsedRealtime()>=end)throw new IOException();
                    try{pass.get(budget(100),TimeUnit.MILLISECONDS);break;}
                    catch(TimeoutException pending){ /* Recheck cancellation and child liveness. */ }
                }
            }
            catch(InterruptedException stop){Thread.currentThread().interrupt();throw new Problem("连接已取消");}
            catch(Exception failure){throw new Problem("本机内核没有就绪，请重新连接");}
        } finally {
            try{android.system.Os.shutdown(server.getFileDescriptor(),android.system.OsConstants.SHUT_RDWR);}catch(Exception ignored){}
            try{closeHandoff(server,sender,dummy);}
            catch(IOException|RuntimeException cleanupFailure){cleanupLog("handoff",cleanupFailure);}
        }
    }
    static void closeHandoff(Closeable server,Thread sender,Closeable dummy)throws IOException{
        Exception first=null;
        try{
            server.close();
        }catch(IOException|RuntimeException failure){first=failure;}
        boolean interrupted=Thread.interrupted();
        try{
            if(sender!=null&&sender.isAlive()){
                sender.interrupt();
                long end=System.nanoTime()+TimeUnit.MILLISECONDS.toNanos(300);
                while(sender.isAlive()){
                    long left=end-System.nanoTime();
                    if(left<=0){cleanupLog("FD sender still draining",null);break;}
                    try{TimeUnit.NANOSECONDS.timedJoin(sender,left);}
                    catch(InterruptedException stop){interrupted=true;}
                }
            }
        }finally{
            try{if(dummy!=null)dummy.close();}
            catch(IOException|RuntimeException failure){
                if(first==null)throw failure;
                first.addSuppressed(failure);
            }finally{if(interrupted)Thread.currentThread().interrupt();}
        }
        if(first instanceof IOException)throw (IOException)first;
        if(first!=null)throw (RuntimeException)first;
    }

    void confirmVpn() throws Exception {
        if(!healthy())throw new Problem("VPN 接口启动失败，请关闭其他 VPN 后重试");
        finishStartup();
    }
    private void finishStartup()throws Problem{
        budget(1);
        if(!alive())throw new Problem("内核已退出，请重新连接");
        startingUntil=0;
    }
    boolean healthy() throws Exception {
        return alive()&&get("/configs").getJSONObject("tun").optBoolean("enable");
    }
    boolean alive(){
        Process p=process;
        try{return p!=null&&p.isAlive();}
        catch(RuntimeException failure){cleanupLog("child status",failure);return false;}
    }
    // The service runs cleanup on its worker, but cancellation cannot wait
    // behind a blocked controller read or a queued group change.
    void abort(){
        cancelled=true;
        Process p=process;
        if(p!=null&&p.isAlive())p.destroyForcibly();
    }
    static void cleanupLog(String step,Exception failure){
        android.util.Log.w("RouteWatchVPN","cleanup "+step+
            (failure==null?"":" failed ("+failure.getClass().getSimpleName()+")"));
    }
    void abortSafely(){
        try{abort();}
        catch(RuntimeException failure){cleanupLog("abort",failure);}
    }
    String selected(String key) throws Exception {
        return live.selected(key);
    }
    int repair(JSONObject chosen,java.util.function.BooleanSupplier current)throws Exception{
        return live.repair(chosen,names,current,()->Tunnel.rollbackFailed(this));
    }
    void route(String key,String node,String expected,java.util.function.BooleanSupplier current,
               LiveNodes.Commit commit,Runnable unsafe)throws Exception{
        JSONObject chosen=new JSONObject();
        for(String slot:KEYS)if(!"domestic".equals(slot))chosen.put(slot,node);
        live.apply(key,chosen,names,expected,current,commit,unsafe);
    }
    static boolean validName(String name){
        if(name==null||name.isEmpty()||name.length()>256)return false;
        boolean visible=false;
        for(int i=0;i<name.length();){
            int c=name.codePointAt(i);
            i+=Character.charCount(c);
            if(Character.isISOControl(c)||Character.getType(c)==Character.SURROGATE||
                c==0x2028||c==0x2029||(c>=0x202A&&c<=0x202E)||(c>=0x2066&&c<=0x2069))return false;
            if(!Character.isSpaceChar(c)&&Character.getType(c)!=Character.FORMAT)visible=true;
        }
        return visible;
    }
    static boolean infoNode(String name){
        if(name==null)return false;
        int label=name.indexOf(" 〔");
        return INFO_NODE.matcher(name).region(0,label>0?label:name.length()).find();
    }
    static String firstUsableNode(List<String> names){
        for(String name:names)if(!infoNode(name))return name;
        return "";
    }
    void select(String key,String node) throws Exception {
        if("domestic".equals(key)||!names.contains(node)) throw new Problem("该节点已移除，请重新选择");
        live.select(key,node);
    }
    int delay(String node)throws Exception{return delay(node,4500);}
    int delay(String node,int timeout)throws Exception{
        if(!names.contains(node))throw new Problem("节点已更新，请重新测速");
        return live.delay(node,Math.max(1000,Math.min(8000,timeout)));
    }
    Map<String,Integer> groupDelays(String key,int timeout)throws Exception{
        if("domestic".equals(key)||groups==null||groups.optString(key).isEmpty())
            throw new Problem("分组不可用，请重新连接");
        return live.delays(Math.max(1000,Math.min(8000,timeout)));
    }
    void swap(byte[] raw,JSONObject target,LiveNodes.Commit commit)throws Exception{
        budget(1);
        List<String> replacement=new ArrayList<>();
        JSONArray entries=target.getJSONArray("nodes");
        for(int i=0;i<entries.length();i++)replacement.add(entries.getString(i));
        byte[] safe=Subscription.sanitize(raw);
        try{
            live.swap(safe,replacement,target.getJSONObject("chosen"),()->{
                if(this!=Tunnel.running||Tunnel.busy||!healthy())throw new IOException();
                commit.save();
            },()->Tunnel.rollbackFailed(this));
            names=new Nodes(replacement);
        }catch(LiveNodes.RollbackFailure unsafe){
            throw unsafe;
        }catch(Exception failure){
            if(!alive())throw new Problem("连接已中断，请检查 VPN 后重连");
            throw new Problem("未确认全部线路可用，已保留原订阅和节点");
        }finally{Arrays.fill(safe,(byte)0);}
    }
    static String bestReplacement(Map<String,Integer> delays,String current){
        return RoutePolicy.unrestrictedReplacement(delays,current);
    }
    JSONObject inspectRoutes() throws Exception {
        JSONObject configs=get("/configs");
        JSONObject all=get("/proxies").optJSONObject("proxies");
        JSONArray ruleArray=get("/rules").optJSONArray("rules");
        JSONObject selections=new JSONObject();
        Set<String> targets=new HashSet<>();
        boolean selectedOk=all!=null;
        if(all!=null)for(String key:KEYS){
            if("domestic".equals(key))continue;
            String label=groups.getString(key);
            JSONObject group=all.optJSONObject(label);
            String now=group==null?"":live.logical(group.optString("now"));
            selections.put(key,now);
            boolean selector=group!=null&&"Selector".equalsIgnoreCase(group.optString("type"));
            if(!selector||!names.contains(now))selectedOk=false;
        }
        int count=ruleArray==null?0:ruleArray.length();
        String lastProxy="";
        if(ruleArray!=null)for(int i=0;i<ruleArray.length();i++){
            JSONObject rule=ruleArray.optJSONObject(i);
            if(rule==null)continue;
            String proxy=rule.optString("proxy");
            if(!proxy.isEmpty())targets.add(proxy);
            if(i==ruleArray.length()-1)lastProxy=proxy;
        }
        boolean targetsOk=true;
        for(String key:KEYS)if(!targets.contains(groups.getString(key)))targetsOk=false;
        boolean matchOk=lastProxy.equals(groups.getString("other"));
        boolean rulesOk=count==ruleTotal&&targetsOk&&matchOk;
        boolean modeOk="rule".equalsIgnoreCase(configs.optString("mode"));
        JSONObject tun=configs.optJSONObject("tun");
        boolean tunOk=tun!=null&&tun.optBoolean("enable",false);
        JSONObject result=new JSONObject();
        result.put("mode",modeOk);result.put("tun",tunOk);
        result.put("rules",rulesOk);result.put("selected",selectedOk);
        result.put("ruleCount",count);result.put("expectedRules",ruleTotal);
        result.put("selections",selections);
        return result;
    }
    static void erase(File f) {
        // No FOLLOW_LINKS, even when the cache root itself is a symlink.
        try{
            Files.walkFileTree(f.toPath(),new SimpleFileVisitor<Path>(){
                @Override public FileVisitResult visitFile(Path path,BasicFileAttributes attrs){
                    try{Files.deleteIfExists(path);}catch(IOException busy){/* Retry remaining files later. */}
                    return FileVisitResult.CONTINUE;
                }
                @Override public FileVisitResult visitFileFailed(Path path,IOException failure){
                    return FileVisitResult.CONTINUE;
                }
                @Override public FileVisitResult postVisitDirectory(Path path,IOException failure){
                    return visitFile(path,null);
                }
            });
        }catch(IOException failure){cleanupLog("cache traversal",failure);}
    }
    private volatile boolean exited,closed;
    private boolean retryQueued;
    private int retryDelay=1;
    private static final class Cleanup {
        static final ScheduledThreadPoolExecutor retries=new ScheduledThreadPoolExecutor(1,r->{
            Thread thread=new Thread(r,"core-cleanup");
            thread.setDaemon(true);
            return thread;
        });
        static{
            retries.setKeepAliveTime(10,TimeUnit.SECONDS);
            retries.allowCoreThreadTimeOut(true);
        }
    }
    // Never erase the working directory or accept a restart while the child
    // could still own the passed TUN descriptor. Retry after a failed kill.
    boolean closed(){return closed;}
    boolean exited(){return exited;}
    @Override public void close(){
        cancelled=true;
        reap();
    }
    private synchronized void reap(){
        if(closed||retryQueued)return;
        Process p=process;
        boolean interrupted=Thread.interrupted();
        try{
            if(p!=null){
                try{
                    if(p.isAlive()){
                        p.destroy();
                        p.waitFor(900,TimeUnit.MILLISECONDS);
                    }
                }catch(InterruptedException stop){interrupted=true;}
                catch(RuntimeException failure){cleanupLog("destroy",failure);}
                try{
                    if(p.isAlive()){
                        p.destroyForcibly();
                        p.waitFor(900,TimeUnit.MILLISECONDS);
                    }
                }catch(InterruptedException stop){interrupted=true;}
                catch(RuntimeException failure){cleanupLog("force destroy",failure);}
                try{
                    if(p.isAlive()){cleanupLog("child still running; retrying",null);return;}
                }catch(RuntimeException failure){cleanupLog("confirm exit",failure);return;}
                process=null;
                for(int i=0;i<3;i++){
                    try{
                        Closeable stream=i==0?p.getInputStream():i==1?p.getErrorStream():p.getOutputStream();
                        if(stream!=null)stream.close();
                    }catch(IOException|RuntimeException failure){cleanupLog("process stream",failure);}
                }
            }
            exited=true;
            try{
                erase(home);
                if(!Files.notExists(home.toPath(),LinkOption.NOFOLLOW_LINKS)){
                    cleanupLog("cache removal incomplete",null);
                    return;
                }
            }catch(RuntimeException failure){
                cleanupLog("cache removal",failure);
                return;
            }
            closed=true;
        }finally{
            // Both a validation core and a VPN core can survive a failed kill.
            // Do not make user input or the service's worker wait for retries.
            if(!closed&&!retryQueued){
                retryQueued=true;
                Cleanup.retries.schedule(()->{
                    synchronized(this){retryQueued=false;close();}
                },retryDelay,TimeUnit.SECONDS);
                if(exited)retryDelay=Math.min(60,retryDelay*2);
            }
            if(interrupted)Thread.currentThread().interrupt();
        }
    }
}
