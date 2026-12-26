package io.routewatch.mobile;

import android.content.Context;
import org.json.JSONArray;
import org.json.JSONObject;
import java.io.*;
import java.net.*;
import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLSocketFactory;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.nio.charset.StandardCharsets;
import java.text.ParseException;
import java.text.SimpleDateFormat;
import java.util.*;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

final class Profiles {
    static final int LIMIT=8*1024*1024;
    static final int LINK_LIMIT=8192,SHARE_LIMIT=65536;
    private static final Pattern HTTPS_LINK=Pattern.compile("https://[^\\s\"'<>]+",Pattern.CASE_INSENSITIVE);
    static volatile long revision;
    final File dir;
    final Catalog catalog;
    private final File cooldownFile;
    private final Map<String,Long> cooldowns=new HashMap<>();
    // Published snapshots are immutable. A file sync or a slow inactive
    // subscription must not block the UI thread reading the current selection.
    private volatile JSONObject db;
    private Profiles(Context ctx)throws Exception{
        this(ctx,new AndroidKeyStoreVault());
    }
    Profiles(Context ctx,KeyVault keys)throws Exception{
        dir=new File(ctx.getNoBackupFilesDir(),"sources");dir.mkdirs();
        cooldownFile=new File(dir,"cooldowns.json");
        catalog=new Catalog(dir,Catalog::bytes,keys);
        db=catalog.open();
        if(!catalog.locked){
            try{catalog.migrate(db);}
            catch(Exception failure){
                catalog.locked=true;
                db=Catalog.empty();
                Engine.cleanupLog("subscription migration",failure);
            }
        }
        try{
            JSONObject saved=new JSONObject(Engine.text(new FileInputStream(cooldownFile),65536));
            long now=System.currentTimeMillis();
            for(Iterator<String> it=saved.keys();it.hasNext();){
                String key=it.next();long until=saved.optLong(key,0);
                if(until>now)cooldowns.put(key,until);
            }
        }catch(Exception ignored){}
        // Unknown payloads may belong to a damaged or older catalog. Only
        // completed, explicitly committed removals clean up their own blob.
        File[] files=dir.listFiles();
        for(File f:files==null?new File[0]:files)
            if(f.getName().startsWith("cooldowns.json.tmp-"))f.delete();
        File[] stale=ctx.getCacheDir().listFiles();
        if(stale!=null)for(File f:stale)if(f.getName().startsWith("core-")) Engine.erase(f);
    }
    private static volatile Profiles singleton;
    static Profiles cached(){return singleton;}
    // Never open files or wait for catalog initialization in onStartCommand.
    static JSONObject cachedActive(){
        Profiles store=singleton;
        return store==null||store.catalog.locked?null:store.active();
    }
    static synchronized Profiles get(Context ctx)throws Exception{
        if(singleton==null)singleton=new Profiles(ctx);
        return singleton;
    }
    private void commit(JSONObject next)throws Exception{
        try{catalog.save(next);}
        catch(Exception failure){
            Engine session=Tunnel.running;
            if(catalog.locked&&session!=null)Tunnel.rollbackFailed(session);
            if(!catalog.uncertain)throw failure;
            throw Catalog.unknown();
        }
        db=next;
        revision++;
    }
    synchronized int recover(boolean empty)throws Exception{
        editable();
        db=catalog.recover(this,empty);
        revision++;
        return list().length();
    }
    synchronized void resync()throws Exception{
        stable();
        if(catalog.locked)throw new Engine.Problem("请先恢复本机订阅目录");
        if(!catalog.unsynced)return;
        try{catalog.resync();}
        catch(Engine.Problem reason){throw reason;}
        catch(IOException failure){throw new Engine.Problem("副本仍未同步，主目录未改动，请检查存储空间后重试");}
    }
    synchronized void recheck()throws Exception{
        editable();
        db=catalog.recheck();
        revision++;
    }
    private void requireUsable(JSONObject row)throws Exception{
        if(invalidPicks(row)>0)throw new Engine.Problem("有失效的线路选择，请先在自查中修复");
        load(row);
    }
    JSONArray list(){return db.optJSONArray("sources");}
    JSONObject active(){
        JSONObject snapshot=db;
        return lookup(snapshot,snapshot.optString("active"));
    }
    JSONObject find(String id){return lookup(db,id);}
    private static JSONObject lookup(JSONObject snapshot,String id){
        JSONArray rows=snapshot.optJSONArray("sources");
        for(int i=0;i<rows.length();i++){
            JSONObject row=rows.optJSONObject(i);
            if(id.equals(row.optString("id")))return row;
        }
        return null;
    }
    private static void editable()throws Engine.Problem{
        if(Tunnel.busy||Tunnel.running!=null)throw new Engine.Problem("请先断开 VPN，再更改订阅");
    }
    synchronized void use(String id)throws Exception{
        editable();
        JSONObject item=find(id);
        if(item==null)throw new IOException();
        requireUsable(item);
        commit(new JSONObject(db.toString()).put("active",id));
    }
    private static void stable()throws Engine.Problem{
        if(Tunnel.busy)throw new Engine.Problem("连接状态正在变化，请稍后重试");
    }

