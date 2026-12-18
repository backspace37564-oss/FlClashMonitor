package io.routewatch.mobile;

import android.content.Context;
import android.net.LocalServerSocket;
import android.net.LocalSocket;
import android.net.Uri;
import android.os.ParcelFileDescriptor;
import org.json.JSONArray;
import org.json.JSONObject;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.*;
import java.util.concurrent.*;

final class Engine implements Closeable {
    static final String[] KEYS={"google","codex","claude","muse","domestic","other"};
    static final String[] TITLES={"Google · 反重力","ChatGPT · Codex","Claude","Muse · Meta","国产模型","其他流量"};
    private static final String PROBE="https://www.gstatic.com/generate_204";
    private static final String INFO_NODE=".*(剩余流量|过期时间|到期时间|距离下次|重置时间|套餐到期|官网地址|订阅到期).*";
    static final class Problem extends IOException {
        Problem(String message) { super(message); }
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
    final List<String> names=new ArrayList<>();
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
        try (InputStream s=in; ByteArrayOutputStream sink=new ByteArrayOutputStream()) {
            byte[] buf=new byte[16384];
            int n;
            while((n=s.read(buf))!=-1){
                if(sink.size()+n>limit)throw new Problem("文件太大，请选用小于 8 MB 的节点订阅");
                sink.write(buf,0,n);
            }
            return sink.toByteArray();
        }
    }
    JSONObject api(String path,String method,JSONObject payload,int timeout) throws Exception {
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
            if(code<200 || code>=300)throw new Problem("本机内核响应 "+code+"，请重试");
            if(code==204)return new JSONObject();
            String data=text(c.getInputStream(),16*1024*1024);
            return data.isEmpty()?new JSONObject():new JSONObject(data);
        } finally { c.disconnect(); }
    }
    JSONObject get(String path) throws Exception {return api(path,"GET",null,2500);}

    void open(Context ctx, byte[] nodes, ParcelFileDescriptor vpn) throws Exception {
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
        if(vpn!=null){
            JSONArray dns=new JSONArray().put("223.5.5.5").put("119.29.29.29");
            cfg.put("dns",obj("enable",true,"ipv6",false,"enhanced-mode","fake-ip",
                "fake-ip-range","198.18.0.1/16","nameserver",dns,"default-nameserver",dns));
            cfg.put("tun",obj("enable",true,"auto-route",false,"auto-detect-interface",false,
                "stack","gvisor","mtu",1500,"file-descriptor",100,"dns-hijack",
                new JSONArray().put("any:53").put("tcp://any:53")));
        }
        Files.write(new File(home,"nodes.yaml").toPath(),nodes);
        Files.write(new File(home,"config.yaml").toPath(),cfg.toString().replace("\\/", "/").getBytes("UTF-8"));
        launch(ctx,vpn);
        for(int i=0;i<90;i++){
            budget(1);
            if(!alive())throw new Problem("内核启动失败，请检查设备支持和订阅格式");
            try {
                JSONObject all=get("/proxies").getJSONObject("proxies");
                JSONArray list=all.getJSONObject(groups.getString("other")).getJSONArray("all");
                LinkedHashSet<String> found=new LinkedHashSet<>();
                for(int j=0;j<list.length();j++){
                    String n=list.getString(j);
                    if(n.length()>256||n.indexOf('\n')>=0||n.indexOf('\r')>=0)throw new Problem("订阅含不支持的节点名称");
                    if(!n.isEmpty()&&!Arrays.asList("COMPATIBLE","DIRECT","REJECT","REJECT-DROP","PASS","GLOBAL").contains(n))
                        found.add(n);
                }
                if(!found.isEmpty()){
                    if(found.size()>3500)throw new Problem("本机最多导入 3500 个节点，请精简订阅");
                    names.addAll(found); if(vpn==null)startingUntil=0; return;
                }
                if(i>=20)break;
            } catch(Problem issue){throw issue;}
            catch(IOException|org.json.JSONException pending) { /* Local controller is starting. */ }
            Thread.sleep(65);
        }
        throw new Problem("没有读到节点，请用含 proxies 的 Clash 订阅或节点链接列表");
    }

    // Hand one file descriptor to our child. Neither the relay nor the controller
    // reads the subscription link. Validation also uses parent-death protection.
    private void launch(Context ctx,ParcelFileDescriptor vpn) throws Exception {
        String nonce="rw."+UUID.randomUUID();
        String libs=ctx.getApplicationInfo().nativeLibraryDir+"/";
        int parent=android.os.Process.myPid();
        LocalServerSocket server=new LocalServerSocket(nonce);
        ParcelFileDescriptor dummy=null;
        try{
            budget(1);
            process=new ProcessBuilder(libs+"librelay.so",nonce,libs+"libmihomo.so",home.getAbsolutePath(),""+parent)
                    .directory(home).redirectErrorStream(true).redirectOutput(new File("/dev/null")).start();
            if(cancelled){abort();throw new Problem("连接已取消");}
            if(vpn==null)dummy=ParcelFileDescriptor.open(new File("/dev/null"),ParcelFileDescriptor.MODE_READ_ONLY);
            final FileDescriptor fd=(vpn!=null?vpn:dummy).getFileDescriptor();
            FutureTask<Void> pass=new FutureTask<>(()->{
                try(LocalSocket peer=server.accept()){
                    if(peer.getPeerCredentials().getUid()!=android.os.Process.myUid())
                        throw new IOException();
                    peer.setFileDescriptorsForSend(new FileDescriptor[]{fd});
                    peer.getOutputStream().write(42);
                } return null;
            });
            Thread t=new Thread(pass,"vpn-fd");t.setDaemon(true);t.start();
            try{
                long end=android.os.SystemClock.elapsedRealtime()+4000;
                for(;;){
                    if(!alive()||android.os.SystemClock.elapsedRealtime()>=end)throw new IOException();
                    try{pass.get(budget(100),TimeUnit.MILLISECONDS);break;}
                    catch(TimeoutException pending){ /* Recheck cancellation and child liveness. */ }
                }
            }
            catch(Exception failure){throw new Problem("本机内核没有就绪，请重新连接");}
        } finally {
            try{android.system.Os.shutdown(server.getFileDescriptor(),android.system.OsConstants.SHUT_RDWR);}catch(Exception ignored){}
            server.close();
            if(dummy!=null)dummy.close();
        }
    }

    void confirmVpn() throws Exception {
        if(!healthy())throw new Problem("VPN 接口启动失败，请关闭其他 VPN 后重试");
        startingUntil=0;
    }
    boolean healthy() throws Exception {
        return alive()&&get("/configs").getJSONObject("tun").optBoolean("enable");
    }
    boolean alive(){Process p=process;return p!=null&&p.isAlive();}
    // The service runs cleanup on its worker, but cancellation cannot wait
    // behind a blocked controller read or a queued group change.
    void abort(){
        cancelled=true;
        Process p=process;
        if(p!=null&&p.isAlive())p.destroyForcibly();
    }
    String selected(String key) throws Exception {
        return get("/proxies/"+Uri.encode(groups.getString(key))).getString("now");
    }
    static boolean infoNode(String name){
        return name!=null&&name.matches(INFO_NODE);
    }
    static String firstUsableNode(List<String> names){
        for(String name:names)if(!infoNode(name))return name;
        return names.isEmpty()?"":names.get(0);
    }
    void select(String key,String node) throws Exception {
        if("domestic".equals(key)||!names.contains(node)) throw new Problem("该节点已移除，请重新选择");
        api("/proxies/"+Uri.encode(groups.getString(key)),"PUT",obj("name",node),2500);
        if(!node.equals(selected(key)))throw new Problem("切换未生效，请重新选择");
    }
    int delay(String node) throws Exception {
        return api("/proxies/"+Uri.encode(node)+"/delay?timeout=4500&url="+
                Uri.encode(PROBE),"GET",null,5500).getInt("delay");
    }
    int delay(String node,int timeout) throws Exception {
        int bounded=Math.max(1000,Math.min(8000,timeout));
        return api("/proxies/"+Uri.encode(node)+"/delay?timeout="+bounded+"&url="+
                Uri.encode(PROBE),"GET",null,bounded+1200).getInt("delay");
    }
    Map<String,Integer> groupDelays(String key,int timeout) throws Exception {
        if("domestic".equals(key)||groups==null||groups.optString(key).isEmpty())
            throw new Problem("分组不可用，请重新连接");
        int bounded=Math.max(1000,Math.min(8000,timeout));
        JSONObject data=api("/group/"+Uri.encode(groups.getString(key))+
                "/delay?timeout="+bounded+"&url="+Uri.encode(PROBE),"GET",null,bounded+1500);
        Map<String,Integer> result=new LinkedHashMap<>();
        for(Iterator<String> it=data.keys();it.hasNext();){
            String name=it.next(),raw=data.opt(name).toString();
            try{
                int ms=Integer.parseInt(raw);
                if(ms>0&&names.contains(name))result.put(name,ms);
            }catch(NumberFormatException ignored){}
        }
        return result;
    }
    static String bestReplacement(Map<String,Integer> delays,String current){
        Integer present=delays.get(current);
        if(present!=null&&present>0)return null;
        String best=null;int score=Integer.MAX_VALUE;
        for(Map.Entry<String,Integer> item:delays.entrySet()){
            String name=item.getKey();int ms=item.getValue();
            if(ms<=0||name.equals(current)||infoNode(name))continue;
            if(ms<score){best=name;score=ms;}
        }
        return best;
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
            String now=group==null?"":group.optString("now");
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
        File[] files=f.listFiles();
        if(files!=null)for(File sub:files)erase(sub);
        f.delete();
    }
    @Override public void close(){
        cancelled=true;
        if(process!=null){
            process.destroy();
            try{
                if(!process.waitFor(900,TimeUnit.MILLISECONDS)){
                    process.destroyForcibly();process.waitFor(900,TimeUnit.MILLISECONDS);
                }
            } catch(InterruptedException ignored){process.destroyForcibly();Thread.currentThread().interrupt();}
        }
        erase(home);
    }
}
