package io.routewatch.mobile;

import android.app.*;
import android.content.*;
import android.content.res.Configuration;
import android.graphics.*;
import android.graphics.drawable.*;
import android.net.VpnService;
import android.os.*;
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
    static final String[] NOTICES={"NOTICE.txt","Mihomo-LICENSE.txt"};
    private static final String[] NOTICE_LABELS={"组件与源码","Mihomo 许可"};
    private static volatile String task="";
    private static volatile boolean measuring;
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
        v.setOnClickListener(w->{if(task.isEmpty()&&!Tunnel.busy)action.run();});
        v.setFocusable(true);
    }
    private TextView button(String title,boolean primary,Runnable action){
        TextView v=label(title,15,primary?(night?0xff0d3535:Color.WHITE):green,true);
        v.setGravity(Gravity.CENTER);pad(v,17,13);v.setMinHeight(dp(48));
        click(v,primary?green:tint,17,action);return v;
    }
    private void small(String s){gap(body,12);body.addView(label(s,13,dim,false));}
    private void switchTab(int idx){tab=idx;note="";result="";render();scroll.scrollTo(0,0);}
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
        try{db=Profiles.get(this);}catch(Exception e){note="无法读取本机订阅，已保留原数据。请检查可用空间并重试";}
        render();
    }
    @Override protected void onSaveInstanceState(Bundle b){super.onSaveInstanceState(b);b.putInt("tab",tab);b.putString("file",fileLabel);}
    @Override public void onBackPressed(){if(tab!=0)switchTab(0);else super.onBackPressed();}
    private String stamp(){return Tunnel.state+Tunnel.message+task+result+Tunnel.busy+Tunnel.online();}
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
        if(measuredSession!=Tunnel.running){times.clear();measuredSession=null;}
        last=stamp();body.removeAllViews();bar.removeAllViews();clock=null;
        String[] pages={"连接","订阅","关于"};
        for(int i=0;i<3;i++){
            final int index=i;
            TextView link=label(pages[i],16,i==tab?green:dim,i==tab);
            pad(link,5,12);link.setGravity(Gravity.CENTER);link.setMinHeight(dp(48));
            link.setBackground(rounded(i==tab?tint:card,18));
            link.setOnClickListener(v->switchTab(index));fill(bar,link);
        }
        LinearLayout title=layout(true);
        fill(title,label(new String[]{"节点监控","我的订阅","关于"}[tab],27,ink,true));
        if(tab==0&&db!=null&&db.active()!=null)title.addView(button("换订阅",false,()->switchTab(1)));
        body.addView(title);gap(body,18);
        String feedback=feedback(tab,task,note,result,Tunnel.message);
        if(!feedback.isEmpty()){
            boolean issue=feedback.equals(Tunnel.message)||feedback.equals(note)||feedback.startsWith("操作未完成");
            TextView msg=label(feedback,14,issue?alert:green,true);
            pad(msg,12,12);msg.setBackground(rounded(card,12));body.addView(msg);gap(body,12);
        }
        if(db==null)return;
        if(tab==0)home(db.active());
        if(tab==1)sources();
        if(tab==2){
            body.addView(label("节点监控    4.0 预览版",19,ink,true));
            small("仅将订阅里的节点用于此设备，订阅链接保存在应用私有目录。不会自动将设置或流量同步到电脑。");
            small("VPN 采用 IPv4，开启时系统会限制未配置的 IPv6。应用自身的订阅下载不通过本 VPN。切换节点后，新连接按新规则生效。");
            small("测速会通过所选节点访问 www.gstatic.com。延迟只代表本次请求。");
            if(Build.VERSION.SDK_INT>=33&&checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS)!=android.content.pm.PackageManager.PERMISSION_GRANTED){
                gap(body,14);body.addView(button("允许连接通知",false,()->requestPermissions(
                    new String[]{android.Manifest.permission.POST_NOTIFICATIONS},53)));
                small("允许后可以从通知栏直接断开 VPN。");
            }
            for(int i=0;i<NOTICES.length;i++){
                int n=i;gap(body,14);body.addView(button(NOTICE_LABELS[i],false,()->{
                    try{dialog().setTitle(NOTICE_LABELS[n]).setMessage(Engine.text(getAssets().open(NOTICES[n]),131072)).setPositiveButton("关闭",null).show();}
                    catch(Exception e){warn("无法读取许可");}
                }));
            }
        }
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
        if(online&&measuring)power.setOnClickListener(v->{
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
            small("1   导入含节点的 Clash 订阅");small("2   为各类流量选择节点");small("3   点连接，确认系统 VPN 授权");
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
    private void choose(JSONObject p,String key,int index){
        JSONArray options=p.optJSONArray("nodes");
        List<String> names=new ArrayList<>();for(int i=0;i<options.length();i++)names.add(options.optString(i));
        ArrayAdapter<String> list=new ArrayAdapter<>(this,android.R.layout.simple_list_item_1,new ArrayList<>(names));
        EditText find=input("输入节点名筛选");
        String title=index<0?"五条代理线路统一选点":Engine.TITLES[index];
        AlertDialog dlg=dialog().setTitle(title).setView(find).setAdapter(list,(d,pos)->{
            String name=list.getItem(pos);
            Engine session=Tunnel.running;
            job("正在切换节点",()->{
                if(session!=Tunnel.running||Tunnel.busy)throw new Engine.Problem("连接状态已改变，请重新选择");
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
                if(e==Tunnel.running){
                    measuredSession=e;times.clear();times.putAll(measured);
                }
            });
            return "已测 "+measured.size()+" 个不同的节点";
        });
    }
    private void sources(){
        body.addView(button("＋  添加订阅",true,()->{if(idle())addDialog();}));
        small(Tunnel.online()?"请先断开 VPN，再添加、更新或切换订阅。":"订阅按设备保存。更新失败时保留原来的节点。");
        JSONArray profiles=db.list();
        for(int i=0;i<profiles.length();i++){
            JSONObject p=profiles.optJSONObject(i);String id=p.optString("id"),name=p.optString("name");
            boolean active=db.active()!=null&&id.equals(db.active().optString("id"));
            gap(body,16);LinearLayout box=layout(false);box.setBackground(rounded(card,20));pad(box,16,16);
            box.addView(label((active?"使用中    ":"")+name,17,active?green:ink,true));gap(box,8);
            String line=p.optJSONArray("nodes").length()+" 个节点    "+(p.optString("link").isEmpty()?"本地导入":"在线订阅");
            if(p.optLong("expire")>0)line+="\n到期日  "+new SimpleDateFormat("yyyy-MM-dd",Locale.CHINA).format(new Date(p.optLong("expire")*1000));
            if(p.optLong("total")>0)line+=String.format(Locale.CHINA,"\n已用 %.2f / %.2f GB",(p.optLong("upload")+p.optLong("download"))/1073741824d,p.optLong("total")/1073741824d);
            box.addView(label(line,14,dim,false));gap(box,14);
            LinearLayout row=layout(true);
            if(!active)fill(row,button("使用",true,()->{if(idle())job("正在切换订阅",()->{db.use(id);return "已切换至 "+name;});}));
            if(!p.optString("link").isEmpty())fill(row,button("更新",false,()->{
                if(idle())job("正在下载并核对节点",()->{db.download(this,name,p.optString("link"),p);return "订阅已更新";});
            }));
            fill(row,button("删除",false,()->{
                if(idle())dialog().setTitle("删除订阅？").setMessage("将从本机删除「"+name+"」及它的节点选择。")
                    .setNegativeButton("取消",null).setPositiveButton("删除",(d,n)->job("正在删除",()->{db.remove(id);return "已从本机删除";})).show();
            }));
            box.addView(row);body.addView(box);
        }
    }
    private boolean idle(){
        if(Tunnel.running!=null||Tunnel.busy){warn("请先在连接页断开 VPN");return false;}return task.isEmpty();
    }
    private EditText input(String hint){
        EditText field=new EditText(this);field.setHint(hint);field.setTextColor(ink);field.setHintTextColor(dim);
        field.setSingleLine(true);field.setTextSize(15);field.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        field.setFilters(new android.text.InputFilter[]{new android.text.InputFilter.LengthFilter(8192)});
        return field;
    }
    private void addDialog(){
        LinearLayout form=layout(false);pad(form,20,8);
        EditText label=input("订阅名称（选填）"),url=input("https://…");
        url.setInputType(InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_VARIATION_PASSWORD);
        form.addView(label);gap(form,8);form.addView(url);gap(form,10);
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
            dlg.dismiss();job("正在下载并校验节点",()->added(db.download(this,name,link,null)));
        });
    }
    private String added(JSONObject p){
        main.post(()->{if(!isDestroyed()){tab=0;times.clear();scroll.scrollTo(0,0);}});
        return "已导入 "+p.optJSONArray("nodes").length()+" 个节点，请确认线路后连接";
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
        measuring=measurement;task=description;result="";note="";render();
        Runnable perform=()->{
            try{result=action.run();}
            catch(Exception e){result="操作未完成  ·  "+Tunnel.explain(e,"请检查网络、订阅和可用空间后重试");}
            finally{measuring=false;task="";main.post(()->{if(!isDestroyed())render();});}
        };
        if(measurement)new Thread(perform,"route-latency").start();
        else Tunnel.worker.execute(perform);
    }
}