    // Only the final local write takes the catalog lock. Controller round trips
    // and candidate validation must never block the UI reading the source list.
    private synchronized void publish(JSONObject before,JSONObject next,Engine session)throws Exception{
        stable();
        if(db!=before||session!=Tunnel.running||
           (session!=null&&!Tunnel.runningId.equals(before.optString("active"))))
            throw new Engine.Problem("订阅或连接已变化，请重试");
        commit(next);
    }

    void switchTo(String id)throws Exception{
        stable();
        Engine session=Tunnel.running;
        if(session==null){use(id);return;}
        JSONObject before,item,next;
        synchronized(this){
            before=db;
            item=find(id);
            if(item==null)throw new Engine.Problem("找不到此订阅，请刷新后重试");
            if(item==active())return;
            next=new JSONObject(db.toString()).put("active",id);
        }
        if(invalidPicks(item)>0)throw new Engine.Problem("订阅的线路选择失效，请重新预选节点");
        swap(session,load(item),item,before,next);
        Tunnel.switched(session,item);
    }

    synchronized void remove(String id)throws Exception{
        stable();
        if(Tunnel.running!=null&&id.equals(db.optString("active")))
            throw new Engine.Problem("请先切换到其他订阅，或断开 VPN 再删除");
        JSONObject next=new JSONObject(db.toString()),old=find(id);
        if(old==null)return;
        JSONArray sources=next.getJSONArray("sources");
        for(int i=0;i<sources.length();i++)if(id.equals(sources.getJSONObject(i).getString("id"))){sources.remove(i);break;}
        if(id.equals(db.optString("active"))){
            String fallback="";
            for(int i=0;i<sources.length();i++){
                JSONObject candidate=sources.getJSONObject(i);
                try{requireUsable(candidate);}
                catch(Exception unreadable){continue;}
                fallback=candidate.getString("id");break;
            }
            if(sources.length()>0&&fallback.isEmpty())
                throw new Engine.Problem("其他订阅都不可用，已保留当前订阅。请先更新或移除异常订阅");
            next.put("active",fallback);
        }
        commit(next);
        try{new File(dir,old.getString("blob")).delete();}catch(Exception ignored){}
    }
    synchronized void preselect(JSONObject item,String key,String node)throws Exception{
        stable();
        String id=item.getString("id");
        if(item!=find(id)||item==active()||id.equals(Tunnel.runningId))
            throw new Engine.Problem("订阅状态已改变，请重新打开预选节点");
        choose(id,key,node);
    }

