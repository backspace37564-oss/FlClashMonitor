package io.routewatch.mobile;

import org.json.JSONArray;
import org.json.JSONObject;
import java.io.File;
import java.io.IOException;
import java.net.URLEncoder;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.util.*;

/** Keep the VPN and old TCP sessions alive while validating an inactive node list.
 * Calls originate on Tunnel.worker. No network call runs with the UI's DB lock held. */
final class LiveNodes {
    interface Api {
        JSONObject call(String path,String method,JSONObject body,int timeout) throws Exception;
    }
    interface Commit { void save() throws Exception; }
    private final Api api;
    private final File home;
    private final JSONObject groups;
    private final String probe;
    private final String[] keys;
    private volatile int active;
    private static final String[] STORE={"nodes","reserve"};
    private static final String[] TAG={"RW-A:","RW-B:"};
    private static final String[] TEST={"RW-test-A","RW-test-B"};

    LiveNodes(Api api,File home,JSONObject groups,String[] keys,String probe){
        this.api=api;this.home=home;this.groups=groups;this.keys=keys;this.probe=probe;
    }

    private static String path(String s)throws Exception{
        return URLEncoder.encode(s,"UTF-8").replace("+","%20");
    }
    private JSONObject get(String p)throws Exception{return api.call(p,"GET",null,2500);}
    void prepare(JSONObject cfg,JSONArray selectors)throws Exception{
        JSONObject providers=cfg.getJSONObject("proxy-providers");
        JSONObject template=providers.getJSONObject("nodes");
        for(int i=0;i<selectors.length();i++)selectors.getJSONObject(i).put("use",new JSONArray(Arrays.asList(STORE)));
        for(int i=0;i<2;i++){
            providers.put(STORE[i],new JSONObject(template.toString()).put("path","./"+STORE[i]+".yaml")
                    .put("override",new JSONObject().put("additional-prefix",TAG[i])));
            selectors.put(new JSONObject().put("name",TEST[i]).put("type","select").put("hidden",true)
                    .put("use",new JSONArray().put(STORE[i])));
        }
        clear(1);
    }
    private void clear(int bank)throws IOException{
        Files.write(new File(home,STORE[bank]+".yaml").toPath(),
            "proxies:\n - {name: idle, type: http, server: 127.0.0.1, port: 1}\n".getBytes("UTF-8"));
    }
    private static String logical(String name,int bank){
        return name.startsWith(TAG[bank])?name.substring(TAG[bank].length()):"";
    }
    String logical(String name){return logical(name,active);}
    boolean loaded(JSONObject table,Collection<String> names,int bank)throws Exception{
        if(names.isEmpty())return false;
        for(String key:keys){
            if("domestic".equals(key))continue;
            JSONObject group=table.optJSONObject(groups.getString(key));
            JSONArray members=group==null?null:group.optJSONArray("all");
            if(members==null)return false;
            Set<String> available=new HashSet<>();
            for(int i=0;i<members.length();i++)available.add(members.optString(i));
            for(String name:names)if(!available.contains(TAG[bank]+name))return false;
        }
        return true;
    }
    private String selectedRaw(String key)throws Exception{
        return get("/proxies/"+path(groups.getString(key))).getString("now");
    }
    String selected(String key)throws Exception{return logical(selectedRaw(key));}
    private void set(String key,String value)throws Exception{
        api.call("/proxies/"+path(groups.getString(key)),"PUT",new JSONObject().put("name",value),2500);
        if(!value.equals(selectedRaw(key)))throw new IOException("selection mismatch");
    }
    void select(String key,String name)throws Exception{set(key,TAG[active]+name);}
    int delay(String node,int timeout)throws Exception{
        return delay(active,node,timeout);
    }
    private int delay(int bank,String node,int timeout)throws Exception{
        return api.call("/providers/proxies/"+STORE[bank]+"/"+path(TAG[bank]+node)+
            "/healthcheck?timeout="+timeout+"&url="+path(probe),"GET",null,timeout+1200).getInt("delay");
    }
    Map<String,Integer> delays(int timeout)throws Exception{return delays(active,timeout);}
    private Map<String,Integer> delays(int bank,int timeout)throws Exception{
        JSONObject raw=api.call("/group/"+TEST[bank]+"/delay?timeout="+timeout+"&url="+path(probe),
                                  "GET",null,timeout+1500);
        Map<String,Integer> result=new LinkedHashMap<>();
        for(Iterator<String> it=raw.keys();it.hasNext();){
            String key=it.next(),name=logical(key,bank);
            int ms=raw.optInt(key,0);
            if(!name.isEmpty()&&ms>0)result.put(name,ms);
        }
        return result;
    }

    void swap(byte[] raw,List<String> expected,JSONObject chosen,Commit commit,Runnable unsafe)throws Exception{
        try{
            install(raw,expected,chosen,commit,unsafe);
        }finally{
            // The next provider update always writes a fresh copy. Clear the
            // inactive plaintext file after both success and failed validation.
            try{clear(1-active);}catch(IOException ignored){}
            new File(home,"next.tmp").delete();
        }
    }
    private void install(byte[] raw,List<String> expected,JSONObject chosen,Commit commit,Runnable unsafe)throws Exception{
        int next=1-active;
        File pending=new File(home,"next.tmp");
        Files.write(pending.toPath(),raw);
        Files.move(pending.toPath(),new File(home,STORE[next]+".yaml").toPath(),
                   StandardCopyOption.ATOMIC_MOVE,StandardCopyOption.REPLACE_EXISTING);
        api.call("/providers/proxies/"+STORE[next],"PUT",null,5000);
        long deadline=System.nanoTime()+2_000_000_000L;
        List<String> names=new ArrayList<>();
        for(;;){
            JSONObject table=get("/proxies").getJSONObject("proxies");
            JSONObject test=table.optJSONObject(TEST[next]);
            JSONArray staged=test==null?null:test.optJSONArray("all");
            names.clear();
            if(staged!=null)for(int i=0;i<staged.length();i++)names.add(logical(staged.getString(i),next));
            if(expected.equals(names)&&loaded(table,names,next))break;
            if(System.nanoTime()>=deadline)throw new IOException("provider contents changed");
            Thread.sleep(75);
        }
        // Verify only distinct destinations in use, even for a 3500-node subscription.
        Set<String> checked=new HashSet<>();
        Map<String,String> old=new LinkedHashMap<>();
        for(String key:keys){
            if("domestic".equals(key))continue;
            String node=chosen.getString(key);
            if(!names.contains(node)||(checked.add(node)&&delay(next,node,4500)<=0))
                throw new IOException("selected node unavailable");
            String value=selectedRaw(key);
            if(logical(value).isEmpty())throw new IOException("missing selection");
            old.put(key,value);
        }
        List<String> changed=new ArrayList<>();
        int previous=active;
        try{
            for(String key:old.keySet()){
                if(!old.get(key).equals(selectedRaw(key)))throw new IOException("concurrent selection");
                changed.add(key);
                set(key,TAG[next]+chosen.getString(key));
            }
            active=next;
            commit.save();
        }catch(Exception failure){
            active=previous;
            boolean ok=true;
            Collections.reverse(changed);
            for(String key:changed){
                try{set(key,old.get(key));}catch(Exception ignored){ok=false;}
            }
            if(!ok)unsafe.run();
            throw failure;
        }
    }
}
