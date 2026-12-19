package io.routewatch.mobile;

import android.content.Context;
import android.util.AtomicFile;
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
    private final AtomicFile index;
    private final File cooldownFile;
    private final Map<String,Long> cooldowns=new HashMap<>();
    private JSONObject db;
    private Profiles(Context ctx)throws Exception{
        dir=new File(ctx.getNoBackupFilesDir(),"sources");dir.mkdirs();
        cooldownFile=new File(dir,"cooldowns.json");
        index=new AtomicFile(new File(dir,"index.json"));
        boolean indexLoaded=false;
        try{db=new JSONObject(Engine.text(index.openRead(),8*1024*1024));indexLoaded=true;}
        catch(FileNotFoundException e){db=Engine.obj("sources",new JSONArray(),"active","");}
        try{
            JSONObject saved=new JSONObject(Engine.text(new FileInputStream(cooldownFile),65536));
            long now=System.currentTimeMillis();
            for(Iterator<String> it=saved.keys();it.hasNext();){
                String key=it.next();long until=saved.optLong(key,0);
                if(until>now)cooldowns.put(key,until);
            }
        }catch(Exception ignored){}
        Set<String> keep=new HashSet<>();
        for(int i=0;i<list().length();i++)keep.add(list().getJSONObject(i).getString("blob"));
        File[] files=dir.listFiles();
        if(indexLoaded&&files!=null)for(File f:files)
            if((f.getName().endsWith(".nodes")||f.getName().contains(".nodes.tmp-"))
                    &&!keep.contains(f.getName()))f.delete();
        for(File f:files==null?new File[0]:files)
            if(f.getName().startsWith("cooldowns.json.tmp-"))f.delete();
        File[] stale=ctx.getCacheDir().listFiles();
        if(stale!=null)for(File f:stale)if(f.getName().startsWith("core-")) Engine.erase(f);
    }
    private static Profiles singleton;
    static synchronized Profiles get(Context ctx)throws Exception{
        if(singleton==null)singleton=new Profiles(ctx);
        return singleton;
    }
    private void commit(JSONObject next)throws Exception{
        if(next.toString().getBytes("UTF-8").length>LIMIT)throw new Engine.Problem("订阅目录过大，请先删除不用的订阅");
        FileOutputStream f=index.startWrite();
        try {f.write(next.toString().getBytes("UTF-8"));index.finishWrite(f);}
        catch(Exception ex){index.failWrite(f);throw ex;}
        db=next;
        revision++;
    }
    synchronized JSONArray list(){return db.optJSONArray("sources");}
    synchronized JSONObject active(){return find(db.optString("active"));}
    synchronized JSONObject find(String id){
        for(int i=0;i<list().length();i++)if(id.equals(list().optJSONObject(i).optString("id")))return list().optJSONObject(i);
        return null;
    }
    private static void editable()throws Engine.Problem{
        if(Tunnel.busy||Tunnel.running!=null)throw new Engine.Problem("请先断开 VPN，再更改订阅");
    }
    synchronized void use(String id)throws Exception{
        editable();
        JSONObject item=find(id);
        if(item==null)throw new IOException();
        File blob=new File(dir,item.getString("blob"));
        if(!blob.isFile()||blob.length()<8)throw new Engine.Problem("订阅文件缺失或已损坏，请更新订阅或重新导入");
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
        session.swap(load(item),item,()->publish(before,next,session));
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
        if(id.equals(db.optString("active")))next.put("active",sources.length()==0?"":sources.getJSONObject(0).getString("id"));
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
        JSONObject picks=target.getJSONObject("chosen");int fixed=0;
        for(String key:Engine.KEYS){
            if("domestic".equals(key))continue;
            String value=picks.optString(key,"");
            if(!available.contains(value)){picks.put(key,initial);fixed++;}
        }
        if(fixed>0)commit(next);
        return fixed;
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
                    old.put(slot,engine.selected(slot));engine.select(slot,node);
                }
            }
            if(engine!=Tunnel.running||Tunnel.busy)throw new Engine.Problem("连接状态已改变");
            choose(p.getString("id"),key,node);
        }catch(Exception ex){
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
        return Engine.bytes(new FileInputStream(new File(dir,p.getString("blob"))),LIMIT);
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
        final Engine session=Tunnel.running;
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
        JSONObject picks=previous==null?new JSONObject():previous.getJSONObject("chosen");
        for(Iterator<String> it=picks.keys();it.hasNext();){
            if(!names.contains(picks.getString(it.next())))throw new Engine.Problem("订阅已移除选中的节点，已保留原订阅。可作为新订阅导入后重新选择");
        }
        if(previous==null){
            String initial=Engine.firstUsableNode(names);
            for(String key:Engine.KEYS)if(!"domestic".equals(key))picks.put(key,initial);
        }
        if(label.contains("://")||label.length()>60)label="";
        JSONObject p=Engine.obj("id",id,"name",label.isEmpty()?"我的订阅 "+(list().length()+1):label,
            "link",link,"blob",uuid()+".nodes","chosen",picks,"nodes",new JSONArray(names),"time",System.currentTimeMillis());
        boolean metadata=info!=null&&!info.trim().isEmpty();
        if(metadata)for(String token:info.split(";")){
            String[] v=token.trim().split("=",2);
            if(v.length==2&&v[0].trim().matches("expire|upload|download|total")&&v[1].trim().matches("\\d{1,15}"))
                p.put(v[0].trim(),Long.parseLong(v[1].trim()));
        }else if(previous!=null)for(String key:new String[]{"expire","upload","download","total"}){
            long value=previous.optLong(key,0);
            if(value>0)p.put(key,value);
        }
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
            Files.write(stage.toPath(),raw);
            try{Files.move(stage.toPath(),blob.toPath(),StandardCopyOption.ATOMIC_MOVE,StandardCopyOption.REPLACE_EXISTING);}
            catch(java.nio.file.AtomicMoveNotSupportedException unsupported){
                Files.move(stage.toPath(),blob.toPath(),StandardCopyOption.REPLACE_EXISTING);
            }
            if(live)session.swap(raw,p,()->publish(before,next,session));
            else publish(before,next,session);
        }
        catch(Exception e){stage.delete();blob.delete();throw e;}
        if(live)Tunnel.switched(session,p);
        if(previous!=null)try{new File(dir,previous.getString("blob")).delete();}catch(Exception ignored){}
        return p;
    }
}
