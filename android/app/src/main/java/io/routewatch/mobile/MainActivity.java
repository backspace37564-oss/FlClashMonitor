package io.routewatch.mobile;

import android.app.*;
import android.content.*;
import android.content.res.Configuration;
import android.graphics.*;
import android.graphics.drawable.*;
import android.net.VpnService;
import android.os.*;
import android.content.pm.PackageInfo;
import android.text.InputType;
import android.view.*;
import android.widget.*;
import org.json.*;
import java.util.*;
import java.text.SimpleDateFormat;

public class MainActivity extends Activity {
    private final Handler main=new Handler(Looper.getMainLooper());
    private Profiles db;
    private LinearLayout body,bar;
    private ScrollView scroll;
    private TextView clock;
    private int paper,card,ink,dim,green,tint,alert;
    private boolean night;
    private int tab;
    private String last="",note="",fileLabel="";
    private final Map<String,Integer> times=new HashMap<>();
    private Engine measuredSession;
    private String displayedBlob="";
    private SharedPreferences prefs;
    private boolean autoSwitch;
    private final List<String> checks=new ArrayList<>();
    private boolean hasRepairable;
    private volatile String retryName="",retryLink="";
    static final String[] NOTICES={"NOTICE.txt","Mihomo-LICENSE.txt"};
    private static final String[] NOTICE_LABELS={"组件与源码","Mihomo 许可"};
    private static volatile String task="";
    private static volatile String result="";
    private static final int VPN=51,FILE=52;
    private int dp(int n){return Math.round(n*getResources().getDisplayMetrics().density);}
    private GradientDrawable rounded(int color,int r){
        GradientDrawable d=new GradientDrawable();d.setColor(color);d.setCornerRadius(dp(r));return d;
    }
    private LinearLayout layout(boolean row){
        LinearLayout l=new LinearLayout(this);l.setOrientation(row?0:1);l.setGravity(Gravity.CENTER_VERTICAL);return l;
    }
    private void pad(View v,int x,int y){v.setPadding(dp(x),dp(y),dp(x),dp(y));}
    private void gap(LinearLayout box,int height){box.addView(new Space(this),1,dp(height));}
    private void fill(LinearLayout parent,View child){parent.addView(child,new LinearLayout.LayoutParams(0,-2,1));}
    private TextView label(String s,int size,int color,boolean strong){
        TextView v=new TextView(this);v.setText(s);v.setTextColor(color);v.setTextSize(size);
        v.setIncludeFontPadding(false);v.setLineSpacing(dp(2),1);
        if(strong)v.setTypeface(Typeface.create("sans-serif-medium",Typeface.BOLD));
        return v;
    }
    private void click(View v,int bg,int radius,Runnable action){
        v.setBackground(new RippleDrawable(android.content.res.ColorStateList.valueOf(0x2853c7aa),rounded(bg,radius),null));
        v.setOnClickListener(w->{if(task.isEmpty()&&!Tunnel.busy){Tunnel.notice="";action.run();}});
        v.setFocusable(true);
    }
    private TextView button(String title,boolean primary,Runnable action){
        TextView v=label(title,15,primary?(night?0xff0d3535:Color.WHITE):green,true);
        v.setGravity(Gravity.CENTER);pad(v,17,13);v.setMinHeight(dp(48));
        click(v,primary?green:tint,17,action);return v;
    }
    private void small(String s){gap(body,12);body.addView(label(s,13,dim,false));}
    private void switchTab(int idx){tab=idx;note="";result="";Tunnel.notice="";render();scroll.scrollTo(0,0);}
    private int dialogTheme(){return night?AlertDialog.THEME_DEVICE_DEFAULT_DARK:AlertDialog.THEME_DEVICE_DEFAULT_LIGHT;}
    private AlertDialog.Builder dialog(){return new AlertDialog.Builder(this,dialogTheme());}
    private void warn(String text){note=text;render();}
    @Override public void onCreate(Bundle state){
        if((getResources().getConfiguration().uiMode&Configuration.UI_MODE_NIGHT_MASK)==Configuration.UI_MODE_NIGHT_YES)setTheme(android.R.style.Theme_Material_NoActionBar);
        super.onCreate(state);
        night=(getResources().getConfiguration().uiMode&Configuration.UI_MODE_NIGHT_MASK)==Configuration.UI_MODE_NIGHT_YES;
        paper=night?0xff0e171d:0xfff3f6f9;card=night?0xff1a2931:0xffffffff;
        ink=night?0xfff1f5fa:0xff102235;dim=night?0xffacbdc6:0xff526676;
        green=night?0xff92e7c9:0xff087660;tint=night?0xff213e3c:0xffdff5ed;
        alert=night?0xffffbda6:0xffa53a23;
        getWindow().setStatusBarColor(Color.TRANSPARENT);getWindow().setNavigationBarColor(card);
        int flags=View.SYSTEM_UI_FLAG_LAYOUT_STABLE|View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN;
        if(!night)flags|=View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR|View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
        getWindow().getDecorView().setSystemUiVisibility(flags);
        if(Build.VERSION.SDK_INT>=30)getWindow().setDecorFitsSystemWindows(false);
        LinearLayout base=layout(false);base.setBackgroundColor(paper);
        base.setOnApplyWindowInsetsListener((v,in)->{
            v.setPadding(in.getSystemWindowInsetLeft(),in.getSystemWindowInsetTop(),in.getSystemWindowInsetRight(),in.getSystemWindowInsetBottom());
            return in;
        });
        scroll=new ScrollView(this);scroll.setVerticalScrollBarEnabled(false);
        body=layout(false);pad(body,20,22);scroll.addView(body,-1,-2);
        base.addView(scroll,new LinearLayout.LayoutParams(-1,0,1));
        bar=layout(true);bar.setBackgroundColor(card);pad(bar,18,9);base.addView(bar,-1,-2);
        setContentView(base);
        if(state!=null){tab=state.getInt("tab");fileLabel=state.getString("file","");}
        prefs=getSharedPreferences(Tunnel.PREFS,MODE_PRIVATE);
        autoSwitch=prefs.getBoolean(Tunnel.AUTO_SWITCH,false);
        try{db=Profiles.get(this);}catch(Exception e){note="无法读取本机订阅，已保留原数据。请检查可用空间并重试";}
        render();
        if(state==null)handleShareIntent(getIntent());
    }
    @Override protected void onSaveInstanceState(Bundle b){super.onSaveInstanceState(b);b.putInt("tab",tab);b.putString("file",fileLabel);}
    @Override protected void onNewIntent(Intent intent){super.onNewIntent(intent);setIntent(intent);handleShareIntent(intent);}
    @Override public void onBackPressed(){if(tab!=0)switchTab(0);else super.onBackPressed();}
    private String stamp(){return Tunnel.state+Tunnel.message+Tunnel.notice+task+result+Tunnel.busy+Tunnel.online()+
        Tunnel.maintaining+Profiles.revision+autoSwitch+checks.size()+hasRepairable+retryLink;}
    private final Runnable tick=new Runnable(){
        public void run(){
            if(!last.equals(stamp()))render();
            if(clock!=null&&Tunnel.online()){
                long elapsed=(SystemClock.elapsedRealtime()-Tunnel.since)/1000;
                clock.setText(String.format(Locale.US,"本机 VPN    %02d:%02d:%02d",elapsed/3600,elapsed/60%60,elapsed%60));
            }
            main.postDelayed(this,600);
        }
    };
    @Override protected void onResume(){super.onResume();tick.run();}
    @Override protected void onPause(){main.removeCallbacks(tick);super.onPause();}

