package io.routewatch.mobile;

import android.content.SharedPreferences;
import org.json.JSONArray;
import org.json.JSONObject;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.*;

/** Per-source favorites and in-memory measurements. One book for all five routes. */
final class NodeBook {
    static final String ORDER="nodes.order", COMPACT="nodes.compact", GROUP="nodes.group";
    static final String[] ORDERS={"订阅顺序","延迟优先","名称顺序"};
    static final long TTL=10*60*1000L;
    final ArrayList<String> names=new ArrayList<>();
    final ArrayList<String> sources=new ArrayList<>();
    private final Map<String,Integer> origin=new HashMap<>();
    private final ArrayList<String> searchNames=new ArrayList<>();
    private final Map<String,String> ids=new HashMap<>();
    private final SharedPreferences settings;
    private final Map<String,Long> times=new HashMap<>();
    private final Map<String,Integer> delays=new HashMap<>();
    private Set<String> stars=Collections.emptySet();
    private String id="",blob="";
    private Engine engine;
    int order;
    boolean compact, favoritesFirst;
    static final String FAVORITES_FIRST="nodes.favoriteFirst";

    NodeBook(SharedPreferences prefs){
        settings=prefs;
        order=Math.max(0,Math.min(ORDERS.length-1,prefs.getInt(ORDER,0)));
        compact=prefs.getBoolean(COMPACT,false);
        favoritesFirst=prefs.getBoolean(FAVORITES_FIRST,false);
    }
    boolean matches(JSONObject p,Engine session){
        return session==engine&&id.equals(p==null?"":p.optString("id"))
            &&blob.equals(p==null?"":p.optString("blob"));
    }
    boolean bind(JSONObject p,Engine session){
        if(matches(p,session))return false;
        engine=session;delays.clear();times.clear();
        String next=p==null?"":p.optString("blob");
        String owner=p==null?"":p.optString("id");
        if(!id.equals(owner)||!blob.equals(next)){
            id=owner;blob=next;
            names.clear();searchNames.clear();ids.clear();
            sources.clear();origin.clear();
            stars=new HashSet<>(settings.getStringSet(key(id),Collections.emptySet()));
            JSONArray a=p==null?null:p.optJSONArray("nodes");
            if(a!=null)for(int i=0;i<a.length();i++){
                String name=a.optString(i);
                if(!Engine.infoNode(name)){
                    names.add(name);
                    searchNames.add(name.toLowerCase(Locale.ROOT));
                }
            }
            JSONArray groups=p==null?null:p.optJSONArray("sourceGroups");
            if(groups!=null&&groups.length()<=64){
                int start=0;
                for(int i=0;i<groups.length();i++){
                    JSONObject g=groups.optJSONObject(i);
                    if(g==null||!Engine.validName(g.optString("name")))break;
                    int count=g.optInt("count");
                    if(count<1||count>names.size()-start)break;
                    sources.add(g.optString("name"));
                    for(int j=0;j<count;j++)origin.put(names.get(start++),i);
                }
                if(start!=names.size()||groups.length()!=sources.size()){sources.clear();origin.clear();}
            }
        }
        return true;
    }
    static String key(String id){return "nodes.stars."+id;}
    private String hash(String name){
        String token=ids.get(name);
        if(token==null){
            try{token=Catalog.digest((id+"\0"+name).getBytes(StandardCharsets.UTF_8));}
            catch(IOException unavailable){throw new IllegalStateException(unavailable);}
            ids.put(name,token);
        }
        return token;
    }
    boolean starred(String name){return !stars.isEmpty()&&stars.contains(hash(name));}
    void toggle(String name){
        if(id.isEmpty()||!names.contains(name))return;
        String token=hash(name);
        Set<String> next=new HashSet<>(stars);
        if(!next.remove(token))next.add(token);
        stars=next;
        settings.edit().putStringSet(key(id),next).apply();
    }
    void record(String name,int ms,long now){
        delays.put(name,ms);times.put(name,now);
    }
    boolean expire(long now){
        int old=times.size();
        for(Iterator<Map.Entry<String,Long>> it=times.entrySet().iterator();it.hasNext();){
            Map.Entry<String,Long> entry=it.next();
            if(now-entry.getValue()>=TTL){
                delays.remove(entry.getKey());it.remove();
            }
        }
        return times.size()!=old;
    }
    Integer delay(String name){return delays.get(name);}
    static String display(Integer ms){return ms==null?"未测":ms>0?ms+" ms":ms==0?"失败":"未确认";}
    static int probe(Engine engine,String name){
        try{return Math.max(0,engine.delay(name,4500));}
        catch(Engine.ResponseProblem e){return e.possibleProbeFailure()?0:-1;}
        catch(Exception bad){return -1;}
    }
    private int rank(String name){
        Integer ms=delays.get(name);
        return ms!=null&&ms>0?ms:ms==null?Integer.MAX_VALUE-1:Integer.MAX_VALUE;
    }
    List<String> filter(String input,boolean favoritesOnly){
        return filter(input,favoritesOnly,-1,null);
    }
    List<String> filter(String input,boolean favoritesOnly,int source,RoutePolicy policy){
        String[] words=input.trim().toLowerCase(Locale.ROOT).split("\\s+");
        List<String> visible=new ArrayList<>();
        outer:for(int i=0;i<names.size();i++){
            String name=names.get(i);
            if(source>=0&&!Integer.valueOf(source).equals(origin.get(name)))continue;
            if(policy!=null&&!policy.eligible(name))continue;
            if(favoritesOnly&&!starred(name))continue;
            String text=searchNames.get(i);
            for(String term:words)if(!text.contains(term))continue outer;
            visible.add(name);
        }
        if(order==1)visible.sort(Comparator.comparingInt(this::rank));
        if(order==2)visible.sort(String.CASE_INSENSITIVE_ORDER);
        // Stable: keep the chosen order within each section.
        if(favoritesFirst&&!favoritesOnly)visible.sort(Comparator.comparingInt(n->starred(n)?0:1));
        return visible;
    }
}
