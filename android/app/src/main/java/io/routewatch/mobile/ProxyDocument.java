package io.routewatch.mobile;

import org.json.JSONArray;
import org.json.JSONObject;
import java.util.*;
import java.io.BufferedReader;
import java.io.StringReader;

/**
 * Bounded subset of Clash YAML: root proxies, block maps/lists and flow JSON/YAML.
 * Never expand aliases, evaluate tags, or feed the original document to the core.
 * Unsupported YAML syntax is rejected. No diagnostics include source values.
 */
final class ProxyDocument {
    private static final int DEPTH=10, SCALAR=16384;
    private String text;
    private int pos,tokens;

    static Engine.Problem invalid(){return new Engine.Problem("无法安全读取节点，请检查订阅格式和节点字段");}
    private static boolean item(String line){return line.equals("-")||line.startsWith("- ");}
    private static final class Line {
        final String text;
        final int indent;
        Line(int indent,String text){this.indent=indent;this.text=text;}
    }

    static JSONArray read(String content)throws Exception{
        if(content.startsWith("{")){
            Object root=flow(content);
            if(root instanceof JSONObject)return ((JSONObject)root).getJSONArray("proxies");
            throw invalid();
        }
        boolean found=false,inside=false;
        ArrayList<Line> lines=new ArrayList<>();
        try(BufferedReader in=new BufferedReader(new StringReader(content))){
            int count=0;
            for(String raw;(raw=in.readLine())!=null;){
                if(++count>200000)throw invalid();
                if(Thread.currentThread().isInterrupted())throw new java.util.concurrent.CancellationException();
                String line=raw.trim();
                if(line.isEmpty()||line.startsWith("#"))continue;
                int indent=raw.indexOf(line);
                if(indent==0&&!item(line)){
                    inside=false;
                    int colon=line.indexOf(':');
                    if(colon<0)continue;
                    String name=line.substring(0,colon).trim();
                    if(!name.equals("proxies")&&!name.equals("'proxies'")&&!name.equals("\"proxies\""))continue;
                    if(found)throw invalid();
                    found=inside=true;
                    line=line.substring(colon+1).trim();
                    if(line.isEmpty()||line.startsWith("#"))continue;
                }
                if(!inside)continue;
                if(lines.size()>=100000||indent>128)throw invalid();
                if(item(line)&&line.length()>1){
                    lines.add(new Line(indent,"-"));
                    String node=line.substring(1).trim();
                    lines.add(new Line(indent+line.indexOf(node,1),node));
                }else lines.add(new Line(indent,line));
            }
        }
        if(lines.isEmpty())throw invalid();
        int[] cursor={0};
        Object result=new ProxyDocument().block(lines,cursor,0);
        if(cursor[0]!=lines.size()||!(result instanceof JSONArray))throw invalid();
        return (JSONArray)result;
    }
    private Object block(List<Line> lines,int[] cursor,int depth)throws Exception{
        if(depth>DEPTH||cursor[0]>=lines.size()||++tokens>100000)throw invalid();
        Line first=lines.get(cursor[0]);
        if(!item(first.text)&&(first.text.startsWith("{")||first.text.startsWith("[")||!first.text.contains(":"))){
            cursor[0]++;
            return inline(first.text,depth);
        }
        boolean list=item(first.text);
        JSONArray items=new JSONArray();
        JSONObject map=new JSONObject();
        while(cursor[0]<lines.size()){
            Line line=lines.get(cursor[0]);
            if(line.indent!=first.indent||item(line.text)!=list)break;
            cursor[0]++;
            if(list){
                if(items.length()>=Engine.MAX_NODES||cursor[0]>=lines.size()||lines.get(cursor[0]).indent<=line.indent)
                    throw invalid();
                items.put(block(lines,cursor,depth+1));
            }else{
                int colon=line.text.indexOf(':');
                if(colon<1||map.length()>=128)throw invalid();
                String key=line.text.substring(0,colon).trim();
                if(key.startsWith("'")||key.startsWith("\""))key=(String)inline(key,depth);
                key(map,key);
                String value=line.text.substring(colon+1).trim();
                if(value.isEmpty()||value.startsWith("#")){
                    if(cursor[0]>=lines.size())throw invalid();
                    Line next=lines.get(cursor[0]);
                    if(next.indent<line.indent||next.indent==line.indent&&!item(next.text))throw invalid();
                    map.put(key,block(lines,cursor,depth+1));
                }else map.put(key,inline(value,depth+1));
            }
        }
        return list?items:map;
    }
    private static void key(JSONObject object,String key)throws Engine.Problem{
        if(key.isEmpty()||key.length()>96||object.has(key)||key.equals("<<"))throw invalid();
    }
    static Object flow(String text)throws Exception{
        return new ProxyDocument().inline(text,0);
    }
    // The token budget belongs to the entire document, including all flow
    // expressions nested in separate block entries.
    private Object inline(String text,int depth)throws Exception{
        this.text=text;pos=0;
        Object value=value(depth);
        space();
        if(pos!=text.length()&&text.charAt(pos)!='#')throw invalid();
        return value;
    }
    private void space(){
        while(pos<text.length()&&Character.isWhitespace(text.charAt(pos)))pos++;
    }
    private boolean take(char c){
        space();
        if(pos>=text.length()||text.charAt(pos)!=c)return false;
        pos++;return true;
    }
    private Object value(int depth)throws Exception{
        if(Thread.currentThread().isInterrupted())throw new java.util.concurrent.CancellationException();
        if(depth>DEPTH||++tokens>100000)throw invalid();
        if(take('{')){
            JSONObject map=new JSONObject();
            if(!take('}'))for(;;){
                if(map.length()>=128)throw invalid();
                String k=scalar(true);key(map,k);
                if(!take(':'))throw invalid();
                map.put(k,value(depth+1));
                if(take('}'))break;
                if(!take(','))throw invalid();
            }
            return map;
        }
        if(take('[')){
            JSONArray a=new JSONArray();
            if(!take(']'))for(;;){
                if(a.length()>=Engine.MAX_NODES)throw invalid();
                a.put(value(depth+1));
                if(take(']'))break;
                if(!take(','))throw invalid();
            }
            return a;
        }
        return scalar(false);
    }
    private String scalar(boolean key)throws Exception{
        space();
        if(pos>=text.length())throw invalid();
        char begin=text.charAt(pos);
        if(begin=='\''||begin=='"'){
            pos++;
            StringBuilder out=new StringBuilder();
            while(pos<text.length()&&out.length()<=SCALAR){
                char c=text.charAt(pos++);
                if(c==begin){
                    if(c=='\''&&pos<text.length()&&text.charAt(pos)=='\'')pos++;
                    else return Subscription.safe(out.toString());
                }else if(c=='\\'&&begin=='"'){
                    if(pos>=text.length())throw invalid();
                    c=text.charAt(pos++);
                    if(c=='u'||c=='x'||c=='U'){
                        int digits=c=='x'?2:c=='u'?4:8;
                        if(text.length()-pos<digits)throw invalid();
                        int code=Integer.parseInt(text.substring(pos,pos+digits),16);
                        out.appendCodePoint(code);pos+=digits;continue;
                    }
                    if(c!='"'&&c!='/'&&c!='\\')throw invalid();
                }
                out.append(c);
            }
            throw invalid();
        }
        if("!&*|><%@{}[]".indexOf(begin)>=0)throw invalid();
        int start=pos;
        while(pos<text.length()){
            char c=text.charAt(pos);
            if(c==','||c==']'||c=='}'||key&&c==':'||c=='#'&&(pos==start||text.charAt(pos-1)==' '))break;
            if(c=='{'||c=='['||c=='\n'||c=='\r'||pos-start>=SCALAR)throw invalid();
            pos++;
        }
        String value=text.substring(start,pos).trim();
        if(value.isEmpty())throw invalid();
        return Subscription.safe(value);
    }
}
