package io.routewatch.mobile;

import android.content.SharedPreferences;
import org.json.JSONArray;
import org.json.JSONObject;
import java.text.Normalizer;
import java.util.*;
import java.util.regex.Pattern;

/** One source and one selector. Changing mode never narrows the saved region set. */
final class RoutePolicy {
    static final String THRESHOLD="阈值切换", STABLE="稳住 IP", SPEED="速度优先";
    static final String[] MODES={THRESHOLD,STABLE,SPEED};
    static final int LIMIT_MS=1500, SPEED_DELTA_MS=80;
    final String mode;
    final Set<String> regions;
    private final Map<String,String> nodes;

    private RoutePolicy(String mode,Set<String> regions,Map<String,String> nodes){
        this.mode=mode;
        this.regions=Collections.unmodifiableSet(regions);
        this.nodes=nodes;
    }

    private static String scope(JSONObject profile,String key){
        String id=profile.optString("id");
        if(id.isEmpty()||"domestic".equals(key)||!Arrays.asList(Engine.KEYS).contains(key))
            throw new IllegalArgumentException("Invalid route");
        return "policy."+id+"."+key+".";
    }
    private static Map<String,String> members(JSONObject profile){
        Map<String,String> result=new LinkedHashMap<>();
        JSONArray names=profile.optJSONArray("nodes");
        if(names!=null)for(int i=0;i<names.length();i++){
            String node=names.optString(i);
            if(Engine.validName(node)&&!Engine.infoNode(node))result.put(node,region(node));
        }
        return result;
    }
    static Set<String> available(JSONObject p){
        return new TreeSet<>(members(p).values());
    }
    static boolean cleared(SharedPreferences prefs,JSONObject p,String key){
        try{
            Set<String> selected=prefs.getStringSet(scope(p,key)+"regions",null);
            return selected!=null&&selected.isEmpty();
        }catch(ClassCastException invalid){return true;}
    }
    static RoutePolicy read(SharedPreferences prefs,JSONObject p,String key){
        String prefix=scope(p,key);
        Map<String,String> nodes=members(p);
        String mode;
        Set<String> selected;
        try{
            mode=prefs.getString(prefix+"mode",STABLE);
            selected=prefs.getStringSet(prefix+"regions",null);
        }catch(ClassCastException invalid){
            return new RoutePolicy(STABLE,Collections.emptySet(),nodes);
        }
        // Missing means the legacy unrestricted pool. Explicitly empty means no failover.
        Set<String> regions=new TreeSet<>(nodes.values());
        if(selected!=null)regions.retainAll(selected);
        if(!Arrays.asList(MODES).contains(mode)){regions.clear();mode=STABLE;}
        return new RoutePolicy(mode,regions,nodes);
    }
    static void save(SharedPreferences prefs,JSONObject p,String key,String mode,Set<String> regions){
        String prefix=scope(p,key);
        if(!Arrays.asList(MODES).contains(mode)||!available(p).containsAll(regions))
            throw new IllegalArgumentException("Invalid route policy");
        prefs.edit().putString(prefix+"mode",mode)
            .putStringSet(prefix+"regions",new HashSet<>(regions)).apply();
        Tunnel.policyChanged();
    }

    boolean healthy(int ms){return ms>0&&(!THRESHOLD.equals(mode)||ms<=LIMIT_MS);}
    static String unrestrictedReplacement(Map<String,Integer> delays,String current){
        if(!Engine.validName(current))return null;
        Map<String,String> nodes=new LinkedHashMap<>();
        nodes.put(current,region(current));
        for(String node:delays.keySet()){
            if(Engine.validName(node)&&!Engine.infoNode(node))nodes.put(node,region(node));
        }
        return new RoutePolicy(STABLE,new HashSet<>(nodes.values()),nodes).replacement(delays,current,0,0);
    }
    boolean eligible(String name){return nodes.containsKey(name)&&regions.contains(nodes.get(name));}
    boolean needsCandidates(String current,int first,int second){
        if(regions.isEmpty()||!nodes.containsKey(current)||first<0||second<0)return false;
        if(!healthy(first)&&!healthy(second))return true;
        return SPEED.equals(mode)||(!STABLE.equals(mode)&&!eligible(current));
    }
    // Negative is inconclusive. Zero denotes a confirmed failed probe. A fresh
    // positive measurement of the current route also vetoes a stale failure.
    String replacement(Map<String,Integer> delays,String current,int first,int second){
        if(!needsCandidates(current,first,second))return null;
        int present=healthy(second)?second:first;
        Integer fresh=delays.get(current);
        if(fresh!=null&&healthy(fresh))present=fresh;
        boolean stable=STABLE.equals(mode);
        if(healthy(present)&&(stable||eligible(current)&&!SPEED.equals(mode)))return null;
        String best=null;
        boolean sameRegion=false;
        int score=Integer.MAX_VALUE;
        for(Map.Entry<String,String> entry:nodes.entrySet()){
            String node=entry.getKey();
            if(node.equals(current)||!regions.contains(entry.getValue()))continue;
            Integer ms=delays.get(node);
            if(ms==null||!healthy(ms))continue;
            boolean same=stable&&entry.getValue().equals(nodes.get(current));
            if(best==null||(same&&!sameRegion)||(same==sameRegion&&ms<score)){
                best=node;score=ms;sameRegion=same;
            }
        }
        if(best!=null&&SPEED.equals(mode)&&healthy(present)&&eligible(current)
                &&present-score<SPEED_DELTA_MS)return null;
        return best;
    }

