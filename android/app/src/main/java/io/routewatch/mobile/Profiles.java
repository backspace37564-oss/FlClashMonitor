package io.routewatch.mobile;

import android.content.Context;
import org.json.JSONArray;
import org.json.JSONObject;
import java.io.*;
import java.net.*;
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
        dir=new File(ctx.getNoBackupFilesDir(),"sources");dir.mkdirs();
        cooldownFile=new File(dir,"cooldowns.json");
        catalog=new Catalog(dir);
        db=catalog.open();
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
            if(!catalog.uncertain)throw failure;
            Engine session=Tunnel.running;
            if(session!=null)Tunnel.rollbackFailed(session);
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
            if(!available.contains(value)){picks.put(key,initial);fixed++;}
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
        for(String key:Engine.KEYS){
            if("domestic".equals(key))continue;
            String value=previous==null?initial:previous.getJSONObject("chosen").getString(key);
            if(!names.contains(value))throw new Engine.Problem("订阅已移除选中的节点，已保留原订阅。可作为新订阅导入后重新选择");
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
            if(picks==null||!available.contains(picks.optString(key)))missing++;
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
        if(!allowed)throw new Engine.Problem("节点已被移除，请重新选择");
        if(expectedCurrent!=null&&!expectedCurrent.isEmpty()&&engine!=null
                &&!expectedCurrent.equals(engine.selected(key)))
            throw new Engine.Problem("线路已被手动更改，已取消自动切换");
        LinkedHashMap<String,String> old=new LinkedHashMap<>();
        try{
            for(String slot:Engine.KEYS){
                if("domestic".equals(slot)||(!"all".equals(key)&&!slot.equals(key)))continue;
                if(engine!=null){
                    String previous=engine.selected(slot);
                    if(!authorized.getAsBoolean()||p!=active()||engine!=Tunnel.running||Tunnel.busy
                            ||expectedCurrent!=null&&!expectedCurrent.isEmpty()&&!expectedCurrent.equals(previous))
                        throw new Engine.Problem("切换条件已变化");
                    if(!previous.equals(node)){
                        old.put(slot,previous);
                        engine.select(slot,node);
                    }
                }
            }
            synchronized(this){
                if(engine!=Tunnel.running||Tunnel.busy||p!=active()||!authorized.getAsBoolean())
                    throw new Engine.Problem("连接状态已改变");
                choose(p.getString("id"),key,node);
            }
        }catch(Exception ex){
            if(catalog.uncertain)throw Catalog.unknown();
            boolean restored=true;
            for(Map.Entry<String,String> item:old.entrySet()){
                try{engine.select(item.getKey(),item.getValue());}
                catch(Exception failed){restored=false;}
            }
            if(!restored){
                if(engine==Tunnel.running)unsafe.run();
                throw new Engine.Problem("未能还原全部线路，已停止 VPN，请重连");
            }
            throw new Engine.Problem("切换未完成，已保留原来的选择");
        }
    }

    byte[] load(JSONObject p)throws Exception{
        String key=p.getString("blob");
        if(!key.matches("[A-Za-z0-9_-]{1,96}\\.nodes"))throw new Engine.Problem("订阅文件名无效");
        File file=new File(dir,key);
        if(!file.isFile()||Files.isSymbolicLink(file.toPath()))throw new Engine.Problem("缺少本机订阅文件，请更新订阅");
        byte[] raw=Engine.bytes(new FileInputStream(file),LIMIT);
        if(raw.length<8||(p.has("sha256")&&!Catalog.digest(raw).equals(p.optString("sha256"))))
            throw new Engine.Problem("订阅文件校验失败，请更新订阅或重新导入");
        return raw;
    }
    private static String uuid(){return UUID.randomUUID().toString();}
    static String checked(String link)throws Exception{
        try {
            URI u=new URI(link);
            if("https".equalsIgnoreCase(u.getScheme())&&u.getHost()!=null&&u.getUserInfo()==null&&u.getFragment()==null)return link;
        }catch(Exception ignored){}
        throw new Engine.Problem("请粘贴完整的 HTTPS 订阅链接");
    }
    static String extractLink(String text){
        if(text==null)return "";
        Matcher m=HTTPS_LINK.matcher(text);
        while(m.find()){
            String candidate=m.group();
            while(!candidate.isEmpty()&&".,;)]}，。；）】".indexOf(candidate.charAt(candidate.length()-1))>=0)
                candidate=candidate.substring(0,candidate.length()-1);
            try{return checked(candidate);}catch(Exception ignored){}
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
    JSONObject download(Context c,String label,String link,JSONObject previous)throws Exception{
        stable();
        if(catalog.locked)throw new Engine.Problem("请先恢复本机订阅目录");
        String clean=checked(link.trim());checkCooldown(clean);
        URL url=new URL(clean);
        byte[] data=null;String info=null;
        try{
            for(int i=0;i<4;i++){
                HttpURLConnection http=(HttpURLConnection)url.openConnection(Proxy.NO_PROXY);
                try {
                    http.setInstanceFollowRedirects(false);http.setUseCaches(false);
                    http.setConnectTimeout(9000);http.setReadTimeout(15000);
                    http.setRequestProperty("User-Agent","clash.meta/1.19.34");
                    http.setRequestProperty("Accept-Encoding","identity");
                    int status=http.getResponseCode();
                    if(status>=300&&status<400){
                        String location=http.getHeaderField("Location");
                        if(location==null)break;
                        url=new URL(checked(new URL(url,location).toString()));continue;
                    }
                    if(status==429){
                        long wait=retryDelay(http.getHeaderField("Retry-After"),60);
                        coolDown(clean,wait);
                        throw new Engine.Problem("订阅服务器请求过频，请在 "+wait+" 秒后重试");
                    }
                    if(status>=500){
                        long wait=retryDelay(http.getHeaderField("Retry-After"),30);
                        coolDown(clean,wait);
                        throw new Engine.Problem("订阅服务器暂时异常（HTTP "+status+"），请稍后重试");
                    }
                    if(status!=200){
                        String reason=(status==401||status==403)?"请检查订阅权限或有效期":
                                      (status==404||status==410)?"请确认订阅链接是否已更换":"请检查链接或有效期";
                        throw new Engine.Problem("订阅服务器返回 HTTP "+status+"，"+reason);
                    }
                    InputStream body=http.getInputStream();
                    if("gzip".equalsIgnoreCase(http.getContentEncoding()))body=new java.util.zip.GZIPInputStream(body);
                    data=Engine.bytes(body,LIMIT);
                    info=http.getHeaderField("Subscription-Userinfo");
                    clearCooldown(clean);
                    break;
                }finally{http.disconnect();}
            }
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
        return add(c,label,clean,info,data,previous);
    }
    JSONObject add(Context c,String label,String link,String info,byte[] raw,JSONObject previous)throws Exception{
        stable();
        if(catalog.locked)throw new Engine.Problem("请先恢复本机订阅目录");
        final Engine session=Tunnel.running;
        if(catalog.locked)throw new Engine.Problem("请先恢复本机订阅目录");
        if(raw.length<8||raw.length>LIMIT)throw new Engine.Problem("文件为空或超过 8 MB");
        boolean unchanged=false;
        if(previous!=null&&link.equals(previous.optString("link"))){
            try{unchanged=Arrays.equals(raw,load(previous));}
            catch(IOException missing){/* Rebuild a missing or damaged blob from a valid update. */}
        }
        List<String> names;
        if(unchanged){
            names=new ArrayList<>();
            JSONArray saved=previous.getJSONArray("nodes");
            for(int i=0;i<saved.length();i++)names.add(saved.getString(i));
        }else{
            try(Engine verify=new Engine(c)){verify.open(c,raw,null);names=verify.names;}
        }
        String id=previous==null?uuid():previous.getString("id");
        if(previous!=null&&invalidPicks(previous)>0)
            throw new Engine.Problem("原订阅的选点不完整，请先在自查中修复或重新预选");
        JSONObject picks=retainedPicks(previous,names);
        if(label.contains("://")||label.length()>60)label="";
        JSONObject p=Engine.obj("id",id,"name",label.isEmpty()?"我的订阅 "+(list().length()+1):label,
            "link",link,"blob",uuid()+".nodes","sha256",Catalog.digest(raw),"chosen",picks,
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
            p.put("blob",previous.getString("blob"));
            publish(before,next,session);
            return p;
        }
        File blob=new File(dir,p.getString("blob"));
        File stage=new File(dir,blob.getName()+".tmp-"+uuid());
        boolean live=session!=null&&id.equals(before.optString("active"));
        try{
            try(FileOutputStream disk=new FileOutputStream(stage)){
                disk.write(raw);disk.getFD().sync();
            }
            try{Files.move(stage.toPath(),blob.toPath(),StandardCopyOption.ATOMIC_MOVE,StandardCopyOption.REPLACE_EXISTING);}
            catch(java.nio.file.AtomicMoveNotSupportedException unsupported){
                Files.move(stage.toPath(),blob.toPath(),StandardCopyOption.REPLACE_EXISTING);
            }
            if(live)swap(session,raw,p,before,next);
            else publish(before,next,session);
        }
        catch(Exception e){
            stage.delete();
            if(!catalog.uncertain)blob.delete();
            throw e;
        }
        if(live)Tunnel.switched(session,p);
        if(previous!=null)try{new File(dir,previous.getString("blob")).delete();}catch(Exception ignored){}
        return p;
    }
}