    synchronized void choose(String id,String key,String node)throws Exception{
        if(Engine.infoNode(node))throw new Engine.Problem("请选择可用的代理节点");
        if("domestic".equals(key)||(!"all".equals(key)&&!Arrays.asList(Engine.KEYS).contains(key)))
            throw new Engine.Problem("分流线路无效，请重试");
        JSONObject next=new JSONObject(db.toString());
        JSONArray sources=next.getJSONArray("sources");
        for(int i=0;i<sources.length();i++){
            JSONObject p=sources.getJSONObject(i);
            if(id.equals(p.getString("id"))){
                boolean allowed=false;
                JSONArray nodes=p.getJSONArray("nodes");
                for(int j=0;j<nodes.length();j++)if(node.equals(nodes.optString(j)))allowed=true;
                if(!allowed)throw new Engine.Problem("节点已被移除，请重新选择");
                if(p.optJSONObject("chosen")==null)p.put("chosen",new JSONObject());
                if("all".equals(key)){
                    for(String k:Engine.KEYS)if(!"domestic".equals(k))p.getJSONObject("chosen").put(k,node);
                }else p.getJSONObject("chosen").put(key,node);
                commit(next);return;
            }
        }
        throw new IOException();
    }
    synchronized int repairPicks()throws Exception{
        editable();
        JSONObject current=active();
        if(current==null)return 0;
        JSONArray nodes=current.getJSONArray("nodes");
        List<String> available=new ArrayList<>();
        for(int i=0;i<nodes.length();i++)available.add(nodes.optString(i));
        String initial=Engine.firstUsableNode(available);
        if(initial.isEmpty())throw new Engine.Problem("订阅没有可用节点，请重新导入");
        JSONObject next=new JSONObject(db.toString()),target=null;
        JSONArray sources=next.getJSONArray("sources");
        for(int i=0;i<sources.length();i++){
            JSONObject p=sources.getJSONObject(i);
            if(current.optString("id").equals(p.optString("id"))){target=p;break;}
        }
        if(target==null)return 0;
        if(target.optJSONObject("chosen")==null)target.put("chosen",new JSONObject());
        JSONObject picks=target.getJSONObject("chosen");int fixed=0;
        for(String key:Engine.KEYS){
            if("domestic".equals(key))continue;
            String value=picks.optString(key,"");
            if(!available.contains(value)||Engine.infoNode(value)){picks.put(key,initial);fixed++;}
        }
        if(fixed>0)commit(next);
        return fixed;
    }
    private void swap(Engine session,byte[] raw,JSONObject item,JSONObject before,JSONObject next)throws Exception{
        try{session.swap(raw,item,()->publish(before,next,session));}
        catch(Exception failure){
            if(catalog.uncertain)throw Catalog.unknown();
            throw failure;
        }
    }
    static JSONObject retainedPicks(JSONObject previous,List<String> names)throws Exception{
        JSONObject picks=new JSONObject();
        String initial=previous==null?Engine.firstUsableNode(names):null;
        if("".equals(initial))throw new Engine.Problem("订阅没有可用的代理节点");
        for(String key:Engine.KEYS){
            if("domestic".equals(key))continue;
            String value=previous==null?initial:previous.getJSONObject("chosen").getString(key);
            if(!names.contains(value)||Engine.infoNode(value))throw new Engine.Problem("订阅已移除选中的节点，已保留原订阅。可作为新订阅导入后重新选择");
            picks.put(key,value);
        }
        return picks;
    }
    static void inheritUsage(JSONObject p,JSONObject previous)throws Exception{
        if(previous==null||!p.optString("link").equals(previous.optString("link")))return;
        for(String key:new String[]{"expire","upload","download","total"}){
            if(p.has(key))continue;
            String raw=previous.optString(key,"").trim();
            if(raw.matches("[0-9]{1,15}"))p.put(key,Long.parseLong(raw));
        }
    }
    int invalidPicks(JSONObject p){
        if(p==null)return Engine.KEYS.length-1;
        JSONArray nodes=p.optJSONArray("nodes");
        Set<String> available=new HashSet<>();
        if(nodes!=null)for(int i=0;i<nodes.length();i++)available.add(nodes.optString(i));
        JSONObject picks=p.optJSONObject("chosen");
        int missing=0;
        for(String key:Engine.KEYS){
            if("domestic".equals(key))continue;
            if(picks==null||!available.contains(picks.optString(key))||Engine.infoNode(picks.optString(key)))missing++;
        }
        return missing;
    }
    // Apply all selected groups as a transaction. Publish new labels only after
    // the local controller has acknowledged each target. A failed rollback is
    // signaled to the service, which then releases the VPN instead of lying.
    void route(Engine engine,JSONObject p,String key,String node,Runnable unsafe)throws Exception{
        route(engine,p,key,node,unsafe,"");
    }
    void route(Engine engine,JSONObject p,String key,String node,Runnable unsafe,String expectedCurrent)throws Exception{
        route(engine,p,key,node,unsafe,expectedCurrent,()->true);
    }
    void route(Engine engine,JSONObject p,String key,String node,Runnable unsafe,
               String expectedCurrent,java.util.function.BooleanSupplier authorized)throws Exception{
        if(!authorized.getAsBoolean())throw new Engine.Problem("操作已取消，未切换节点");
        if(engine!=Tunnel.running||Tunnel.busy||(engine!=null&&!p.optString("id").equals(Tunnel.runningId)))
            throw new Engine.Problem("连接状态已改变，请重新选择");
        if(p!=active()||"domestic".equals(key)||(!"all".equals(key)&&!Arrays.asList(Engine.KEYS).contains(key)))throw new Engine.Problem("订阅已切换，请重试");
        boolean allowed=false;
        JSONArray nodes=p.getJSONArray("nodes");
        for(int i=0;i<nodes.length();i++)if(node.equals(nodes.getString(i)))allowed=true;
        if(!allowed||Engine.infoNode(node))throw new Engine.Problem("节点已被移除，请重新选择");
        java.util.function.BooleanSupplier current=()->engine==Tunnel.running&&!Tunnel.busy&&p==active()
            &&(engine==null||p.optString("id").equals(Tunnel.runningId))&&authorized.getAsBoolean();
        LiveNodes.Commit save=()->{
            synchronized(this){
                if(!current.getAsBoolean())throw new Engine.Problem("连接状态已改变");
                choose(p.getString("id"),key,node);
            }
        };
        try{
            if(engine==null)save.save();
            else engine.route(key,node,expectedCurrent,current,save,()->{if(engine==Tunnel.running)unsafe.run();});
        }catch(Exception ex){
            if(catalog.uncertain)throw Catalog.unknown();
            throw ex;
        }
    }

