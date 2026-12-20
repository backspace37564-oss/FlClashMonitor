package io.routewatch.mobile;

import android.util.AtomicFile;
import org.json.JSONArray;
import org.json.JSONObject;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.security.MessageDigest;
import java.util.*;

/** App-private metadata and an explicit restore path. Unknown node files are never garbage. */
final class Catalog {
    private final File directory;
    private final AtomicFile index, backup;
    private final File marker;
    private byte[] expected, largeHash, conflictCopy, attempted;
    private long generation;
    interface Readback { byte[] read(AtomicFile file)throws IOException; }
    private final Readback confirm;
    volatile boolean locked, unsynced, uncertain;
    Catalog(File dir){this(dir,Catalog::bytes);}
    Catalog(File dir,Readback confirm){
        this.confirm=confirm;
        directory=dir;
        index=new AtomicFile(new File(dir,"index.json"));
        backup=new AtomicFile(new File(dir,"index.recovery.json"));
        marker=new File(dir,"write.pending");
    }
    static String digest(byte[] bytes)throws IOException {
        try{
            byte[] sum=MessageDigest.getInstance("SHA-256").digest(bytes);
            char[] digits="0123456789abcdef".toCharArray(),hex=new char[sum.length*2];
            for(int i=0;i<sum.length;i++){
                int v=sum[i]&255;
                hex[2*i]=digits[v>>4];hex[2*i+1]=digits[v&15];
            }
            return new String(hex);
        }catch(java.security.NoSuchAlgorithmException impossible){throw new IOException(impossible);}
    }
    private static FileInputStream input(AtomicFile file)throws IOException {
        try{return file.openRead();}
        catch(FileNotFoundException e){
            if(file.getBaseFile().exists()||new File(file.getBaseFile()+".bak").exists())throw e;
            return null;
        }
    }
    private static byte[] bytes(AtomicFile file)throws IOException {
        FileInputStream in=input(file);
        return in==null?null:Engine.bytes(in,Profiles.LIMIT);
    }
    // Damaged files may exceed the JSON limit. Never allocate their full length.
    private byte[] stream(AtomicFile file,boolean archive)throws IOException{
        MessageDigest hash;
        try{hash=MessageDigest.getInstance("SHA-256");}
        catch(java.security.NoSuchAlgorithmException e){throw new IOException(e);}
        try(FileInputStream in=input(file)){
            if(in==null)return null;
            File path=new File(directory,"saved-"+UUID.randomUUID()+".bak");
            try(FileOutputStream out=archive?new FileOutputStream(path):null){
                byte[] buf=new byte[16384];
                for(int n;(n=in.read(buf))!=-1;){
                    hash.update(buf,0,n);
                    if(out!=null)out.write(buf,0,n);
                }
                if(out!=null)out.getFD().sync();
            }
        }
        return hash.digest();
    }
    static JSONObject empty()throws Exception {
        return Engine.obj("sources",new JSONArray(),"active","");
    }
    private static JSONObject parse(byte[] data)throws Exception {
        JSONObject json=new JSONObject(new String(data,StandardCharsets.UTF_8));
        JSONArray rows=json.getJSONArray("sources");
        Set<String> ids=new HashSet<>(),blobs=new HashSet<>();
        if(rows.length()>64)throw new IOException();
        for(int i=0;i<rows.length();i++){
            JSONObject row=rows.getJSONObject(i);
            String id=row.getString("id"),blob=row.getString("blob");
            if(id.isEmpty()||!ids.add(id)||!blob.matches("[A-Za-z0-9_-]{1,96}\\.nodes")
                    ||!blobs.add(blob))throw new IOException();
            JSONArray nodes=row.getJSONArray("nodes");
            if(nodes.length()==0)throw new IOException();
            HashSet<String> names=new HashSet<>();
            for(int j=0;j<nodes.length();j++){
                Object n=nodes.get(j);
                if(!(n instanceof String)||((String)n).trim().isEmpty()||!names.add((String)n))throw new IOException();
            }
            // A broken chosen object can be repaired in place without losing the source.
            if(row.has("sha256")&&!row.getString("sha256").matches("[a-f0-9]{64}"))throw new IOException();
        }
        String active=json.getString("active");
        if(ids.isEmpty()?!active.isEmpty():!ids.contains(active))throw new IOException();
        return json;
    }
    JSONObject open()throws Exception {
        try{
            try{expected=bytes(index);}
            catch(Engine.Problem tooLarge){
                largeHash=stream(index,false);
                locked=true;
                return empty();
            }
            if(expected!=null){
                JSONObject loaded=parse(expected);
                generation=version(loaded);
                unsynced=marker.exists();
                if(!unsynced){
                    byte[] copy;
                    try{copy=bytes(backup);}
                    catch(Engine.Problem tooLarge){copy=null;}
                    if(copy==null)unsynced=true;
                    else if(!Arrays.equals(expected,copy)){
                        try{parse(copy);}
                        catch(Exception badCopy){unsynced=true;return loaded;}
                        conflictCopy=copy;
                        locked=true;
                        return empty();
                    }
                }
                return loaded;
            }
            File[] files=directory.listFiles((dir,name)->name.endsWith(".nodes"));
            if(files==null||files.length>0||bytes(backup)!=null||marker.exists())locked=true;
        }catch(Exception unreadable){locked=true;}
        return empty();
    }
    private static long version(JSONObject doc){
        Object n=doc.opt("catalogVersion");
        return n instanceof Long||n instanceof Integer?Math.max(0L,((Number)n).longValue()):0L;
    }
    private void unchanged()throws IOException{
        boolean same=largeHash!=null?Arrays.equals(largeHash,stream(index,false)):Arrays.equals(expected,bytes(index));
        if(!same||(conflictCopy!=null&&!Arrays.equals(conflictCopy,bytes(backup))))
            throw new Engine.Problem("订阅文件已改变，请重新打开应用再试");
    }
    private void write(AtomicFile file,byte[] data)throws IOException{
        FileOutputStream out=file.startWrite();
        try{
            out.write(data);out.getFD().sync();
            file.finishWrite(out);
        }catch(IOException|RuntimeException failure){file.failWrite(out);throw failure;}
        // Some Android versions only log rename errors in finishWrite.
        if(!Arrays.equals(data,file==index?confirm.read(file):bytes(file)))
            throw new IOException("Catalog write not confirmed");
    }
    // Repair only the replica. A retry must never publish a new primary.
    void resync()throws Exception{
        if(locked||expected==null)throw new Engine.Problem("请先恢复本机订阅目录");
        if(!unsynced)return;
        unchanged();
        byte[] copy;
        try{copy=bytes(backup);}
        catch(Engine.Problem oversized){copy=null;}
        if(!Arrays.equals(copy,expected)){
            JSONObject other=null;
            if(copy!=null)try{other=parse(copy);}catch(Exception invalid){/* Damaged replica. */}
            if(other!=null&&(!marker.exists()||version(other)>=generation))
                throw new Engine.Problem("恢复副本与当前目录冲突，已保留两份文件，请重新核对");
            unchanged();
            write(backup,expected);
        }
        unchanged();
        if(!marker.delete()&&marker.exists())throw new Engine.Problem("未能清除待同步标记，请重试");
        unsynced=false;
    }
    JSONObject recheck()throws Exception{
        if(!locked||!uncertain||attempted==null||!marker.exists())throw unknown();
        byte[] actual=bytes(index);
        boolean original=conflictCopy==null&&Arrays.equals(actual,expected);
        if(actual==null||(!original&&!Arrays.equals(actual,attempted)))throw unknown();
        JSONObject confirmed=parse(actual);
        expected=actual;
        generation=version(confirmed);
        attempted=largeHash=conflictCopy=null;
        unsynced=true;
        uncertain=locked=false;
        return confirmed;
    }
    void save(JSONObject next)throws Exception{
        if(locked)throw new Engine.Problem("请先恢复本机订阅目录");
        publish(next);
    }
    private void publish(JSONObject next)throws Exception {
        long base=Math.max(generation,version(next));
        if(base==Long.MAX_VALUE)throw new Engine.Problem("订阅目录版本异常，请保留原文件");
        JSONObject doc=new JSONObject();
        for(Iterator<String> it=next.keys();it.hasNext();){
            String key=it.next();
            doc.put(key,next.get(key));
        }
        doc.put("catalogVersion",base+1);
        byte[] data=doc.toString().getBytes(StandardCharsets.UTF_8);
        if(data.length>Profiles.LIMIT)throw new Engine.Problem("订阅目录过大，请先移除不用的订阅");
        parse(data);
        unchanged();
        boolean pending=marker.exists();
        try{
            try(FileOutputStream flag=new FileOutputStream(marker)){
                flag.write(1);flag.getFD().sync();
            }
            unchanged();
        }catch(Exception failure){
            if(!pending)marker.delete();
            throw failure;
        }
        attempted=data;
        uncertain=true;
        try{write(index,data);}
        catch(Exception failure){
            byte[] actual;
            try{actual=confirm.read(index);}
            catch(Exception unreadable){
                locked=unsynced=true;
                throw unknown();
            }
            if(!Arrays.equals(actual,data)){
                if(largeHash==null&&Arrays.equals(actual,expected)){
                    attempted=null;
                    uncertain=false;
                    if(!pending&&!marker.delete()&&marker.exists())unsynced=true;
                    throw failure;
                }
                locked=unsynced=true;
                throw unknown();
            }
        }
        generation=base+1;
        attempted=largeHash=conflictCopy=null;
        expected=data;locked=uncertain=false;
        // A failed secondary write is not a failed commit: the new blob is now live.
        try{
            write(backup,data);
            unsynced=!marker.delete()&&marker.exists();
        }catch(IOException|RuntimeException failed){unsynced=true;}
    }
    static Engine.Problem unknown(){
        return new Engine.Problem("无法确认订阅写入结果。已保留文件，请先重新核对主目录，仍失败时完全退出后重开");
    }
    JSONObject recover(Profiles profiles,boolean startEmpty)throws Exception{
        if(!locked)throw new Engine.Problem("订阅目录当前可用");
        if(uncertain)throw unknown();
        unchanged();
        byte[] raw=startEmpty?null:bytes(backup);
        JSONObject next;
        if(startEmpty){
            next=empty();
        }else{
            if(marker.exists()||raw==null)throw new Engine.Problem("没有已同步的目录副本。可保留旧文件另建空目录，再重新导入");
            try{
                next=parse(raw);
                if(conflictCopy!=null&&generation>version(next))next=parse(expected);
                JSONArray rows=next.getJSONArray("sources");
                for(int i=0;i<rows.length();i++)profiles.load(rows.getJSONObject(i));
            }catch(Exception bad){throw new Engine.Problem("副本不完整或节点文件已损坏。未更改原文件");}
        }
        stream(index,true);
        if(startEmpty||conflictCopy!=null)stream(backup,true);
        unchanged();
        publish(next);
        return next;
    }
}
