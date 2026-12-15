package io.routewatch.mobile;

import android.content.Context;
import android.util.AtomicFile;
import org.json.JSONArray;
import org.json.JSONObject;
import java.io.*;
import java.net.*;
import java.nio.file.Files;
import java.util.*;

final class Profiles {
    static final int LIMIT=8*1024*1024;
    final File dir;
    private final AtomicFile index;
    private JSONObject db;
    private Profiles(Context ctx)throws Exception{
        dir=new File(ctx.getNoBackupFilesDir(),"sources");dir.mkdirs();
        index=new AtomicFile(new File(dir,"index.json"));
        try{db=new JSONObject(Engine.text(index.openRead(),8*1024*1024));}
        catch(FileNotFoundException e){db=Engine.obj("sources",new JSONArray(),"active","");}
        Set<String> keep=new HashSet<>();
        for(int i=0;i<list().length();i++)keep.add(list().getJSONObject(i).getString("blob"));
        File[] files=dir.listFiles();
        if(files!=null)for(File f:files)if(f.getName().endsWith(".nodes")&&!keep.contains(f.getName()))f.delete();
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
        if(find(id)==null)throw new IOException();
        commit(new JSONObject(db.toString()).put("active",id));
    }
    synchronized void remove(String id)throws Exception{
        editable();
        JSONObject next=new JSONObject(db.toString()),old=find(id);
        if(old==null)return;
        JSONArray sources=next.getJSONArray("sources");
        for(int i=0;i<sources.length();i++)if(id.equals(sources.getJSONObject(i).getString("id"))){sources.remove(i);break;}
        if(id.equals(db.optString("active")))next.put("active",sources.length()==0?"":sources.getJSONObject(0).getString("id"));
        commit(next);new File(dir,old.getString("blob")).delete();
    }
    synchronized void choose(String id,String key,String node)throws Exception{
        JSONObject next=new JSONObject(db.toString());
        JSONArray sources=next.getJSONArray("sources");
        for(int i=0;i<sources.length();i++){
            JSONObject p=sources.getJSONObject(i);
            if(id.equals(p.getString("id"))){
                if("all".equals(key)){
                    for(String k:Engine.KEYS)if(!"domestic".equals(k))p.getJSONObject("chosen").put(k,node);
                }else p.getJSONObject("chosen").put(key,node);
                commit(next);return;
            }
        }
        throw new IOException();
    }
    // Apply all selected groups as a transaction. Publish new labels only after
    // the local controller has acknowledged each target. A failed rollback is
    // signaled to the service, which then releases the VPN instead of lying.
    void route(Engine engine,JSONObject p,String key,String node,Runnable unsafe)throws Exception{
        if(engine!=Tunnel.running||Tunnel.busy||(engine!=null&&!p.optString("id").equals(Tunnel.runningId)))
            throw new Engine.Problem("连接状态已改变，请重新选择");
        if(p!=active()||"domestic".equals(key)||(!"all".equals(key)&&!Arrays.asList(Engine.KEYS).contains(key)))throw new Engine.Problem("订阅已切换，请重试");
        boolean allowed=false;
        JSONArray nodes=p.getJSONArray("nodes");
        for(int i=0;i<nodes.length();i++)if(node.equals(nodes.getString(i)))allowed=true;
        if(!allowed)throw new Engine.Problem("节点已被移除，请重新选择");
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
    JSONObject download(Context c,String label,String link,JSONObject previous)throws Exception{
        editable();
        URL url=new URL(checked(link.trim()));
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
                if(status!=200)throw new Engine.Problem("订阅服务器返回 "+status+"，请检查链接或有效期");
                InputStream body=http.getInputStream();
                if("gzip".equalsIgnoreCase(http.getContentEncoding()))body=new java.util.zip.GZIPInputStream(body);
                byte[] data=Engine.bytes(body,LIMIT);
                return add(c,label,link.trim(),http.getHeaderField("Subscription-Userinfo"),data,previous);
            }finally{http.disconnect();}
        }
        throw new Engine.Problem("订阅链接重定向过多，请换用原始地址");
    }
    JSONObject add(Context c,String label,String link,String info,byte[] raw,JSONObject previous)throws Exception{
        editable();
        if(raw.length<8||raw.length>LIMIT)throw new Engine.Problem("文件为空或超过 8 MB");
        List<String> names;
        try(Engine verify=new Engine(c)){verify.open(c,raw,null);names=verify.names;}
        String id=previous==null?uuid():previous.getString("id");
        JSONObject picks=previous==null?new JSONObject():previous.getJSONObject("chosen");
        for(Iterator<String> it=picks.keys();it.hasNext();){
            if(!names.contains(picks.getString(it.next())))throw new Engine.Problem("订阅已移除选中的节点，已保留原订阅。可作为新订阅导入后重新选择");
        }
        if(previous==null){
            String initial=names.get(0);
            for(String n:names)if(!n.matches(".*(剩余流量|过期时间|到期时间|距离下次|重置时间|套餐到期|官网地址|订阅到期).*")){
                initial=n;break;
            }
            for(String key:Engine.KEYS)if(!"domestic".equals(key))picks.put(key,initial);
        }
        if(label.contains("://")||label.length()>60)label="";
        JSONObject p=Engine.obj("id",id,"name",label.isEmpty()?"我的订阅 "+(list().length()+1):label,
            "link",link,"blob",uuid()+".nodes","chosen",picks,"nodes",new JSONArray(names),"time",System.currentTimeMillis());
        if(info!=null)for(String token:info.split(";")){
            String[] v=token.trim().split("=");
            if(v.length==2&&v[0].matches("expire|upload|download|total")&&v[1].matches("\\d{1,15}"))p.put(v[0],Long.parseLong(v[1]));
        }
        synchronized(this){
            editable();
            JSONObject next=new JSONObject(db.toString());
            JSONArray sources=next.getJSONArray("sources");
            if(previous==null&&sources.length()>=64)throw new Engine.Problem("请先删除不再使用的订阅");
            if(previous==null){sources.put(p);next.put("active",id);}
            else{
                if(previous!=find(id))throw new IOException();
                for(int i=0;i<sources.length();i++)if(id.equals(sources.getJSONObject(i).getString("id")))sources.put(i,p);
            }
            File blob=new File(dir,p.getString("blob"));
            try{Files.write(blob.toPath(),raw);commit(next);}
            catch(Exception e){blob.delete();throw e;}
            if(previous!=null)new File(dir,previous.getString("blob")).delete();
        }
        return p;
    }
}