    byte[] load(JSONObject p)throws Exception{
        String key=p.getString("blob");
        if(!key.matches("[A-Za-z0-9_-]{1,96}\\.nodes"))throw new Engine.Problem("订阅文件名无效");
        File file=new File(dir,key);
        if(!file.isFile()||Files.isSymbolicLink(file.toPath()))throw new Engine.Problem("缺少本机订阅文件，请更新订阅");
        byte[] stored=Engine.bytes(new FileInputStream(file),LIMIT+ProfileVault.OVERHEAD);
        byte[] raw;
        try{raw=catalog.vault.open(stored,ProfileVault.nodes(key));}
        catch(Exception failure){
            if(!catalog.locked)catalog.verifyKey();
            throw new Engine.Problem("无法解密订阅，请重新打开应用核对密钥或重置订阅目录");
        }
        if(raw.length<8||(p.has("sha256")&&!Catalog.digest(raw).equals(p.optString("sha256"))))
            throw new Engine.Problem("订阅文件校验失败，请更新订阅或重新导入");
        return raw;
    }
    private static String uuid(){return UUID.randomUUID().toString();}
    static String checked(String link)throws Exception{
        if(link==null||link.length()>LINK_LIMIT)throw new Engine.Problem("订阅链接为空或过长");
        try {
            URI u=new URI(link);
            String h=u.getHost();
            if("https".equalsIgnoreCase(u.getScheme())&&h!=null&&u.getUserInfo()==null&&u.getFragment()==null
                    &&u.getPort()!=0&&u.getPort()<=65535&&!u.getRawAuthority().endsWith(":")){
                String host=h.toLowerCase(Locale.ROOT).replaceFirst("\\.$","");
                if(host.equals("localhost")||host.endsWith(".localhost")||host.endsWith(".local")||host.contains("%"))
                    throw privateAddress();
                // Parse literals only. Hostname resolution belongs on the input thread.
                if(host.contains(":"))checkAddresses(InetAddress.getByName(host));
                else if(host.matches("[0-9.]+")){
                    String[] parts=host.split("\\.",-1);
                    if(parts.length!=4)throw privateAddress();
                    byte[] literal=new byte[4];
                    for(int i=0;i<4;i++){
                        if(!parts[i].matches("0|[1-9][0-9]{0,2}")||Integer.parseInt(parts[i])>255)
                            throw privateAddress();
                        literal[i]=(byte)Integer.parseInt(parts[i]);
                    }
                    checkAddresses(InetAddress.getByAddress(literal));
                }
                return link;
            }
        }catch(URISyntaxException|UnknownHostException ignored){}
        throw new Engine.Problem("请粘贴完整的 HTTPS 订阅链接");
    }
    private static Engine.Problem privateAddress(){return new Engine.Problem("订阅地址必须使用公网 HTTPS 服务");}
    static void checkAddresses(InetAddress... addresses)throws Engine.Problem{
        if(addresses.length==0)throw privateAddress();
        for(InetAddress address:addresses){
            byte[] ip=address.getAddress();
            int first=ip[0]&255,second=ip[1]&255;
            if(address.isAnyLocalAddress()||address.isLoopbackAddress()||address.isLinkLocalAddress()
                    ||address.isSiteLocalAddress()||address.isMulticastAddress()
                    ||(ip.length==16&&((first&254)==252||((Inet6Address)address).isIPv4CompatibleAddress()))
                    ||(ip.length==4&&(first==0||first>=240||(first==100&&(second&192)==64)
                        ||(first==198&&(second==18||second==19)))))throw privateAddress();
        }
    }
    // The platform may resolve the host a second time. Check the actual connected
    // address before wrapping its socket, keeping the original TLS name and verifier.
    private static final class PublicTls extends SSLSocketFactory {
        private final SSLSocketFactory tls;
        PublicTls(SSLSocketFactory tls){this.tls=tls;}
        @Override public String[] getDefaultCipherSuites(){return tls.getDefaultCipherSuites();}
        @Override public String[] getSupportedCipherSuites(){return tls.getSupportedCipherSuites();}
        @Override public Socket createSocket(Socket socket,String host,int port,boolean close)throws IOException{
            if(!socket.isConnected())throw privateAddress();
            checkAddresses(socket.getInetAddress());
            return tls.createSocket(socket,host,port,close);
        }
        @Override public Socket createSocket(String h,int p)throws IOException{return createSocket(h,p,null,0);}
        @Override public Socket createSocket(InetAddress ip,int p)throws IOException{return createSocket(ip,p,null,0);}
        @Override public Socket createSocket(String h,int p,InetAddress local,int port)throws IOException{
            return connect(h,InetAddress.getByName(h),p,local,port);
        }
        @Override public Socket createSocket(InetAddress ip,int p,InetAddress local,int port)throws IOException{
            return connect(ip.getHostAddress(),ip,p,local,port);
        }
        private Socket connect(String host,InetAddress ip,int p,InetAddress local,int port)throws IOException{
            checkAddresses(ip);
            Socket socket=new Socket(Proxy.NO_PROXY);
            try{
                if(local!=null||port!=0)socket.bind(new InetSocketAddress(local,port));
                socket.connect(new InetSocketAddress(ip,p),9000);
                return createSocket(socket,host,p,true);
            }catch(IOException|RuntimeException failure){socket.close();throw failure;}
        }
    }
    static String extractLink(CharSequence text){
        if(text==null||text.length()>SHARE_LIMIT)return "";
        Matcher m=HTTPS_LINK.matcher(text);
        while(m.find()){
            int end=m.end();
            while(end>m.start()&&".,;)]}，。；）】".indexOf(text.charAt(end-1))>=0)end--;
            if(end-m.start()>LINK_LIMIT)return "";
            try{return checked(text.subSequence(m.start(),end).toString());}catch(Exception ignored){}
        }
        return "";
    }
    private static long retryDelay(String header,long fallback){
        if(header!=null){
            String text=header.trim();
            try{long value=Long.parseLong(text);if(value>0)return Math.min(value,86400);}
            catch(NumberFormatException ignored){}
            try{
                SimpleDateFormat date=new SimpleDateFormat("EEE, dd MMM yyyy HH:mm:ss zzz",Locale.US);
                date.setTimeZone(TimeZone.getTimeZone("GMT"));
                long seconds=Math.max(1,(date.parse(text).getTime()-System.currentTimeMillis()+999)/1000);
                return Math.min(seconds,86400);
            }catch(ParseException ignored){}
        }
        return fallback;
    }
    private static String cooldownKey(String link){
        return UUID.nameUUIDFromBytes(link.getBytes(StandardCharsets.UTF_8)).toString();
    }
    private void saveCooldowns(){
        synchronized(cooldowns){
            try{
                JSONObject saved=new JSONObject();
                for(Map.Entry<String,Long> entry:cooldowns.entrySet())saved.put(entry.getKey(),entry.getValue());
                File stage=new File(dir,"cooldowns.json.tmp-"+uuid());
                Files.write(stage.toPath(),saved.toString().getBytes(StandardCharsets.UTF_8));
                try{Files.move(stage.toPath(),cooldownFile.toPath(),StandardCopyOption.ATOMIC_MOVE,StandardCopyOption.REPLACE_EXISTING);}
                catch(java.nio.file.AtomicMoveNotSupportedException unsupported){
                    Files.move(stage.toPath(),cooldownFile.toPath(),StandardCopyOption.REPLACE_EXISTING);
                }
            }catch(Exception ignored){}
        }
    }
    private void checkCooldown(String link)throws Engine.Problem{
        synchronized(cooldowns){
            long now=System.currentTimeMillis();
            for(Iterator<Map.Entry<String,Long>> it=cooldowns.entrySet().iterator();it.hasNext();)
                if(it.next().getValue()<=now)it.remove();
            Long until=cooldowns.get(cooldownKey(link));
            if(until!=null&&until>now){
                long seconds=Math.max(1,(until-now+999)/1000);
                throw new Engine.Problem("订阅服务器请求过频，请在 "+seconds+" 秒后重试");
            }
        }
    }
    private void coolDown(String link,long seconds){
        synchronized(cooldowns){cooldowns.put(cooldownKey(link),System.currentTimeMillis()+seconds*1000L);}
        saveCooldowns();
    }
    private void clearCooldown(String link){
        boolean changed;
        synchronized(cooldowns){changed=cooldowns.remove(cooldownKey(link))!=null;}
        if(changed)saveCooldowns();
    }
    JSONObject download(ProfileIO job,Context c,String label,String link,JSONObject previous)throws Exception{
        job.check();
        if(catalog.locked)throw new Engine.Problem("请先恢复本机订阅目录");
        String clean=checked(link.trim());checkCooldown(clean);
        ProfileIO.Payload result=job.read(input->fetchOnly(input,clean,url->{
            checkAddresses(InetAddress.getAllByName(url.getHost()));
            input.check();
            HttpsURLConnection http=(HttpsURLConnection)url.openConnection(Proxy.NO_PROXY);
            http.setSSLSocketFactory(new PublicTls(http.getSSLSocketFactory()));
            return http;
        }));
        return importData(job,c,label,clean,result.info,result.data,previous);
    }
    interface Connection { HttpURLConnection open(URL url)throws IOException; }
    ProfileIO.Payload fetchOnly(ProfileIO.Input input,String clean,Connection connection)throws Exception{
        URL url=new URL(checked(clean));
        byte[] data=null;String info=null;
        try{
            for(int i=0;i<4;i++){
                input.check();
                HttpURLConnection http=connection.open(url);
                java.util.concurrent.atomic.AtomicBoolean released=new java.util.concurrent.atomic.AtomicBoolean();
                Runnable release=()->{
                    if(released.compareAndSet(false,true))try{http.disconnect();}
                    catch(RuntimeException failure){Engine.cleanupLog("HTTP close",failure);}
                };
                try {
                    input.track(release);
                    http.setInstanceFollowRedirects(false);http.setUseCaches(false);
                    http.setConnectTimeout(9000);http.setReadTimeout(15000);
                    http.setRequestProperty("User-Agent","clash.meta/1.19.34");
                    http.setRequestProperty("Accept-Encoding","identity");
                    input.check();
                    int status=http.getResponseCode();
                    input.check();
                    if(status==301||status==302||status==303||status==307||status==308){
                        String location=http.getHeaderField("Location");
                        if(location==null||location.trim().isEmpty())throw new Engine.Problem("订阅跳转缺少地址");
                        url=new URL(checked(new URL(url,location).toString()));continue;
                    }
                    if(status==429){
                        long wait=retryDelay(http.getHeaderField("Retry-After"),60);
                        input.check();
                        coolDown(clean,wait);
                        throw new Engine.Problem("订阅服务器请求过频，请在 "+wait+" 秒后重试");
                    }
                    if(status>=500){
                        long wait=retryDelay(http.getHeaderField("Retry-After"),30);
                        input.check();
                        coolDown(clean,wait);
                        throw new Engine.Problem("订阅服务器暂时异常（HTTP "+status+"），请稍后重试");
                    }
                    if(status!=200){
                        String reason=(status==401||status==403)?"请检查订阅权限或有效期":
                                      (status==404||status==410)?"请确认订阅链接是否已更换":"请检查链接或有效期";
                        throw new Engine.Problem("订阅服务器返回 HTTP "+status+"，"+reason);
                    }
                    try(InputStream body=http.getInputStream()){
                        data=Engine.bytes("gzip".equalsIgnoreCase(http.getContentEncoding())?
                            new java.util.zip.GZIPInputStream(body):body,LIMIT,input);
                    }
                    input.check();
                    info=http.getHeaderField("Subscription-Userinfo");
                    input.check();
                    clearCooldown(clean);
                    break;
                }finally{release.run();}
            }
        }catch(java.util.concurrent.CancellationException cancelled){
            throw cancelled;
        }catch(Engine.Problem problem){
            throw problem;
        }catch(java.net.SocketTimeoutException timeout){
            throw new Engine.Problem("订阅下载超时，请检查网络后重试");
        }catch(IOException failure){
            throw new Engine.Problem("无法连接订阅服务器，请检查网络和链接后重试");
        }catch(RuntimeException failure){
            throw new Engine.Problem("订阅内容无法读取，请检查链接后重试");
        }
        if(data==null)throw new Engine.Problem("订阅链接重定向过多，请换用原始地址");
        return new ProfileIO.Payload(data,info);
    }
    JSONObject importData(ProfileIO job,Context c,String label,String link,String info,byte[] raw,JSONObject previous)throws Exception{
        List<String> verified=job.read(input->verify(c,link,raw,previous,input));
        return store(job,label,link,info,raw,previous,verified);
    }
    JSONObject add(Context c,String label,String link,String info,byte[] raw,JSONObject previous)throws Exception{
        stable();
        return store(null,label,link,info,raw,previous,verify(c,link,raw,previous,null));
    }
    // A null result denotes the exact previous payload, already verified on import.
    private List<String> verify(Context c,String link,byte[] raw,JSONObject previous,ProfileIO.Input input)throws Exception{
        if(catalog.locked)throw new Engine.Problem("请先恢复本机订阅目录");
        if(raw.length<8||raw.length>LIMIT)throw new Engine.Problem("文件为空或超过 8 MB");
        if(previous!=null&&link.equals(previous.optString("link"))){
            try{if(Arrays.equals(raw,load(previous)))return null;}
            catch(IOException missing){
                if(catalog.locked)throw missing;
                // A damaged individual blob can still be rebuilt from a valid update.
            }
        }
        try(Engine verify=new Engine(c)){
            if(input!=null)input.track(verify::abortSafely);
            verify.open(c,raw,null);
            return verify.names;
        }
    }
    private JSONObject store(ProfileIO job,String label,String link,String info,byte[] raw,JSONObject previous,List<String> names)throws Exception{
        String blob=names==null?previous.getString("blob"):uuid()+".nodes";
        File stage=names==null?null:new File(dir,blob+".tmp-"+uuid());
        try{
            if(job!=null)job.check();
            if(stage!=null){
                try(FileOutputStream disk=new FileOutputStream(stage)){
                    disk.write(catalog.vault.protect(raw,ProfileVault.nodes(blob)));
                    disk.getFD().sync();
                }catch(Exception failure){
                    catalog.verifyKey();
                    throw failure;
                }
            }
            String digest=Catalog.digest(raw);
            java.util.concurrent.Callable<JSONObject> commit=()->
                install(label,link,info,raw,previous,names,blob,stage,digest);
            return job==null?commit.call():job.commit(commit);
        }finally{if(stage!=null)stage.delete();}
    }
    private JSONObject install(String label,String link,String info,byte[] raw,JSONObject previous,
                               List<String> names,String blobName,File stage,String digest)throws Exception{
        stable();
        if(catalog.locked)throw new Engine.Problem("请先恢复本机订阅目录");
        final Engine session=Tunnel.running;
        boolean unchanged=names==null;
        if(unchanged){
            names=new ArrayList<>();
            JSONArray saved=previous.getJSONArray("nodes");
            for(int i=0;i<saved.length();i++)names.add(saved.getString(i));
        }
        String id=previous==null?uuid():previous.getString("id");
        if(previous!=null&&invalidPicks(previous)>0)
            throw new Engine.Problem("原订阅的选点不完整，请先在自查中修复或重新预选");
        JSONObject picks=retainedPicks(previous,names);
        if(label.contains("://")||label.length()>60)label="";
        JSONObject p=Engine.obj("id",id,"name",label.isEmpty()?"我的订阅 "+(list().length()+1):label,
            "link",link,"blob",blobName,"sha256",digest,"chosen",picks,
            "nodes",new JSONArray(names),"time",System.currentTimeMillis());
        boolean metadata=info!=null&&!info.trim().isEmpty();
        if(metadata)for(String token:info.split(";")){
            String[] v=token.trim().split("=",2);
            if(v.length==2&&v[0].trim().matches("expire|upload|download|total")&&v[1].trim().matches("\\d{1,15}"))
                p.put(v[0].trim(),Long.parseLong(v[1].trim()));
        }
        inheritUsage(p,previous);
        final JSONObject before,next;
        synchronized(this){
            stable();
            before=db;
            next=new JSONObject(db.toString());
            JSONArray sources=next.getJSONArray("sources");
            if(previous==null&&sources.length()>=64)throw new Engine.Problem("请先删除不再使用的订阅");
            if(previous==null){sources.put(p);if(session==null)next.put("active",id);}
            else{
                if(previous!=find(id))throw new IOException();
                for(int i=0;i<sources.length();i++)if(id.equals(sources.getJSONObject(i).getString("id")))sources.put(i,p);
            }
        }
        if(unchanged){
            publish(before,next,session);
            return p;
        }
        File blob=new File(dir,p.getString("blob"));
        boolean live=session!=null&&id.equals(before.optString("active"));
        try{
            try{Files.move(stage.toPath(),blob.toPath(),StandardCopyOption.ATOMIC_MOVE,StandardCopyOption.REPLACE_EXISTING);}
            catch(java.nio.file.AtomicMoveNotSupportedException unsupported){
                Files.move(stage.toPath(),blob.toPath(),StandardCopyOption.REPLACE_EXISTING);
            }
            if(live)swap(session,raw,p,before,next);
            else publish(before,next,session);
        }
        catch(Exception e){
            if(!catalog.uncertain)blob.delete();
            throw e;
        }
        if(live)Tunnel.switched(session,p);
        if(previous!=null)try{new File(dir,previous.getString("blob")).delete();}catch(Exception ignored){}
        return p;
    }
}
