package io.routewatch.mobile;

import org.json.JSONArray;
import org.json.JSONObject;
import java.io.*;
import java.net.IDN;
import java.net.InetAddress;
import java.net.URI;
import java.net.URLDecoder;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.*;
import java.util.regex.Pattern;

import static io.routewatch.mobile.ProxyDocument.invalid;

/** Only reconstructed, bounded provider records may reach disk or a native core. */
final class Subscription {
    private static Set<String> fields(String names){return new HashSet<>(Arrays.asList(names.split(" ")));}
    private static final Set<String> TYPES=fields("http socks5 ss ssr trojan vmess vless hysteria hysteria2 tuic wireguard snell anytls mieru");
    private static final Set<String> RESERVED=fields("DIRECT REJECT REJECT-DROP COMPATIBLE PASS GLOBAL DNS");
    private static final Set<String> OPTIONS=fields(
        "password username uuid cipher alterId network flow packet-encoding sni servername client-fingerprint "+
        "fingerprint ip-version obfs obfs-param obfs-password protocol protocol-param plugin psk token auth auth-str "+
        "congestion-controller udp-relay-mode up down up-speed down-speed version ip ipv6 private-key public-key "+
        "pre-shared-key mtu ports hop-interval receive-window-conn receive-window transport");
    private static final Set<String> BOOLEAN=fields(
        "udp tls skip-cert-verify tfo mptcp xudp packetaddr global-padding authenticated-length "+
        "fast-open reduce-rtt disable-sni udp-over-tcp remote-dns");
    private static final Map<String,Set<String>> NESTED=new HashMap<>();
    static{
        NESTED.put("ws-opts",fields("path headers max-early-data early-data-header-name v2ray-http-upgrade v2ray-http-upgrade-fast-open"));
        NESTED.put("http-opts",fields("method path headers"));
        NESTED.put("h2-opts",fields("host path"));
        NESTED.put("grpc-opts",fields("grpc-service-name"));
        NESTED.put("reality-opts",fields("public-key short-id"));
        NESTED.put("plugin-opts",fields("mode host path tls skip-cert-verify headers mux"));
        NESTED.put("smux",fields("enabled protocol max-connections min-streams max-streams padding"));
        NESTED.put("headers",fields("host user-agent origin referer sec-websocket-protocol"));
    }
    private static final Pattern UNSAFE=Pattern.compile(
        "[\\p{Cc}\\p{Cs}\\u2028\\u2029\\u202A-\\u202E\\u2066-\\u2069]|http://",Pattern.CASE_INSENSITIVE);
    static String safe(String value)throws Engine.Problem{
        if(value==null||value.length()>16384||UNSAFE.matcher(value).find())throw invalid();
        return value;
    }
    private static String decode(byte[] raw)throws Exception{
        if(raw==null||raw.length<8||raw.length>Profiles.LIMIT)throw new Engine.Problem("文件为空或超过 8 MB");
        String s=StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(raw)).toString();
        for(int i=0;i<s.length();i++){
            char c=s.charAt(i);
            if(c=='\r'&&i+1<s.length()&&s.charAt(i+1)=='\n')continue;
            if(c!='\n'&&(Character.isISOControl(c)||c=='\u2028'||c=='\u2029'))throw invalid();
        }
        return (s.startsWith("\ufeff")?s.substring(1):s).trim();
    }
    private static Object option(String key,Object value)throws Exception{
        if(value instanceof JSONObject){
            Set<String> allowed=NESTED.get(key);
            if(allowed==null)throw invalid();
            JSONObject out=new JSONObject(),map=(JSONObject)value;
            Set<String> seen=new HashSet<>();
            for(Iterator<String> it=map.keys();it.hasNext();){
                String k=it.next();
                String field=key.equals("headers")?k.toLowerCase(Locale.ROOT):k;
                if(!seen.add(field))throw invalid();
                if(allowed.contains(field))out.put(k,option(field,map.get(k)));
            }
            return out;
        }
        if(NESTED.containsKey(key))throw invalid();
        if(value instanceof JSONArray){
            if(!key.equals("alpn")&&!key.equals("reserved")&&!key.equals("path")&&!NESTED.get("headers").contains(key))
                throw invalid();
            JSONArray out=new JSONArray(),list=(JSONArray)value;
            if(list.length()>64)throw invalid();
            for(int i=0;i<list.length();i++){
                String part=string(list.get(i));
                if(key.equals("reserved")){
                    if(!part.matches("[0-9]{1,3}")||Integer.parseInt(part)>255)throw invalid();
                    out.put(Integer.parseInt(part));
                }else out.put(part);
            }
            return out;
        }
        String s=string(value);
        if(BOOLEAN.contains(key)||key.equals("mux")||key.equals("enabled")||key.equals("padding")||key.startsWith("v2ray-http-")){
            if("true".equalsIgnoreCase(s)||s.equals("1"))return true;
            if("false".equalsIgnoreCase(s)||s.equals("0"))return false;
            throw invalid();
        }
        return s;
    }
    private static String string(Object obj)throws Engine.Problem{
        if(!(obj instanceof String))throw invalid();
        return safe((String)obj);
    }
    // No DNS for server names. Only an explicit IPv6 literal reaches InetAddress.
    private static void checkServer(String host)throws Exception{
        if(host.isEmpty()||host.length()>253)throw invalid();
        if(host.indexOf(':')>=0){
            if(!host.matches("[a-fA-F0-9:.]+"))throw invalid();
            InetAddress.getByName(host);
        }else if(host.matches("[0-9.]+")){
            String[] parts=host.split("\\.",-1);
            if(parts.length!=4)throw invalid();
            for(String part:parts)
                if(!part.matches("0|[1-9][0-9]{0,2}")||Integer.parseInt(part)>255)throw invalid();
        }else{
            String ascii=IDN.toASCII(host,IDN.USE_STD3_ASCII_RULES);
            if(ascii.isEmpty()||ascii.length()>253||ascii.startsWith(".")||ascii.contains(".."))throw invalid();
        }
    }
    private final JSONArray nodes=new JSONArray();
    private final Set<String> names=new HashSet<>();
    private final Map<String,Integer> counts=new HashMap<>();
    private void add(JSONObject n,String source)throws Exception{
        String type=string(n.get("type")).toLowerCase(Locale.ROOT);
        if(!TYPES.contains(type))return;
        String name=string(n.get("name"));
        if(!Engine.validName(name)||name.contains("://"))throw invalid();
        if(Engine.infoNode(name)||RESERVED.contains(name.toUpperCase(Locale.ROOT)))return;
        String server=string(n.get("server")),port=string(n.get("port"));
        checkServer(server);
        if(!port.matches("[0-9]{1,5}"))throw invalid();
        int number=Integer.parseInt(port);
        if(number<1||number>65535||nodes.length()>=Engine.MAX_NODES)throw invalid();
        String base=source.isEmpty()?name:name+" 〔"+source+"〕";
        int i=counts.getOrDefault(base,1)+1;
        String unique=base;
        while(!names.add(unique))unique=base+" ("+(i++)+")";
        counts.put(base,i-1);
        if(!Engine.validName(unique))throw invalid();
        JSONObject node=Engine.obj("name",unique,"type",type,"server",server,"port",number);
        for(Iterator<String> it=n.keys();it.hasNext();){
            String key=it.next();
            if(OPTIONS.contains(key)||BOOLEAN.contains(key)||NESTED.containsKey(key)||key.equals("alpn")||key.equals("reserved"))
                node.put(key,option(key,n.get(key)));
        }
        if("trojan".equals(type)||"ss".equals(type)||"ssr".equals(type)||"anytls".equals(type)||"hysteria2".equals(type))
            required(node,"password");
        if(type.equals("ss")||type.equals("ssr"))required(node,"cipher");
        if(type.equals("vmess")||type.equals("vless"))required(node,"uuid");
        if(type.equals("snell"))required(node,"psk");
        if(type.equals("wireguard")){required(node,"private-key");required(node,"public-key");}
        if(type.equals("tuic")&&!node.has("token")){required(node,"uuid");required(node,"password");}
        if(type.equals("mieru")){required(node,"username");required(node,"password");}
        nodes.put(node);
    }
    private static void required(JSONObject node,String key)throws Exception{
        if(string(node.get(key)).isEmpty())throw invalid();
    }
    private static byte[] base64(String value){
        return Base64.getDecoder().decode(value.replace("\n","").replace("\r","").replace('-','+').replace('_','/'));
    }
    private static String percent(String raw)throws Exception{
        String s=URLDecoder.decode(raw.replace("+","%2B"),"UTF-8");
        if(s.indexOf('\ufffd')>=0)throw invalid();
        return safe(s);
    }
    // Dispatch only. Validation still runs on the input worker.
    static boolean nodeLink(String text){
        if(text==null||text.length()>Profiles.LINK_LIMIT)return false;
        int end=text.indexOf("://");
        return end>0&&Arrays.asList("ss","vmess","vless","trojan","hy2","hysteria2","socks5")
            .contains(text.substring(0,end))&&text.chars().noneMatch(Character::isISOControl);
    }
    private static JSONObject uriNode(String line)throws Exception{
        if(!nodeLink(line))throw invalid();
        if(line.startsWith("vmess://")){
            JSONObject v=(JSONObject)ProxyDocument.flow(decode(base64(line.substring(8))));
            JSONObject n=Engine.obj("name",v.optString("ps",v.getString("add")),"type","vmess",
                "server",v.get("add"),"port",v.get("port"),"uuid",v.get("id"),"alterId",v.optString("aid","0"),
                "cipher",v.optString("scy","auto"),"tls",Boolean.toString("tls".equals(v.optString("tls"))));
            if(v.has("sni"))n.put("servername",v.get("sni"));
            transport(n,v.optString("net","tcp"),v.optString("path"),v.optString("host"));
            return n;
        }
        if(line.startsWith("ss://")&&!line.contains("@")){
            int end=line.indexOf('#');
            String payload=line.substring(5,end<0?line.length():end);
            line="ss://"+decode(base64(payload))+(end<0?"":line.substring(end));
        }
        URI uri=new URI(line);
        String type=uri.getScheme();
        if("hy2".equals(type))type="hysteria2";
        if(!Arrays.asList("ss","trojan","vless","hysteria2","socks5").contains(type)||uri.getHost()==null||
           uri.getPort()<1||uri.getRawUserInfo()==null)throw invalid();
        String name=uri.getRawFragment()==null?uri.getHost():percent(uri.getRawFragment());
        String host=uri.getHost();
        if(host.startsWith("[")&&host.endsWith("]"))host=host.substring(1,host.length()-1);
        JSONObject n=Engine.obj("name",name,"type",type,"server",host,"port",Integer.toString(uri.getPort()));
        String auth=percent(uri.getRawUserInfo());
        if(type.equals("ss")||type.equals("socks5")){
            if(!auth.contains(":"))auth=decode(base64(auth));
            int sep=auth.indexOf(':');
            if(sep<1)throw invalid();
            n.put(type.equals("ss")?"cipher":"username",auth.substring(0,sep)).put("password",auth.substring(sep+1));
        }else n.put(type.equals("vless")?"uuid":"password",auth);
        Map<String,String> args=new HashMap<>();
        if(uri.getRawQuery()!=null)for(String part:uri.getRawQuery().split("&")){
            int eq=part.indexOf('=');
            if(eq>0&&args.put(percent(part.substring(0,eq)),percent(part.substring(eq+1)))!=null)throw invalid();
        }
        if(args.containsKey("plugin"))throw invalid(); // Never silently drop an SS transport.
        for(String key:new String[]{"sni","flow","obfs","obfs-password"})if(args.containsKey(key))n.put(key,args.get(key));
        if(args.containsKey("fp"))n.put("client-fingerprint",args.get("fp"));
        if(args.containsKey("alpn"))n.put("alpn",new JSONArray(Arrays.asList(args.get("alpn").split(","))));
        String security=args.getOrDefault("security","");
        if(type.equals("vless")){
            if(!Arrays.asList("","none","tls","reality").contains(security))throw invalid();
            n.put("tls",Boolean.toString(security.equals("tls")||security.equals("reality")));
            if(security.equals("reality"))n.put("reality-opts",Engine.obj("public-key",args.get("pbk"),"short-id",args.getOrDefault("sid","")));
        }
        transport(n,args.getOrDefault("type","tcp"),args.getOrDefault("serviceName",args.getOrDefault("path","")),args.getOrDefault("host",""));
        return n;
    }
    private static void transport(JSONObject node,String network,String path,String host)throws Exception{
        if(network.equals("tcp")||network.isEmpty())return;
        node.put("network",network);
        if(network.equals("grpc"))node.put("grpc-opts",Engine.obj("grpc-service-name",path));
        else if(network.equals("ws")){
            JSONObject options=Engine.obj("path",path);
            if(!host.isEmpty())options.put("headers",Engine.obj("Host",host));
            node.put("ws-opts",options);
        }else throw invalid();
    }
    private void append(byte[] raw,String source)throws Exception{
        String content=decode(raw);
        if(!content.contains(":")&&!content.startsWith("{"))content=decode(base64(content));
        int before=nodes.length();
        int colon=content.indexOf("://");
        if(colon>0&&colon<=12&&content.substring(0,colon).matches("[a-zA-Z0-9]+")){
            try(BufferedReader in=new BufferedReader(new StringReader(content))){
                for(String line;(line=in.readLine())!=null;)if(!line.trim().isEmpty())add(uriNode(line.trim()),source);
            }
        }else{
            JSONArray list=ProxyDocument.read(content);
            for(int i=0;i<list.length();i++)add(list.getJSONObject(i),source);
        }
        if(nodes.length()==before)throw new Engine.Problem("订阅没有可用的代理节点");
    }
    static byte[] sanitize(byte[] raw)throws Engine.Problem{
        return combine(Collections.singletonList(raw),Collections.singletonList(""));
    }
    static void checkNames(byte[] raw,JSONArray expected)throws Engine.Problem{
        try{
            Subscription parsed=new Subscription();
            parsed.append(raw,"");
            if(expected.length()!=parsed.nodes.length())throw invalid();
            for(int i=0;i<expected.length();i++)
                if(!expected.getString(i).equals(parsed.nodes.getJSONObject(i).getString("name")))throw invalid();
        }catch(Exception mismatch){throw new Engine.Problem("节点与订阅记录不一致，请先更新或重新导入");}
    }
    static byte[] combine(List<byte[]> sources,List<String> labels)throws Engine.Problem{
        try{
            if(sources.size()!=labels.size()||sources.isEmpty()||sources.size()>64)throw invalid();
            Subscription result=new Subscription();
            int remaining=Profiles.LIMIT;
            for(int i=0;i<sources.size();i++){
                byte[] raw=sources.get(i);
                if(raw==null||raw.length>remaining)throw invalid();
                remaining-=raw.length;
                String source=safe(labels.get(i));
                if(source.length()>80||source.contains("://"))throw invalid();
                result.append(raw,source);
            }
            byte[] data=Engine.configBytes(Engine.obj("proxies",result.nodes));
            if(data.length>Profiles.LIMIT)throw invalid();
            return data;
        }catch(Engine.Problem issue){throw issue;}
        catch(java.util.concurrent.CancellationException cancelled){throw cancelled;}
        catch(Exception malformed){throw invalid();}
    }
}