    // Match the desktop name_region order. A flag wins over city/code aliases.
    private static final Map<String,String> AREA=new HashMap<>();
    private static final Map<Pattern,String> ALIASES=new LinkedHashMap<>();
    private static void aliases(String code,String words){
        String area=words.substring(0,words.indexOf('|'));
        AREA.put(code,area);
        StringJoiner ascii=new StringJoiner("|"),nonAscii=new StringJoiner("|");
        ascii.add(code);
        for(String word:words.split("\\|")){
            (word.chars().allMatch(c->c<128)?ascii:nonAscii).add(word);
        }
        ALIASES.put(Pattern.compile("(?<![a-z])(?:"+ascii+")(?![a-z])|"+nonAscii,
            Pattern.CASE_INSENSITIVE|Pattern.UNICODE_CASE),area);
    }
    static {
        aliases("HK","香港|Hong ?Kong|HKG");
        aliases("JP","日本|东京|東京|大阪|横滨|札幌|名古屋|福冈|Japan|Tokyo|Osaka|NRT|KIX");
        aliases("US","美国|美國|洛杉矶|洛杉磯|圣何塞|USA|U\\.S\\.A\\.?|U\\.S\\.|America|United ?States|Los ?Angeles|San ?Jose|LAX|SJC|纽约|西雅图|硅谷|达拉斯|芝加哥|弗吉尼亚|New ?York|Seattle|Silicon ?Valley|Dallas|Chicago|Virginia|俄勒冈|俄勒岡|俄勒崗|Oregon|波特兰|Portland|PDX|NYC|SEA|DFW|ORD");
        aliases("SG","新加坡|狮城|Singapore|SIN");
        aliases("TW","台湾|台灣|台北|臺北|高雄|Taiwan|Taipei|TPE");
        aliases("KR","韩国|韓國|首尔|首爾|Korea|Seoul|ICN");
        aliases("GB","英国|英國|伦敦|倫敦|UK|U\\.K\\.|United ?Kingdom|Britain|London|LHR");
        aliases("DE","德国|德國|法兰克福|法蘭克福|慕尼黑|柏林|Germany|Frankfurt|FRA");
        aliases("IN","印度|India|Mumbai|BOM");
        aliases("CA","加拿大|多伦多|溫哥華|温哥华|Canada|Toronto|Vancouver|YYZ|YVR");
        aliases("AU","澳大利亚|澳洲|悉尼|墨尔本|Australia|Sydney|Melbourne");
        aliases("FR","法国|法國|巴黎|France|Paris");
        aliases("NL","荷兰|荷蘭|阿姆斯特丹|Netherlands|Amsterdam");
        aliases("RU","俄罗斯|莫斯科|Russia|Moscow");
        aliases("MO","澳门|澳門|Macau");
        aliases("MY","马来西亚|吉隆坡|Malaysia|Kuala ?Lumpur");
        aliases("VN","越南|Vietnam|Hanoi|Saigon|SGN");
        aliases("TH","泰国|曼谷|Thailand|Bangkok|BKK");
        aliases("ID","印尼|印度尼西亚|雅加达|Indonesia|Jakarta|CGK");
        aliases("PH","菲律宾|马尼拉|Philippines|Manila|MNL");
        aliases("TR","土耳其|伊斯坦布尔|Turkey|Türkiye|Istanbul|IST");
        aliases("AR","阿根廷|Argentina|Buenos ?Aires|EZE");
        aliases("CH","瑞士|苏黎世|Switzerland|Zurich|ZRH");
        aliases("SE","瑞典|斯德哥尔摩|Sweden|Stockholm|ARN");
        aliases("IT","意大利|米兰|Italy|Milan|MXP");
        aliases("ES","西班牙|马德里|Spain|Madrid|MAD");
        aliases("BR","巴西|圣保罗|Brazil|Sao ?Paulo|GRU");
        aliases("PL","波兰|华沙|Poland|Warsaw|WAW");
        aliases("IE","爱尔兰|都柏林|Ireland|Dublin|DUB");
        aliases("MX","墨西哥|Mexico|MEX");
        aliases("AE","阿联酋|迪拜|UAE|Dubai|DXB");
    }
    private static final Map<String,String> CACHE=new LinkedHashMap<String,String>(256,0.75f,true){
        @Override protected boolean removeEldestEntry(Map.Entry<String,String> e){return size()>4096;}
    };
    static synchronized String region(String name){
        // A source label such as "Tokyo 〔美国订阅〕" is not exit evidence.
        int label=name.indexOf(" 〔");
        if(label>0)name=name.substring(0,label);
        String area=CACHE.get(name);
        if(area==null){
            area=identify(Normalizer.normalize(name,Normalizer.Form.NFKC));
            CACHE.put(name,area);
        }
        return area;
    }
    private static String identify(String name){
        int previous=-1;
        for(int i=0;i<name.length();){
            int c=name.codePointAt(i);
            i+=Character.charCount(c);
            int letter=c-0x1F1E6;
            if(letter<0||letter>=26){previous=-1;continue;}
            if(previous>=0){
                String code=""+(char)('A'+previous)+(char)('A'+letter);
                return AREA.getOrDefault(code,code);
            }
            previous=letter;
        }
        if(name.contains("印度尼西亚"))return "印尼";
        for(Map.Entry<Pattern,String> alias:ALIASES.entrySet())
            if(alias.getKey().matcher(name).find())return alias.getValue();
        return "其他";
    }
}