    static String feedback(int tab,String task,String note,String result,String connectionError){
        if(tab==0&&!connectionError.isEmpty())return connectionError;
        if(!task.isEmpty())return task;
        return note.isEmpty()?result:note;
    }
    private void render(){
        JSONObject source=db==null?null:db.active();
        String blob=source==null?"":source.optString("blob");
        if(!displayedBlob.equals(blob)){
            displayedBlob=blob;
            checks.clear();hasRepairable=false;times.clear();
        }
        if(measuredSession!=Tunnel.running){times.clear();measuredSession=null;}
        last=stamp();body.removeAllViews();bar.removeAllViews();clock=null;
        String[] pages={"连接","订阅","自查"};
        for(int i=0;i<3;i++){
            final int index=i;
            TextView link=label(pages[i],16,i==tab?green:dim,i==tab);
            pad(link,5,12);link.setGravity(Gravity.CENTER);link.setMinHeight(dp(48));
            link.setBackground(rounded(i==tab?tint:card,18));
            link.setOnClickListener(v->switchTab(index));fill(bar,link);
        }
        LinearLayout title=layout(true);
        fill(title,label(new String[]{"节点监控","订阅管理","自查与工具"}[tab],27,ink,true));
        if(tab==0&&db!=null&&db.active()!=null)title.addView(button("换订阅",false,()->switchTab(1)));
        body.addView(title);gap(body,18);
        String feedback=feedback(tab,task,note,result,Tunnel.message);
        if(feedback.isEmpty()&&Tunnel.maintaining)feedback="正在检查失联线路和备用节点";
        if(feedback.isEmpty()&&!Tunnel.notice.isEmpty())feedback=Tunnel.notice;
        boolean notice=feedback.equals(Tunnel.notice)||feedback.startsWith("正在检查失联线路");
        if(!feedback.isEmpty()){
            boolean issue=!notice&&(feedback.equals(Tunnel.message)||feedback.equals(note)||feedback.startsWith("操作未完成"));
            TextView msg=label(feedback,14,issue?alert:green,true);
            pad(msg,12,12);msg.setBackground(rounded(card,12));body.addView(msg);gap(body,12);
        }
        if(db==null)return;
        if(tab==0)home(db.active());
        if(tab==1)sources();
        if(tab==2)tools(db.active());
    }
    private void home(JSONObject p){
        boolean online=Tunnel.online();
        LinearLayout hero=layout(true);hero.setBackground(rounded(0xff102f35,26));pad(hero,20,24);
        LinearLayout l=layout(false);fill(hero,l);
        clock=label(p==null?"首次使用":online?"本机 VPN":"本机独立运行",13,0xffa1dec9,true);l.addView(clock);
        gap(l,9);
        l.addView(label(p==null?"添加订阅":online?Tunnel.state:"已连接".equals(Tunnel.state)?"正在核对":Tunnel.state,25,Color.WHITE,true));
        gap(l,8);
        TextView sub=label(p==null?"链接或本地文件":p.optString("name"),14,0xffdbefec,false);
        sub.setMaxLines(2);l.addView(sub);
        boolean connecting=Tunnel.busy&&"正在连接".equals(Tunnel.state);
        TextView power=label(p==null?"导入":connecting?"取消":Tunnel.busy?"稍候":online?"断开":"连接",18,0xff0a3332,true);
        power.setGravity(Gravity.CENTER);power.setContentDescription(online?"断开本机 VPN":p==null?"导入订阅":"连接本机 VPN");
        click(power,online?0xfff2fbf6:0xffa8f4d2,50,()->{
            if(p==null){switchTab(1);addDialog();return;}
            if(online!=Tunnel.online()){render();return;}
            note="";result="";
            if(online){startService(new Intent(this,Tunnel.class).setAction(Tunnel.STOP));return;}
            try {
                Intent ask=VpnService.prepare(this);
                if(ask!=null)startActivityForResult(ask,VPN);else connect();
            }catch(Exception error){warn("无法申请 VPN 权限，请检查系统设置");}
        });
        if(online&&!task.isEmpty())power.setOnClickListener(v->{
            if(Tunnel.online())startService(new Intent(this,Tunnel.class).setAction(Tunnel.STOP));
        });
        if(connecting){
            power.setContentDescription("取消正在建立的 VPN");
            power.setOnClickListener(v->{
                if(Tunnel.busy&&"正在连接".equals(Tunnel.state))
                    startService(new Intent(this,Tunnel.class).setAction(Tunnel.STOP));
            });
        }
        hero.addView(power,dp(82),dp(82));body.addView(hero);
        if(online&&Build.VERSION.SDK_INT>=33&&checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS)!=android.content.pm.PackageManager.PERMISSION_GRANTED){
            small("在「关于」允许连接通知后，可从通知栏断开。");
        }
        if(p==null){
            gap(body,24);body.addView(label("无需启动电脑",19,ink,true));
            small("1   粘贴订阅链接、读取剪贴板，或选择 Clash 文件");
            small("2   为每条线路选节点，国产模型保持直连");
            small("3   点连接并确认系统 VPN 授权，之后无需 FlClash 在后台运行");
            return;
        }
        gap(body,18);LinearLayout head=layout(true);
        fill(head,label("分流线路",18,ink,true));
        head.addView(button("统一选点",false,()->choose(p,"all",-1)));
        if(online){head.addView(new Space(this),dp(7),1);head.addView(button("测速",false,()->measure(p)));}
        body.addView(head);gap(body,12);
        LinearLayout rows=layout(false);rows.setBackground(rounded(card,21));body.addView(rows);
        for(int i=0;i<Engine.KEYS.length;i++){
            String k=Engine.KEYS[i];boolean direct=k.equals("domestic");
            String node=direct?"直连":pick(p,k);
            LinearLayout row=layout(true);pad(row,16,14);
            LinearLayout left=layout(false);
            left.addView(label(Engine.TITLES[i],16,ink,true));gap(left,4);
            TextView current=label(node,14,direct?green:dim,false);current.setMaxLines(3);
            left.addView(current);fill(row,left);
            if(!direct){
                if(online&&times.containsKey(node)){int ms=times.get(node);row.addView(label(ms>0?ms+" ms":"超时",13,ms>0?green:alert,false));}
                row.addView(label("    ›",21,dim,false));int j=i;
                click(row,0x00000000,14,()->choose(p,k,j));
            }
            rows.addView(row,-1,-2);
            if(i<5){View hair=new View(this);hair.setBackgroundColor(paper);rows.addView(hair,-1,dp(1));}
        }
        gap(body,16);
        LinearLayout guard=layout(true);guard.setBackground(rounded(card,20));pad(guard,16,15);
        LinearLayout guardText=layout(false);
        guardText.addView(label("断线自动换点",16,ink,true));gap(guardText,4);
        TextView guardNote=label("每约 60 秒检查当前节点；只有已选节点失联时，才会从同一订阅里换到可测通的节点。",13,dim,false);
        guardNote.setMaxLines(4);guardText.addView(guardNote);fill(guard,guardText);
        Switch guardSwitch=new Switch(this);
        guardSwitch.setChecked(prefs.getBoolean(Tunnel.AUTO_SWITCH,false));
        guardSwitch.setContentDescription("断线自动换点");
        guardSwitch.setThumbTintList(android.content.res.ColorStateList.valueOf(autoSwitch?green:dim));
        guardSwitch.setTrackTintList(android.content.res.ColorStateList.valueOf(autoSwitch?tint:paper));
        guardSwitch.setOnCheckedChangeListener((button,enabled)->{
            prefs.edit().putBoolean(Tunnel.AUTO_SWITCH,enabled).apply();autoSwitch=enabled;
            note=enabled?"已开启断线自动换点":"已关闭断线自动换点";result="";render();
        });
        guard.addView(guardSwitch);
        body.addView(guard);
        small("统一选点会同步五条代理线路，国产模型仍直连。"+(online?"切换后仅影响新连接。":"连接后生效，可独立切换。"));
    }
    private void connect(){
        if(Tunnel.busy||Tunnel.online()||!task.isEmpty())return;
        try{startForegroundService(new Intent(this,Tunnel.class));}
        catch(Exception e){warn("无法启动 VPN，请检查系统的后台运行权限");}
    }
    private String pick(JSONObject p,String k){
        return p.optJSONObject("chosen").optString(k,p.optJSONArray("nodes").optString(0));
    }
    private void prepareNodes(JSONObject p){
        List<String> labels=new ArrayList<>();
        List<Integer> indexes=new ArrayList<>();
        labels.add("统一预选五条代理线路");indexes.add(-1);
        for(int i=0;i<Engine.KEYS.length;i++){
            String key=Engine.KEYS[i];
            if("domestic".equals(key))continue;
            labels.add(Engine.TITLES[i]+"  ·  "+pick(p,key));indexes.add(i);
        }
        dialog().setTitle("预选节点 · 不影响当前连接")
            .setItems(labels.toArray(new String[0]),(d,pos)->{
                int index=indexes.get(pos);
                choose(p,index<0?"all":Engine.KEYS[index],index,true);
            }).setNegativeButton("取消",null).show();
    }
    private void choose(JSONObject p,String key,int index){
        choose(p,key,index,false);
    }
    private void choose(JSONObject p,String key,int index,boolean preview){
        JSONArray options=p.optJSONArray("nodes");
        List<String> names=new ArrayList<>();for(int i=0;i<options.length();i++)names.add(options.optString(i));
        ArrayAdapter<String> list=new ArrayAdapter<>(this,android.R.layout.simple_list_item_1,new ArrayList<>(names));
        EditText find=input("输入节点名筛选");
        String title=index<0?"五条代理线路统一选点":Engine.TITLES[index];
        AlertDialog dlg=dialog().setTitle(preview?"预选 · "+title:title).setView(find).setAdapter(list,(d,pos)->{
            String name=list.getItem(pos);
            if(preview){
                job("正在保存预选节点",()->{
                    db.preselect(p,key,name);
                    return "已预选 "+name+"，当前线路未变。点「切换」后生效";
                });
                return;
            }
            Engine session=Tunnel.running;
            job("正在切换节点",()->{
                if(session!=Tunnel.running||Tunnel.busy)throw new Engine.Problem("连接状态已改变，请重新选择");
                Tunnel.manualTouchAt=android.os.SystemClock.elapsedRealtime();
                db.route(session,p,key,name,()->startService(new Intent(this,Tunnel.class).setAction(Tunnel.STOP)));
                return (index<0?"五条代理线路":title)+" 已选 "+name;
            });
        }).setNegativeButton("取消",null).create();
        find.addTextChangedListener(new android.text.TextWatcher(){
            public void beforeTextChanged(CharSequence s,int a,int b,int c){}
            public void onTextChanged(CharSequence s,int a,int b,int c){
                String query=s.toString().trim().toLowerCase(Locale.ROOT);
                list.setNotifyOnChange(false);list.clear();
                for(String name:names)if(name.toLowerCase(Locale.ROOT).contains(query))list.add(name);
                list.notifyDataSetChanged();
            }
            public void afterTextChanged(android.text.Editable text){}
        });
        dlg.getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_HIDDEN);
        dlg.show();if(index>=0)dlg.getListView().setSelection(names.indexOf(pick(p,key)));
    }

    private void measure(JSONObject p){
        Engine e=Tunnel.running;
        job("正在测试已选节点",true,()->{
            if(e==null)throw new Engine.Problem("请先连接");
            Map<String,Integer> measured=new HashMap<>();
            for(String key:Engine.KEYS){
                if(e!=Tunnel.running)return "";
                if(key.equals("domestic"))continue;
                String node=pick(p,key);
                if(measured.containsKey(node))continue;
                try{measured.put(node,e.delay(node));}catch(Exception failure){measured.put(node,-1);}
            }
            if(e!=Tunnel.running)return "";
            main.post(()->{
                if(e==Tunnel.running&&db.active()!=null&&p.optString("blob").equals(db.active().optString("blob"))){
                    measuredSession=e;times.clear();times.putAll(measured);
                }
            });
            return "已测 "+measured.size()+" 个不同的节点";
        });
    }
    private void sources(){
        JSONArray profiles=db.list();
        boolean onlineProfiles=false;
        for(int i=0;i<profiles.length();i++)if(!profiles.optJSONObject(i).optString("link").isEmpty())onlineProfiles=true;
        LinearLayout actions=layout(true);
        fill(actions,button("＋  添加订阅",true,()->{if(idle())addDialog();}));
        if(onlineProfiles){
            actions.addView(new Space(this),dp(8),1);
            fill(actions,button("全部更新",false,()->{if(idle())updateAll();}));
        }
        body.addView(actions);
        if(!retryLink.isEmpty()){
            gap(body,10);
            body.addView(button("重试上次导入",false,()->{if(idle())importLink(retryName,retryLink,null);}));
        }
        small(Tunnel.online()?"添加只会保存。点「切换」后先验证所选节点，成功后新连接才使用新订阅。":
            "订阅只保存在本机。可从订阅网站复制链接、直接分享到本应用，或选择 Clash 文件。更新失败时保留原节点。");
        if(profiles.length()==0){
            gap(body,16);LinearLayout empty=layout(false);empty.setBackground(rounded(card,20));pad(empty,18,18);
            empty.addView(label("还没有订阅",17,ink,true));gap(empty,8);
            empty.addView(label("点上方「添加订阅」，粘贴 HTTPS 链接或选择本地文件。导入后会核对节点，再让你选择连接方式。",14,dim,false));
            body.addView(empty);return;
        }
        for(int i=0;i<profiles.length();i++){
            JSONObject p=profiles.optJSONObject(i);String id=p.optString("id"),name=p.optString("name");
            boolean active=db.active()!=null&&id.equals(db.active().optString("id"));
            gap(body,16);LinearLayout box=layout(false);
            box.setBackground(rounded(active?(night?0xff173733:0xffe9f7f2):card,20));pad(box,16,16);
            box.addView(label((active?"使用中    ":"")+name,17,active?green:ink,true));gap(box,8);
            String line=p.optJSONArray("nodes").length()+" 个节点    "+(p.optString("link").isEmpty()?"本地导入":"在线订阅");
            if(p.optLong("time")>0)line+="\n更新于  "+new SimpleDateFormat("MM-dd HH:mm",Locale.CHINA).format(new Date(p.optLong("time")));
            if(p.optLong("total")>0)line+=String.format(Locale.CHINA,"\n已用 %.2f / %.2f GB",(p.optLong("upload")+p.optLong("download"))/1073741824d,p.optLong("total")/1073741824d);
            box.addView(label(line,14,dim,false));
            if(p.optLong("expire")>0){
                long expire=p.optLong("expire")*1000,now=System.currentTimeMillis();
                gap(box,5);
                box.addView(label((expire<now?"已过期  ":"到期日  ")+
                    new SimpleDateFormat("yyyy-MM-dd",Locale.CHINA).format(new Date(expire)),14,expire<now?alert:dim,false));
            }
            gap(box,14);
            LinearLayout row=layout(true);
            if(!active){
                box.addView(button("预选节点  ›",false,()->{if(idle())prepareNodes(p);}));
                gap(box,8);
            }
            if(!active)fill(row,button("切换",true,()->{if(idle())job(Tunnel.online()?"正在验证新订阅的线路":"正在切换订阅",()->{db.switchTo(id);return "已切换至 "+name;});}));
            if(!p.optString("link").isEmpty())fill(row,button("更新",false,()->{
                if(idle())importLink(name,p.optString("link"),p);
            }));
            if(!active||!Tunnel.online())fill(row,button("删除",false,()->{
                if(idle())dialog().setTitle("删除订阅？").setMessage("将从本机删除「"+name+"」及它的节点选择。")
                    .setNegativeButton("取消",null).setPositiveButton("删除",(d,n)->job("正在删除",()->{db.remove(id);return "已从本机删除";})).show();
            }));
            box.addView(row);body.addView(box);
        }
    }
    private void updateAll(){
        List<String> ids=new ArrayList<>();
        for(int i=0;i<db.list().length();i++){
            JSONObject p=db.list().optJSONObject(i);
            if(!p.optString("link").isEmpty())ids.add(p.optString("id"));
        }
        job("正在更新全部订阅",()->{
            int ok=0,fail=0;String first="";
            for(String id:ids){
                JSONObject current=db.find(id);
                if(Tunnel.busy)throw new Engine.Problem("连接正在变化，已停止批量更新。已更新 "+ok+" 份");
                if(current==null||current.optString("link").isEmpty())continue;
                try{db.download(this,current.optString("name"),current.optString("link"),current);ok++;}
                catch(Exception e){fail++;if(first.isEmpty())first=Tunnel.explain(e,"更新失败，原订阅已保留");}
            }
            if(ok==0&&fail>0)throw new Engine.Problem(first);
            return "已更新 "+ok+" 份订阅"+(fail>0?"，"+fail+" 份失败并保留原节点":"");
        });
    }
    private void importLink(String name,String link,JSONObject previous){
        retryLink="";retryName="";
        job(previous==null?"正在下载并校验节点":"正在更新订阅",()->{
            try{
                JSONObject p=db.download(this,name,link,previous);
                if(previous==null){
                    retryLink="";retryName="";
                    return added(p);
                }
                return p.optString("blob").equals(previous.optString("blob"))?
                    "已核对订阅，节点未变化，原有选点和测速已保留":"订阅已更新，原有线路选择已保留";
            }catch(Exception error){
                if(previous==null){retryName=name==null?"":name;retryLink=link==null?"":link;}
                throw error;
            }
        });
    }
    private boolean idle(){
        if(Tunnel.busy){warn("连接状态正在变化，请稍后重试");return false;}return task.isEmpty();
    }
    private EditText input(String hint){
        EditText field=new EditText(this);field.setHint(hint);field.setTextColor(ink);field.setHintTextColor(dim);
        field.setSingleLine(true);field.setTextSize(15);field.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        field.setFilters(new android.text.InputFilter[]{new android.text.InputFilter.LengthFilter(8192)});
        return field;
    }
    private String clipboardText(){
        try{
            ClipboardManager manager=(ClipboardManager)getSystemService(CLIPBOARD_SERVICE);
            ClipData clip=manager==null?null:manager.getPrimaryClip();
            if(clip==null||clip.getItemCount()==0)return "";
            CharSequence value=clip.getItemAt(0).coerceToText(this);
            return value==null?"":value.toString();
        }catch(Exception ignored){return "";}
    }
    static String sharedLink(Intent intent){
        if(intent==null||!Intent.ACTION_SEND.equals(intent.getAction()))return "";
        CharSequence value=intent.getCharSequenceExtra(Intent.EXTRA_TEXT);
        return Profiles.extractLink(value==null?"":value.toString());
    }
    private void handleShareIntent(Intent intent){
        String link=sharedLink(intent);
        if(link.isEmpty()||db==null)return;
        if(!task.isEmpty()||Tunnel.busy){warn("请先等待当前操作完成，再导入分享的订阅");return;}
        tab=1;note="";result="";render();
        addDialog("",link,"已从系统分享填入订阅链接，确认后导入。");
    }
    private void addDialog(){
        addDialog(fileLabel,Profiles.extractLink(clipboardText()),"");
    }
    private void addDialog(String presetName,String presetLink,String hint){
        LinearLayout form=layout(false);pad(form,20,8);
        EditText label=input("订阅名称（选填）"),url=input("https://…");
        label.setText(presetName==null?"":presetName);url.setText(presetLink==null?"":presetLink);
        url.setInputType(InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_VARIATION_PASSWORD);
        form.addView(label);gap(form,8);form.addView(url);gap(form,10);
        TextView tip=label(hint==null||hint.isEmpty()?
            (presetLink==null||presetLink.isEmpty()?"可从订阅网站复制 HTTPS 链接，也可读取剪贴板或选文件。":
             "已从剪贴板填入 HTTPS 订阅链接，可直接导入或修改。"):hint,13,dim,false);
        tip.setMaxLines(4);form.addView(tip);gap(form,10);
        form.addView(button("读取剪贴板",false,()->{
            String link=Profiles.extractLink(clipboardText());
            if(link.isEmpty())Toast.makeText(this,"剪贴板里没有 HTTPS 订阅链接",Toast.LENGTH_SHORT).show();
            else{url.setText(link);tip.setText("已读取剪贴板中的 HTTPS 订阅链接。");}
        }),new LinearLayout.LayoutParams(-2,-2));
        gap(form,8);
        form.addView(label("请使用可信的 Clash 订阅。仅导入节点，不会执行订阅里的脚本。",13,dim,false));
        AlertDialog dlg=dialog().setTitle("导入订阅").setView(form).setPositiveButton("导入链接",null)
            .setNegativeButton("取消",null).setNeutralButton("选文件",(d,i)->{
                fileLabel=label.getText().toString().trim();
                try{startActivityForResult(new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType("*/*"),FILE);}
                catch(Exception e){warn("系统文件选择器不可用，请使用链接导入");}
            }).create();
        dlg.show();dlg.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v->{
            String link=url.getText().toString().trim(),name=label.getText().toString().trim();
            try{Profiles.checked(link);}catch(Exception e){url.setError("请输入 HTTPS 订阅链接");return;}
            if(!idle())return;
            dlg.dismiss();importLink(name,link,null);
        });
    }
    private String added(JSONObject p){
        if(p!=db.active()){
            main.post(()->{if(!isDestroyed()){tab=1;scroll.scrollTo(0,0);}});
            return "已保存 "+p.optString("name")+"，当前连接不变。点「切换」即可使用";
        }
        main.post(()->{if(!isDestroyed()){tab=0;times.clear();scroll.scrollTo(0,0);}});
        return "已导入 "+p.optJSONArray("nodes").length()+" 个节点，请确认线路后连接";
    }
    private String versionName(){
        try{PackageInfo info=getPackageManager().getPackageInfo(getPackageName(),0);return info.versionName;}catch(Exception e){return "4.1";}
    }
    private void stat(LinearLayout box,String name,String value,int color){
        LinearLayout row=layout(true);pad(row,0,6);
        fill(row,label(name,14,dim,false));
        TextView right=label(value,14,color,true);right.setGravity(Gravity.END);row.addView(right);
        box.addView(row);
    }
    private void tools(JSONObject p){
        body.addView(label("本机状态",19,ink,true));gap(body,12);
        LinearLayout state=layout(false);state.setBackground(rounded(card,20));pad(state,16,12);
        boolean online=Tunnel.online();
        stat(state,"VPN",online?"已连接":"未连接",online?green:dim);
        stat(state,"订阅",p==null?"尚未导入":p.optString("name")+" · "+p.optJSONArray("nodes").length()+" 个节点",p==null?dim:ink);
        if(p!=null&&p.optLong("expire")>0){
            long expire=p.optLong("expire")*1000;
            stat(state,"代理订阅",expire<System.currentTimeMillis()?"已过期":
                new SimpleDateFormat("yyyy-MM-dd",Locale.CHINA).format(new Date(expire)),expire<System.currentTimeMillis()?alert:dim);
        }
        stat(state,"断线自动换点",autoSwitch?"已开启":"关闭",autoSwitch?green:dim);
        body.addView(state);gap(body,12);
        LinearLayout actions=layout(true);
        fill(actions,button("开始自查",true,()->runDiagnostics()));
        actions.addView(new Space(this),dp(8),1);
        fill(actions,button("修复可修复项",false,()->repairIssues()));
        body.addView(actions);
        if(checks.isEmpty()){
            small("自查会检查订阅文件、线路选择、VPN、内核和六路规则；不会访问外部网站，也不会改动订阅。");
        }else{
            gap(body,12);LinearLayout resultBox=layout(false);resultBox.setBackground(rounded(card,20));pad(resultBox,16,10);
            for(String item:checks){
                String[] parts=item.split("\\|",2);String level=parts.length>1?parts[0]:"warn",text=parts.length>1?parts[1]:item;
                int color="ok".equals(level)?green:"warn".equals(level)?dim:alert;
                LinearLayout row=layout(true);pad(row,0,8);
                row.addView(label("ok".equals(level)?"通过  ":"warn".equals(level)?"留意  ":"异常  ",12,color,true));
                TextView bodyText=label(text,14,ink,false);fill(row,bodyText);resultBox.addView(row);
            }
            body.addView(resultBox);
        }
        gap(body,20);body.addView(label("关于本机版",18,ink,true));gap(body,10);
        LinearLayout about=layout(false);about.setBackground(rounded(card,20));pad(about,16,15);
        about.addView(label("节点监控 · 独立 Android 版  v"+versionName(),16,ink,true));gap(about,8);
        about.addView(label("订阅、内核和分流规则都在这台手机上保存和运行；电脑关机、FlClash 未启动时也能独立使用。",13,dim,false));gap(about,8);
        about.addView(label("VPN 使用 IPv4，未配置 IPv6 透传；应用自身的订阅下载不经过 VPN。测速通过所选节点访问 gstatic.com，延迟仅代表本次请求。",13,dim,false));
        body.addView(about);
        if(Build.VERSION.SDK_INT>=33&&checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS)!=android.content.pm.PackageManager.PERMISSION_GRANTED){
            gap(body,12);body.addView(button("允许连接通知",false,()->requestPermissions(
                new String[]{android.Manifest.permission.POST_NOTIFICATIONS},53)));
            small("允许后可以从通知栏直接断开 VPN。");
        }
        gap(body,12);
        LinearLayout legal=layout(true);
        for(int i=0;i<NOTICES.length;i++){
            int n=i;
            if(i>0)legal.addView(new Space(this),dp(8),1);
            fill(legal,button(NOTICE_LABELS[i],false,()->{
                try{dialog().setTitle(NOTICE_LABELS[n]).setMessage(Engine.text(getAssets().open(NOTICES[n]),131072)).setPositiveButton("关闭",null).show();}
                catch(Exception e){warn("无法读取许可");}
            }));
        }
        body.addView(legal);
    }
    private void runDiagnostics(){
        if(!task.isEmpty()||Tunnel.busy)return;
        job("正在自查本机代理",()->{
            JSONObject p=db.active();List<String> out=new ArrayList<>();boolean repairable=false;
            if(p==null){
                out.add("warn|尚未导入订阅");
            }else{
                try{
                    byte[] raw=db.load(p);
                    if(raw.length>=8)out.add("ok|订阅文件完整 · "+p.optJSONArray("nodes").length()+" 个节点");
                    else out.add("error|订阅文件为空或损坏，请重新导入");
                }catch(Exception failure){out.add("error|订阅文件缺失，请重新导入");}
                int bad=db.invalidPicks(p);
                if(bad==0)out.add("ok|五条代理线路均已选择有效节点");
                else{out.add("error|有 "+bad+" 条线路选择了已移除节点，可点修复");repairable=true;}
                long expire=p.optLong("expire",0);
                if(expire>0)out.add(expire*1000<System.currentTimeMillis()?
                    "warn|代理订阅已过期，请向订阅服务续期后更新":"ok|代理订阅仍在有效期内");
                if(!Tunnel.online())out.add("warn|VPN 未连接，本轮只检查了本机订阅");
                else if(Tunnel.running==null||!Tunnel.running.alive())out.add("error|本机内核未运行，请断开后重连");
                else{
                    try{
                        JSONObject info=Tunnel.running.inspectRoutes();
                        out.add(info.optBoolean("tun")?"ok|VPN 已接管本机流量":"error|VPN 接口未启用");
                        out.add(info.optBoolean("mode")?"ok|运行模式：规则分流":"error|运行模式不是规则分流");
                        out.add(info.optBoolean("rules")?
                            "ok|六路分流规则完整（"+info.optInt("ruleCount")+" 条）":
                            "error|分流规则数量或兜底规则不完整");
                        JSONObject actual=info.optJSONObject("selections"),stored=p.optJSONObject("chosen");
                        boolean same=info.optBoolean("selected")&&actual!=null&&stored!=null;
                        if(same)for(String key:Engine.KEYS){
                            if("domestic".equals(key))continue;
                            if(!actual.optString(key).equals(stored.optString(key)))same=false;
                        }
                        if(same)out.add("ok|五条代理线路与保存的选择一致");
                        else{out.add("error|当前线路与保存的选择不一致，可点修复");repairable=true;}
                    }catch(Exception failure){out.add("error|无法读取内核状态，请断开后重试");}
                }
            }
            int ok=0,issues=0;
            for(String item:out)if(item.startsWith("ok|"))ok++;else issues++;
            final boolean canFix=repairable;
            main.post(()->{
                if(!isDestroyed()){checks.clear();checks.addAll(out);hasRepairable=canFix;render();}
            });
            return "自查完成 · "+ok+" 项正常"+(issues>0?" · "+issues+" 项需留意":"");
        });
    }
    private void repairIssues(){
        if(!task.isEmpty()||Tunnel.busy)return;
        if(Tunnel.online()){
            job("正在修复当前线路",()->{
                Engine engine=Tunnel.running;JSONObject p=db.active(),stored=p==null?null:p.optJSONObject("chosen");
                if(engine==null||engine!=Tunnel.running||stored==null)throw new Engine.Problem("连接状态已改变，请重新连接后再试");
                int fixed=0;
                Tunnel.manualTouchAt=android.os.SystemClock.elapsedRealtime();
                for(String key:Engine.KEYS){
                    if("domestic".equals(key))continue;
                    String want=stored.optString(key),current=engine.selected(key);
                    if(!want.equals(current)&&engine.names.contains(want)){engine.select(key,want);fixed++;}
                }
                if(fixed==0)return "当前线路正常，没有需要修复的选择";
                return "已恢复 "+fixed+" 条线路到保存的节点，请重新自查";
            });
        }else{
            job("正在修复本机订阅",()->{
                int fixed=db.repairPicks();
                if(fixed==0)return "当前没有可自动修复的订阅项";
                return "已修复 "+fixed+" 条失效线路选择，请重新自查";
            });
        }
    }
    @Override public void onRequestPermissionsResult(int code,String[] perms,int[] results){
        super.onRequestPermissionsResult(code,perms,results);
        if(code==53){
            if(results.length==0||results[0]!=android.content.pm.PackageManager.PERMISSION_GRANTED)note="通知未开启，仍可在连接页断开 VPN";
            else note="";
            render();
        }
    }
    @Override protected void onActivityResult(int request,int status,Intent data){
        super.onActivityResult(request,status,data);
        if(request==VPN){
            if(status==RESULT_OK)connect();else warn("未获得 VPN 授权，点连接可重新申请");
        }else if(request==FILE&&status==RESULT_OK&&data!=null&&data.getData()!=null&&idle()){
            if(!"content".equals(data.getData().getScheme())){warn("请选择设备上的订阅文件");return;}
            job("正在读取并校验节点",()->added(db.add(this,fileLabel,"",null,
                Engine.bytes(getContentResolver().openInputStream(data.getData()),Profiles.LIMIT),null)));
        }
    }
    private interface Work {String run() throws Exception;}
    private void job(String description,Work action){job(description,false,action);}
    private void job(String description,boolean measurement,Work action){
        if(!task.isEmpty()||Tunnel.busy)return;
        task=description;result="";note="";render();
        Runnable perform=()->{
            try{result=action.run();}
            catch(Exception e){result="操作未完成  ·  "+Tunnel.explain(e,"请检查网络、订阅和可用空间后重试");}
            finally{task="";main.post(()->{if(!isDestroyed())render();});}
        };
        if(measurement)new Thread(perform,"route-latency").start();
        else Tunnel.worker.execute(perform);
    }
}
