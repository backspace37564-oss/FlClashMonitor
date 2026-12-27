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
    int paper,card,ink,dim,green,tint,alert;
    boolean night;
    private int tab;
    private String last="",note="";
    private NodePanel nodes;
    private MobileArt art;
    Appearance appearance;
    private boolean customizing;
    private NodeBook book;
    private JSONObject inspected;
    private Engine checkedEngine;
    private boolean checkedOnline;
    private String checkSummary="";
    private final TextView[] tabs=new TextView[4];
    private int lastPage=-1;
    private long nextExpiry;
    SharedPreferences prefs;
    private boolean autoSwitch;
    private final List<String> checks=new ArrayList<>();
    private boolean hasRepairable;
    // Retained only across configuration changes. No views, Activity or saved link in a Bundle.
    static final class Screen {
        final NodeBook book;
        final Requests requests=new Requests();
        volatile String[] retry;
        String[] draft;
        private String result="";
        private long revision;
        private Engine session;
        private long until;
        Screen(SharedPreferences prefs){book=new NodeBook(prefs);}
        void show(String text,long deadline){
            result=text;until=deadline;
            revision=Profiles.revision;session=Tunnel.running;
        }
        void clear(){result="";until=0;session=null;}
        String message(){
            if(revision!=Profiles.revision||session!=Tunnel.running||(until>0&&SystemClock.elapsedRealtime()>=until))clear();
            return result;
        }
    }
    private Screen screen;
    private AlertDialog importing;
    private Runnable captureDraft;
    static final String[] NOTICES={"NOTICE.txt","Mihomo-LICENSE.txt"};
    private static final String[] NOTICE_LABELS={"组件与源码","Mihomo 许可"};
    private static volatile String task="";
    private static final String FILE_JOB="正在读取并校验节点",LINK_JOB="正在下载并校验节点";
    private static final int VPN=51,FILE=52;
    static final class Result {
        final int request,status;
        final String value;
        final android.net.Uri uri;
        Result(int request,int status,String value,android.net.Uri uri){
            this.request=request;this.status=status;this.value=value;this.uri=uri;
        }
    }
    // Main-thread data only. Keep one result per outstanding request across
    // rotation, never a callback that captures the previous Activity.
    static final class Requests {
        String vpnTarget,fileLabel,share="";
        final ArrayDeque<Result> pending=new ArrayDeque<>();
        void receive(int code,int status,android.net.Uri uri){
            if(code==VPN&&vpnTarget!=null){
                pending.add(new Result(code,status,vpnTarget,null));
                vpnTarget=null;
            }else if(code==FILE&&fileLabel!=null){
                pending.add(new Result(code,status,fileLabel,uri));
                fileLabel=null;
            }
        }
        void failedOpen(){pending.clear();vpnTarget=fileLabel=null;}
    }
    private boolean liveHost(){return !isFinishing()&&!isDestroyed();}
    int dp(int n){return Math.round(n*getResources().getDisplayMetrics().density);}
    GradientDrawable rounded(int color,int r){
        GradientDrawable d=new GradientDrawable();d.setColor(color);d.setCornerRadius(dp(r));return d;
    }
    LinearLayout layout(boolean row){
        LinearLayout l=new LinearLayout(this);l.setOrientation(row?0:1);l.setGravity(Gravity.CENTER_VERTICAL);return l;
    }
    void pad(View v,int x,int y){v.setPadding(dp(x),dp(y),dp(x),dp(y));}
    private void gap(LinearLayout box,int height){box.addView(new Space(this),1,dp(height));}
    void fill(LinearLayout parent,View child){parent.addView(child,new LinearLayout.LayoutParams(0,-2,1));}
    TextView label(String s,int size,int color,boolean strong){
        TextView v=new TextView(this);v.setText(s);v.setTextColor(color);v.setTextSize(size);
        v.setIncludeFontPadding(false);v.setLineSpacing(dp(2),1);
        if(strong)v.setTypeface(Typeface.create("sans-serif-medium",Typeface.BOLD));
        return v;
    }
    void click(View v,int bg,int radius,Runnable action){
        v.setBackground(new RippleDrawable(android.content.res.ColorStateList.valueOf(0x2853c7aa),rounded(bg,radius),null));
        v.setOnClickListener(w->{if(task.isEmpty()&&!Tunnel.busy){Tunnel.notice="";action.run();}});
        available(v,task.isEmpty()&&!Tunnel.busy);
    }
    private void available(View v,boolean enabled){
        v.setEnabled(enabled);v.setClickable(enabled);v.setFocusable(enabled);
        v.setAlpha(enabled?1f:.48f);
    }
    private TextView button(String title,boolean primary,Runnable action){
        TextView v=label(title,15,primary?(night?0xff0d3535:Color.WHITE):green,true);
        v.setGravity(Gravity.CENTER);pad(v,17,13);v.setMinHeight(dp(48));
        click(v,primary?green:tint,17,action);return v;
    }
    private void small(String s){gap(body,12);body.addView(label(s,13,dim,false));}
    void clearFeedback(){note="";screen.clear();Tunnel.notice="";}
    void switchTab(int idx){
        if(idx<0||idx>=tabs.length)return;
        if(idx==tab){
            if(customizing)showAppearance(false);
            else if(tab==3)nodes.dismissOptions();
            else{
                if(appearance.animate())scroll.smoothScrollTo(0,0);
                else scroll.scrollTo(0,0);
            }
            return;
        }
        customizing=false;
        if(tab==3&&idx!=3)nodes.leave();
        tab=idx;clearFeedback();render();scroll.scrollTo(0,0);
    }
    boolean valid(JSONObject p){
        return p!=null&&db!=null&&!db.catalog.locked&&p==db.active()&&task.isEmpty()&&!Tunnel.busy;
    }
    String sourceTitle(JSONObject p){return Profiles.sourceTitle(p,db.list());}
    boolean sameSource(String blob,Engine e){
        JSONObject active=db==null?null:db.active();
        return !isDestroyed()&&active!=null&&e==Tunnel.running&&blob.equals(active.optString("blob"));
    }
    private int dialogTheme(){return night?AlertDialog.THEME_DEVICE_DEFAULT_DARK:AlertDialog.THEME_DEVICE_DEFAULT_LIGHT;}
    AlertDialog.Builder dialog(){return new AlertDialog.Builder(this,dialogTheme());}
    void warn(String text){note=text;render();}
    @Override public void onCreate(Bundle state){
        prefs=getSharedPreferences(Tunnel.PREFS,MODE_PRIVATE);
        appearance=new Appearance(prefs);
        night=appearance.night(getResources().getConfiguration());
        setTheme(night?android.R.style.Theme_Material_NoActionBar:android.R.style.Theme_Material_Light_NoActionBar);
        super.onCreate(state);
        art=new MobileArt(this);
        paper=night?0xff0e171d:0xfff3f6f9;card=night?0xff1a2931:0xffffffff;
        ink=night?0xfff1f5fa:0xff102235;dim=night?0xffacbdc6:0xff526676;
        appearance.apply(this);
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
        body=layout(false);pad(body,18,16);scroll.addView(body,-1,-2);
        base.addView(scroll,new LinearLayout.LayoutParams(-1,0,1));
        if(state!=null){
            tab=state.getInt("tab");
            customizing=tab==2&&state.getBoolean("appearance");
        }else tab=appearance.startTab();
        if(tab<0||tab>=tabs.length)tab=0;
        autoSwitch=prefs.getBoolean(Tunnel.AUTO_SWITCH,false);
        Object retained=getLastNonConfigurationInstance();
        screen=retained instanceof Screen?(Screen)retained:new Screen(prefs);
        if(state!=null&&retained==null){
            screen.requests.fileLabel=state.getString("file");
            screen.requests.vpnTarget=state.getString("vpnTarget");
        }
        if(state==null)screen.requests.share=sharedLink(getIntent());
        book=screen.book;
        book.expire(SystemClock.elapsedRealtime());
        nodes=new NodePanel(this,book,state);nodes.setVisibility(View.GONE);
        base.addView(nodes,new LinearLayout.LayoutParams(-1,0,1));
        bar=layout(true);bar.setBackgroundColor(card);pad(bar,8,6);base.addView(bar,-1,-2);
        String[] pages={"连接","订阅","自查","节点"};
        for(int index:new int[]{0,3,1,2}){
            TextView item=tabs[index]=label(pages[index],12,dim,true);
            pad(item,2,6);item.setMinHeight(dp(52));item.setGravity(Gravity.CENTER);
            item.setContentDescription(index==3?"全部节点":pages[index]);
            item.setOnClickListener(v->switchTab(index));fill(bar,item);
        }
        setContentView(base);
        db=Profiles.cached();
        if(db==null)openProfiles();
        else profilesReady();
    }
    private boolean opening;
    private void openProfiles(){
        opening=true;
        render();
        ProfileIO.jobs.execute(()->{
            try{
                Profiles loaded=Profiles.get(getApplicationContext());
                main.post(()->{
                    if(!liveHost())return;
                    db=loaded;opening=false;
                    profilesReady();
                });
            }catch(Exception unavailable){
                main.post(()->{
                    if(!liveHost())return;
                    opening=false;
                    screen.requests.failedOpen();
                    warn("无法读取本机订阅，已保留原数据。请检查可用空间，重新读取后再发起操作");
                });
            }
        });
    }
    private void profilesReady(){
        render();
        drainResults();
        String[] draft=screen.draft;screen.draft=null;
        if(draft!=null&&db!=null&&!db.catalog.locked)addDialog(draft[0],draft[1],"已恢复未提交的内容，请核对后导入。");
        consumeShare();
    }
    @Override protected void onSaveInstanceState(Bundle b){
        super.onSaveInstanceState(b);
        b.putInt("tab",tab);b.putString("file",screen.requests.fileLabel);
        b.putBoolean("appearance",customizing);
        b.putString("vpnTarget",screen.requests.vpnTarget);nodes.save(b);
    }
    @Override protected void onNewIntent(Intent intent){
        super.onNewIntent(intent);
        if(!liveHost())return;
        String link=sharedLink(intent);
        if(link.isEmpty())return;
        if(!screen.requests.share.isEmpty()||(importing!=null&&importing.isShowing())){
            shareConflict();return;
        }
        screen.requests.share=link;
        if(db!=null&&!opening)consumeShare();
    }
    @Override public void onBackPressed(){
        if(customizing)showAppearance(false);
        else if(tab==3&&nodes.dismissOptions())return;
        else if(tab!=0)switchTab(0);
        else super.onBackPressed();
    }
    void showAppearance(boolean visible){
        boolean changed=visible!=customizing;
        customizing=visible;
        render();
        if(changed)scroll.scrollTo(0,0);
    }
    @Override public Object onRetainNonConfigurationInstance(){
        if(importing!=null&&importing.isShowing())captureDraft.run();
        return screen;
    }
    private String stamp(){return Tunnel.state+Tunnel.message+Tunnel.notice+task+screen.message()+Tunnel.busy+Tunnel.online()+
        Tunnel.maintaining+":"+Tunnel.since+":"+Profiles.revision+autoSwitch+checks.size()+hasRepairable+(screen.retry!=null)+(db!=null&&db.catalog.locked)+(db!=null&&db.catalog.unsynced);}
    private final Runnable tick=new Runnable(){
        public void run(){
            long now=SystemClock.elapsedRealtime();
            boolean expired=false;
            if(now>=nextExpiry){
                nextExpiry=now+1500;
                expired=book.expire(now);
            }
            if(expired||!last.equals(stamp()))render();
            if(clock!=null&&Tunnel.online()){
                long elapsed=(SystemClock.elapsedRealtime()-Tunnel.since)/1000;
                clock.setText(String.format(Locale.US,"本机 VPN    %02d:%02d:%02d",elapsed/3600,elapsed/60%60,elapsed%60));
            }
            main.postDelayed(this,600);
        }
    };
    @Override protected void onResume(){super.onResume();nextExpiry=0;last="";tick.run();}
    @Override protected void onPause(){main.removeCallbacks(tick);nodes.cancel(true);super.onPause();}
    @Override protected void onDestroy(){
        if(importing!=null)importing.dismiss();
        nodes.destroy();super.onDestroy();
    }

    private static boolean failed(String text){
        return text.startsWith("操作未完成")||text.startsWith("部分更新失败");
    }
    static String feedback(int tab,String task,String note,String result,String connectionError){
        if(tab==0&&!connectionError.isEmpty()){
            String current=!task.isEmpty()?task:!note.isEmpty()?note:failed(result)?result:"";
            return current.isEmpty()||current.equals(connectionError)?connectionError:connectionError+"\n"+current;
        }
        if(!task.isEmpty())return task;
        return note.isEmpty()?result:note;
    }
    private void render(){
        last=stamp();
        JSONObject source=db==null?null:db.active();
        boolean connected=Tunnel.online();
        boolean changed=book.bind(source,Tunnel.running);
        if(!checks.isEmpty()&&(changed||inspected!=source||checkedEngine!=Tunnel.running||checkedOnline!=connected)){
            clearChecks();
        }
        clock=null;
        boolean locked=db!=null&&db.catalog.locked;
        boolean showList=tab==3&&source!=null&&!locked;
        if(!showList&&nodes.getVisibility()==View.VISIBLE)nodes.leave();
        scroll.setVisibility(showList?View.GONE:View.VISIBLE);
        nodes.setVisibility(showList?View.VISIBLE:View.GONE);
        if(lastPage!=tab){
            for(int i=0;i<tabs.length;i++){
                TextView t=tabs[i];
                art.tab(t,i,i==tab);
                t.setTextColor(i==tab?green:dim);t.setSelected(i==tab);
                t.setBackground(new RippleDrawable(android.content.res.ColorStateList.valueOf(0x2553c7aa),rounded(i==tab?tint:card,18),null));
            }
            View page=showList?nodes:scroll;
            if(lastPage>=0&&appearance.animate()){
                page.animate().cancel();page.setAlpha(.83f);page.setTranslationY(dp(5));
                page.animate().alpha(1f).translationY(0).setDuration(170).setInterpolator(new android.view.animation.DecelerateInterpolator()).start();
            }
            lastPage=tab;
        }
        String result=screen.message();
        String feedback=feedback(tab,task,note,result,Tunnel.message);
        if(feedback.isEmpty()&&Tunnel.maintaining)feedback="正在检查当前线路和备用节点";
        if(feedback.isEmpty()&&!Tunnel.notice.isEmpty())feedback=Tunnel.notice;
        boolean notice=!feedback.isEmpty()&&(feedback.equals(Tunnel.notice)||feedback.startsWith("正在检查当前线路"));
        boolean issue=!notice&&!feedback.isEmpty()&&((tab==0&&!Tunnel.message.isEmpty())||feedback.equals(Tunnel.message)||(feedback.equals(note)&&!feedback.equals(checkSummary))||failed(feedback));
        if(showList){nodes.bind(source,feedback,issue);return;}
        body.removeAllViews();
        LinearLayout title=layout(true);
        if(locked||tab!=2)customizing=false;
        fill(title,label(locked?"恢复订阅":customizing?"外观与启动":
            new String[]{"节点监控","订阅管理","自查与工具","全部节点"}[tab],25,ink,true));
        if(tab==2&&!locked)title.addView(button(customizing?"完成":"外观",false,()->showAppearance(!customizing)));
        if(tab==0&&source!=null&&!locked)title.addView(button(db.list().length()>1?"换订阅":"管理订阅",false,()->switchTab(1)));
        body.addView(title);gap(body,tab==0&&source!=null?10:14);
        if(customizing){appearance.draw(this,body);return;}
        if(!feedback.isEmpty()){
            boolean first=source==null&&db!=null&&!locked&&tab!=2&&(FILE_JOB.equals(task)||LINK_JOB.equals(task));
            showFeedback(feedback,issue,first);
            if(first)return;
        }
        if(db==null){
            if(opening)small("正在读取并保护本机订阅…");
            else body.addView(button("重新读取订阅",false,()->{clearFeedback();openProfiles();}));
            return;
        }
        if(locked){recovery();return;}
        if(db.catalog.unsynced){
            small("订阅已保存，恢复副本尚未同步。请确认手机有可用空间。");
            gap(body,8);body.addView(button("重建恢复副本",false,()->job("正在核对订阅目录",()->{
                db.resync();return "恢复副本已同步";
            })));gap(body,12);
        }
        if((tab==0||tab==3)&&source==null){onboarding();return;}
        if(tab==0)home(source);
        if(tab==1)sources();
        if(tab==2)tools(db.active());
    }
    private void showFeedback(String text,boolean issue,boolean first){
        LinearLayout box=layout(true);
        box.setBackground(rounded(first?0xff102f35:card,first?22:14));
        pad(box,first?18:12,first?22:8);
        int color=issue?alert:green;
        if(!task.isEmpty()){
            ProgressBar progress=new ProgressBar(this,null,android.R.attr.progressBarStyleSmall);
            progress.setIndeterminate(true);
            progress.setIndeterminateTintList(android.content.res.ColorStateList.valueOf(first?0xffa8f4d2:color));
            progress.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO);
            int size=dp(first?28:20);
            box.addView(progress,size,size);
            box.addView(new Space(this),dp(12),1);
        }
        LinearLayout copy=layout(false);
        TextView msg=label(text,first?17:14,first?Color.WHITE:color,true);
        msg.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        copy.addView(msg);
        if(first){
            gap(copy,6);
            copy.addView(label("导入成功后可先选节点，再手动连接 VPN。",14,0xffdbefec,false));
        }
        fill(box,copy);body.addView(box);gap(body,8);
    }
    private void clearChecks(){
        checks.clear();hasRepairable=false;inspected=null;checkedEngine=null;
        if(note.equals(checkSummary))note="";
        checkSummary="";
    }
    private void recovery(){
        LinearLayout box=layout(false);
        box.setBackground(rounded(card,20));pad(box,18,20);body.addView(box);
        box.addView(label("暂时无法读取订阅目录",19,ink,true));gap(box,8);
        if(db.catalog.uncertain){
            box.addView(label("上次写入未能确认。请先断开 VPN，再重新读取主目录并核对订阅与选点。",14,dim,false));
            gap(box,12);
            if(Tunnel.online())box.addView(button("先断开 VPN",false,()->startService(new Intent(this,Tunnel.class).setAction(Tunnel.STOP))));
            else box.addView(button("重新核对主目录",true,()->job("正在重新读取主目录",()->{
                db.recheck();
                return "已重新读取主目录，请核对订阅和选点后重建恢复副本";
            })));
            return;
        }
        box.addView(label("原有文件已保留。请先恢复本机副本。若本机密钥已丢失，副本也无法解密，可重置订阅目录后重新导入。",14,dim,false));
        gap(box,18);box.addView(button("从本机副本恢复",true,()->recover(false)));
        gap(box,8);box.addView(button("重置订阅目录",false,()->recover(true)));
        if(Tunnel.online()){
            gap(box,10);box.addView(button("先断开 VPN",false,()->startService(new Intent(this,Tunnel.class).setAction(Tunnel.STOP))));
        }
    }
    private void recover(boolean empty){
        if(Tunnel.online()){warn("请先断开 VPN 再恢复订阅");return;}
        dialog().setTitle(empty?"重置订阅目录？":"恢复本机订阅？")
            .setMessage(empty?"旧索引和节点将留档。重置后列表为空，需重新导入订阅。丢失密钥的旧文件无法恢复，旧版应用也无法读取加密目录。":
                "将用通过核对的本机副本重建目录。原索引会留档，不会联网下载。")
            .setNegativeButton("取消",null).setPositiveButton(empty?"确认重置":"恢复",(d,i)->{
                tab=1;job("正在核对本机订阅",()->{
                    int count=db.recover(empty);
                    return empty?"已建立空目录，旧文件已保留":"已恢复 "+count+" 份订阅，请核对节点后连接";
                });
            }).show();
    }
    private void onboarding(){
        LinearLayout hero=layout(false);
        hero.setBackground(rounded(0xff102f35,26));pad(hero,20,22);
        hero.addView(label("独立模式",13,0xffa1dec9,true));gap(hero,8);
        hero.addView(label("添加第一份订阅",23,Color.WHITE,true));gap(hero,7);
        hero.addView(label("从服务商获取链接，或选择已有的配置文件。",14,0xffdbefec,false));
        gap(hero,18);
        TextView link=button("订阅链接",false,()->{if(idle()){switchTab(1);addDialog();}});
        TextView file=button("本地文件",false,()->{if(idle()){switchTab(1);openFile("");}});
        for(TextView item:new TextView[]{link,file}){
            item.setTextColor(0xff0b3933);pad(item,12,11);
            item.setBackground(new RippleDrawable(android.content.res.ColorStateList.valueOf(0x33539596),
                rounded(item==link?0xffa8f4d2:0xffeff7f5,15),null));
        }
        boolean stack=getResources().getConfiguration().screenWidthDp<365||
            getResources().getConfiguration().fontScale>1.17f;
        if(stack){
            art.leading(link,"link",0xff0b3933);art.leading(file,"file",0xff0b3933);
            hero.addView(link);gap(hero,8);hero.addView(file);
        }else{
            LinearLayout row=layout(true);fill(row,link);row.addView(new Space(this),dp(9),1);
            fill(row,file);hero.addView(row);
        }
        body.addView(hero);gap(body,24);
        body.addView(label("导入之后",18,ink,true));gap(body,12);
        LinearLayout list=layout(false);list.setBackground(rounded(card,21));pad(list,16,6);
        String[][] steps={{"grid","选择节点","为各个服务选节点，也能统一选点。"},
            {"home","连接 VPN","首次连接需在系统弹窗中允许。"},
            {"health","检查线路","自查可以核对当前分流和节点。"}};
        for(String[] step:steps){
            LinearLayout row=layout(false);pad(row,0,13);
            TextView caption=label(step[1],16,ink,true);
            art.leading(caption,step[0],green);row.addView(caption);
            gap(row,4);
            TextView copy=label(step[2],14,dim,false);copy.setPaddingRelative(dp(30),0,0,0);row.addView(copy);
            list.addView(row);
        }
        body.addView(list);
        small("订阅仅保存在这台设备上，无需启动电脑或 FlClash。");
    }

    private void home(JSONObject p){
        boolean online=Tunnel.online();
        LinearLayout hero=layout(true);hero.setBackground(rounded(0xff102f35,26));pad(hero,18,13);
        LinearLayout l=layout(false);fill(hero,l);
        clock=label(online?"本机 VPN":"独立模式",13,0xffa1dec9,true);l.addView(clock);
        gap(l,9);
        l.addView(label(online?Tunnel.state:"已连接".equals(Tunnel.state)?"正在核对":Tunnel.state,25,Color.WHITE,true));
        gap(l,8);
        TextView sub=label(sourceTitle(p),14,0xffdbefec,false);
        sub.setMaxLines(2);l.addView(sub);
        boolean connecting=Tunnel.busy&&"正在连接".equals(Tunnel.state);
        TextView power=label(connecting?"取消":Tunnel.busy?"稍候":online?"断开":"连接",18,0xff0a3332,true);
        power.setGravity(Gravity.CENTER);power.setContentDescription(online?"断开本机 VPN":"连接本机 VPN");
        click(power,online?0xfff2fbf6:0xffa8f4d2,50,()->{
            if(online!=Tunnel.online()){render();return;}
            note="";screen.clear();
            if(online){startService(new Intent(this,Tunnel.class).setAction(Tunnel.STOP));return;}
            try {
                if(screen.requests.vpnTarget!=null||!valid(p))return;
                String target=Tunnel.target(p);
                Intent ask=VpnService.prepare(this);
                if(ask!=null){
                    screen.requests.vpnTarget=target;
                    startActivityForResult(ask,VPN);
                }else connect(target);
            }catch(Exception error){screen.requests.vpnTarget=null;warn("无法申请 VPN 权限，请检查系统设置");}
        });
        if(connecting||(online&&!task.isEmpty()&&!Tunnel.busy))available(power,true);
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
        gap(body,8);LinearLayout head=layout(true);
        Configuration config=getResources().getConfiguration();
        boolean split=online&&(config.screenWidthDp<355||config.fontScale>1.2f);
        if(split){body.addView(label("策略组",18,ink,true));gap(body,6);}
        else fill(head,label("策略组",18,ink,true));
        TextView unifyButton=button("统一选点",false,()->unify(p));
        if(split)fill(head,unifyButton);else head.addView(unifyButton);
        if(online){
            head.addView(new Space(this),dp(8),1);
            TextView test=button("测已选",false,()->measure(p));
            if(split)fill(head,test);else head.addView(test);
        }
        body.addView(head);gap(body,6);
        boolean compact=appearance.dense()&&config.screenWidthDp>=340&&config.fontScale<=1.15f;
        LinearLayout rows=layout(false);rows.setBackground(rounded(card,21));body.addView(rows);
        for(int i=0;i<Engine.KEYS.length;i++){
            String k=Engine.KEYS[i];boolean direct=k.equals("domestic");
            String node=direct?"直连":pick(p,k);
            if(node.isEmpty())node="待选 · 点此重新选择";
            LinearLayout row=layout(true);pad(row,15,compact?8:7);row.setMinimumHeight(dp(compact?50:52));
            art.service(row,k);
            boolean held=!direct&&prefs.getBoolean(Tunnel.holdKey(p,k),false);
            LinearLayout left=layout(false);
            left.addView(label(Engine.TITLES[i],compact?14:16,ink,true));
            TextView current=label(node,14,direct?green:dim,false);current.setMaxLines(compact?1:2);
            current.setEllipsize(android.text.TextUtils.TruncateAt.END);
            if(compact){
                row.addView(left);current.setGravity(Gravity.END);pad(current,7,0);fill(row,current);
            }else{
                gap(left,2);left.addView(current);fill(row,left);
            }
            if(!direct){
                Integer ms=book.delay(node);
                if(online&&ms!=null)row.addView(label(NodeBook.display(ms),13,ms>0?green:ms==0?alert:dim,false));
                if(held){
                    if(compact)left.addView(label("本组固定",12,green,false));
                    else row.addView(label("  固定",12,green,true));
                }
                row.addView(label("  ›",21,dim,false));int j=i;
                click(row,Color.TRANSPARENT,14,()->{nodes.selectGroup(j);switchTab(3);});
            }
            rows.addView(row,-1,-2);
            if(i<5){View hair=new View(this);hair.setBackgroundColor(paper);rows.addView(hair,-1,dp(1));}
        }
        if(online&&!connectionNotifications()){
            small("连接通知已关闭，仍可在此断开。可在「自查」查看通知设置。");
        }
        gap(body,16);
        LinearLayout guard=layout(true);guard.setBackground(rounded(card,20));pad(guard,16,15);
        LinearLayout guardText=layout(false);
        guardText.addView(label("自动换点",16,ink,true));gap(guardText,4);
        TextView guardNote=label("每 "+Tunnel.interval(prefs)+" 秒巡检。点策略组，在「选项」里设置模式和地区。手动选点后暂停 2 分钟。",13,dim,false);
        guardNote.setMaxLines(4);guardText.addView(guardNote);fill(guard,guardText);
        Switch guardSwitch=new Switch(this);
        guardSwitch.setChecked(prefs.getBoolean(Tunnel.AUTO_SWITCH,false));
        guardSwitch.setContentDescription("自动换点");
        guardSwitch.setThumbTintList(android.content.res.ColorStateList.valueOf(autoSwitch?green:dim));
        guardSwitch.setTrackTintList(android.content.res.ColorStateList.valueOf(autoSwitch?tint:paper));
        guardSwitch.setOnCheckedChangeListener((button,enabled)->{
            prefs.edit().putBoolean(Tunnel.AUTO_SWITCH,enabled).apply();autoSwitch=enabled;
            Tunnel.policyChanged();note="";screen.show(enabled?"已开启自动换点，已固定的线路保持不变":"已关闭自动换点",0);render();
        });
        guardSwitch.setMinHeight(dp(48));guardSwitch.setMinWidth(dp(48));
        available(guardSwitch,task.isEmpty()&&!Tunnel.busy);
        guard.addView(guardSwitch);
        gap(guardText,6);
        TextView timer=label("更改巡检间隔  ›",14,green,true);timer.setMinHeight(dp(48));timer.setGravity(Gravity.CENTER_VERTICAL);
        click(timer,Color.TRANSPARENT,12,this::intervalDialog);guardText.addView(timer);
        body.addView(guard);
        small("统一选点会同步五条代理线路，国产模型仍直连。"+(online?"切换后仅影响新连接。":"连接后生效，可独立切换。"));
    }
    private void connect(String requested){
        if(!liveHost())return;
        if(Tunnel.online()){render();return;}
        if(!idle())return;
        if(!Tunnel.matches(requested,db.active())){warn("订阅已变化，请核对后重新连接");return;}
        try{
            if(VpnService.prepare(this)!=null){warn("VPN 授权已失效，请重新连接");return;}
            startForegroundService(new Intent(this,Tunnel.class).putExtra(Tunnel.TARGET,requested));
        }
        catch(Exception e){warn("无法启动 VPN，请检查系统的后台运行权限");}
    }
    static final int[] PERIODS={30,60,120,300};
    static final String[] PERIOD_NAMES={"30 秒","60 秒","2 分钟","5 分钟"};
    int periodChoice(){
        int current=Tunnel.interval(prefs);
        for(int i=0;i<PERIODS.length;i++)if(PERIODS[i]==current)return i;
        return 1;
    }
    void setPeriod(int index){
        if(index<0||index>=PERIODS.length||!idle())return;
        int period=PERIODS[index];
        prefs.edit().putInt(Tunnel.INTERVAL,period).apply();Tunnel.policyChanged();
        note="";String text="巡检间隔已设为 "+period+" 秒"+(autoSwitch?"":"，自动换点仍关闭");
        screen.show(text,0);render();Toast.makeText(this,text,Toast.LENGTH_SHORT).show();
    }
    void intervalDialog(){
        dialog().setTitle("自动换点巡检间隔").setSingleChoiceItems(PERIOD_NAMES,periodChoice(),(d,i)->{
            d.dismiss();setPeriod(i);
        }).setNegativeButton("取消",null).show();
    }
    String pick(JSONObject p,String k){
        JSONObject picked=p.optJSONObject("chosen");
        return picked==null?"":picked.optString(k);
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
    void unify(JSONObject p){choose(p,"all",-1,false);}
    static boolean samePayload(JSONObject old,JSONObject now){
        return old!=null&&now!=null&&!old.optString("id").isEmpty()&&!old.optString("blob").isEmpty()
            &&old.optString("id").equals(now.optString("id"))&&old.optString("blob").equals(now.optString("blob"));
    }
    void applyNode(JSONObject p,int index,String name,Engine expectedSession){
        if(!valid(p)||expectedSession!=Tunnel.running){warn("订阅或连接已变化，请重新选择");return;}
        String key=index<0?"all":Engine.KEYS[index];
        String title=index<0?"五条代理线路":Engine.TITLES[index];
        Tunnel.manualChoice();
        job(expectedSession==null?"正在保存选点":"正在核对线路",()->{
            JSONObject now=db.active();
            if(expectedSession!=Tunnel.running||Tunnel.busy||(p!=now&&(expectedSession==null||index<0||!samePayload(p,now))))
                throw new Engine.Problem("连接状态已改变，请重新选择");
            db.route(expectedSession,now,key,name,()->Tunnel.rollbackFailed(expectedSession));
            return title+" 已选 "+name+(expectedSession==null?"，连接时生效":"，新连接生效");
        });
    }
    private void choose(JSONObject p,String key,int index,boolean preview){
        JSONArray options=p.optJSONArray("nodes");
        Engine expected=Tunnel.running;
        List<String> names=new ArrayList<>();
        for(int i=0;i<options.length();i++)if(!Engine.infoNode(options.optString(i)))names.add(options.optString(i));
        if(names.isEmpty()){warn("订阅没有可用的代理节点");return;}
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
            if(index<0){
                dialog().setTitle("五条代理线路都改为此节点？")
                    .setMessage(name+"\n\nGoogle、Codex、Claude、Muse 和其他流量将统一选点，包括已固定的线路。国产模型仍然直连。")
                    .setNegativeButton("取消",null).setPositiveButton("统一选点",(dialog,i)->applyNode(p,index,name,expected)).show();
            }else applyNode(p,index,name,expected);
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
                if(e!=Tunnel.running||p!=db.active()||!Tunnel.online())return "";
                if(key.equals("domestic"))continue;
                String node=pick(p,key);
                if(measured.containsKey(node))continue;
                if(node.isEmpty()||Engine.infoNode(node))continue;
                measured.put(node,NodeBook.probe(e,node));
            }
            int ok=0;for(int ms:measured.values())if(ms>0)ok++;
            String summary="已选节点 "+ok+" / "+measured.size()+" 可测通，结果在各组共享 10 分钟";
            long finished=SystemClock.elapsedRealtime();
            main.post(()->{
                if(db.active()!=p||e!=Tunnel.running||!Tunnel.online()||!book.matches(p,e)
                        ||SystemClock.elapsedRealtime()-finished>=NodeBook.TTL)return;
                for(Map.Entry<String,Integer> item:measured.entrySet())
                    book.record(item.getKey(),item.getValue(),finished);
                screen.show(summary,finished+NodeBook.TTL);
            });
            return "";
        });
    }
    private void action(LinearLayout row,TextView item){
        boolean stacked=row.getOrientation()==LinearLayout.VERTICAL;
        if(row.getChildCount()>0){
            if(stacked)gap(row,8);
            else row.addView(new Space(this),dp(8),1);
        }
        pad(item,8,11);
        if(stacked)row.addView(item,-1,-2);
        else fill(row,item);
    }
    private void sources(){
        JSONArray profiles=db.list();
        boolean onlineProfiles=false;
        List<JSONObject> originals=new ArrayList<>();
        for(int i=0;i<profiles.length();i++){
            JSONObject row=profiles.optJSONObject(i);
            if(!row.has("sourceGroups"))originals.add(row);
            if(!row.optString("link").isEmpty())onlineProfiles=true;
        }
        Configuration config=getResources().getConfiguration();
        boolean stack=config.screenWidthDp<320||config.fontScale>1.3f;
        LinearLayout actions=layout(!stack);
        action(actions,button("订阅链接",true,()->{if(idle())addDialog();}));
        action(actions,button("本地文件",false,()->{if(idle())openFile("");}));
        body.addView(actions);
        if(onlineProfiles){
            gap(body,8);
            body.addView(button("更新所有在线订阅",false,()->{if(idle())updateAll();}));
        }
        if(originals.size()>=2){
            gap(body,8);
            body.addView(button("聚合多个来源的节点",false,()->{if(idle())aggregate(profiles,originals);}));
        }
        String[] retry=screen.retry;
        if(retry!=null){
            gap(body,10);
            body.addView(button("重试上次导入",false,()->{if(idle()&&screen.retry==retry)importLink(retry[0],retry[1],null);}));
        }
        if(profiles.length()>0)small(Tunnel.online()?"新增订阅不会切换当前连接。切换前会验证所选节点。":
            "订阅保存在本机。更新失败时保留原有节点。");
        if(profiles.length()==0){
            gap(body,16);LinearLayout empty=layout(false);empty.setBackground(rounded(card,20));pad(empty,18,18);
            empty.addView(label("还没有订阅",17,ink,true));gap(empty,8);
            empty.addView(label("选择「订阅链接」粘贴 HTTPS 地址，或点「本地文件」导入。导入后可先选节点，再连接 VPN。",14,dim,false));
            body.addView(empty);return;
        }
        JSONObject current=db.active();
        for(int i=0;i<profiles.length();i++){
            JSONObject p=profiles.optJSONObject(i);String id=p.optString("id"),name=Profiles.sourceTitle(p,profiles);
            boolean active=current!=null&&id.equals(current.optString("id"));
            gap(body,16);LinearLayout box=layout(false);
            box.setBackground(rounded(active?(night?0xff173733:0xffe9f7f2):card,20));pad(box,16,16);
            box.addView(label((active?"使用中    ":"")+name,17,active?green:ink,true));gap(box,8);
            JSONArray groups=p.optJSONArray("sourceGroups");
            String line=p.optJSONArray("nodes").length()+" 个节点    "+(groups!=null?"本地聚合":p.optString("link").isEmpty()?"本地导入":"在线订阅");
            if(p.optLong("time")>0)line+="\n更新于  "+new SimpleDateFormat("MM-dd HH:mm",Locale.CHINA).format(new Date(p.optLong("time")));
            String usage=Profiles.usageSummary(p);
            if(!usage.isEmpty())line+="\n"+usage;
            box.addView(label(line,14,dim,false));
            if(Profiles.expiryMillis(p)>0){
                long now=System.currentTimeMillis();
                gap(box,5);
                box.addView(label(Profiles.expirySummary(p,now),14,Profiles.expiryMillis(p)<=now?alert:dim,false));
            }
            if(groups!=null){
                gap(box,5);
                box.addView(label("独立副本。更新来源后，请重新聚合。",13,dim,false));
            }
            gap(box,14);
            LinearLayout row=layout(!stack);
            if(!active){
                box.addView(button("预选节点  ›",false,()->{if(idle())prepareNodes(p);}));
                gap(box,8);
            }
            if(!active)action(row,button("切换",true,()->{if(idle())job(Tunnel.online()?"正在验证新订阅的线路":"正在切换订阅",()->{
                if(db.find(id)!=p)throw new Engine.Problem("订阅已改变，请重新确认切换");
                db.switchTo(id);return "已切换至 "+name;
            });}));
            if(!p.optString("link").isEmpty())action(row,button("更新",false,()->{
                if(idle())importLink(p.optString("name"),p.optString("link"),p);
            }));
            if(!active||!Tunnel.online()){
                TextView remove=button("删除",false,()->{
                    if(idle())dialog().setTitle("删除订阅？").setMessage("将从本机删除「"+name+"」及它的节点选择。")
                        .setNegativeButton("取消",null).setPositiveButton("删除",(d,n)->job("正在删除",()->{db.remove(p);return "已从本机删除";})).show();
                });
                remove.setTextColor(alert);
                remove.setBackground(new RippleDrawable(android.content.res.ColorStateList.valueOf(0x22c44438),rounded(paper,17),null));
                action(row,remove);
            }
            if(row.getChildCount()>0)box.addView(row);
            body.addView(box);
        }
    }
    private void aggregate(JSONArray profiles,List<JSONObject> originals){
        String[] titles=new String[originals.size()];
        boolean[] selected=new boolean[titles.length];
        int singles=0;
        for(int i=0;i<titles.length;i++){
            JSONObject row=originals.get(i);
            int count=row.optJSONArray("nodes").length();
            titles[i]=Profiles.sourceTitle(row,profiles)+" · "+count+" 个节点";
            if(count==1){selected[i]=true;singles++;}
        }
        if(singles<2)Arrays.fill(selected,true);
        AlertDialog dialog=dialog().setTitle("选择来源，生成独立副本")
            .setMultiChoiceItems(titles,selected,(d,i,on)->selected[i]=on)
            .setPositiveButton("聚合",null).setNegativeButton("取消",null).create();
        dialog.show();
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v->{
            if(!idle())return;
            List<JSONObject> sources=new ArrayList<>();
            for(int i=0;i<titles.length;i++)if(selected[i])sources.add(originals.get(i));
            if(sources.size()<2){Toast.makeText(this,"请至少选择两个来源",Toast.LENGTH_SHORT).show();return;}
            dialog.dismiss();
            inputJob("正在聚合并校验节点",job->added(db.aggregate(job,getApplicationContext(),sources)));
        });
    }
    private void updateAll(){
        List<String> ids=new ArrayList<>();
        for(int i=0;i<db.list().length();i++){
            JSONObject p=db.list().optJSONObject(i);
            if(!p.optString("link").isEmpty())ids.add(p.optString("id"));
        }
        inputJob("正在更新全部订阅",input->{
            int ok=0,fail=0;String first="";
            for(int index=0;index<ids.size();index++){
                task="正在更新订阅  "+(index+1)+" / "+ids.size();
                JSONObject current=db.find(ids.get(index));
                input.check();
                if(current==null||current.optString("link").isEmpty())continue;
                try{db.download(input,getApplicationContext(),current.optString("name"),current.optString("link"),current);ok++;}
                catch(java.util.concurrent.CancellationException cancelled){throw cancelled;}
                catch(Exception e){
                    if(db.catalog.locked)throw e;
                    fail++;
                    if(first.isEmpty())first=Tunnel.explain(e,"请检查网络或订阅链接");
                }
            }
            if(ok==0&&fail>0)throw new Engine.Problem(first);
            if(fail>0)return "部分更新失败  ·  成功 "+ok+" 份，失败 "+fail+" 份，失败项保留原节点。\n"+first;
            return "已更新 "+ok+" 份订阅";
        });
    }
    private void importLink(String name,String link,JSONObject previous){
        if(previous==null)screen.retry=null;
        inputJob(previous==null?LINK_JOB:"正在更新订阅",input->{
            try{
                JSONObject p=db.download(input,getApplicationContext(),name,link,previous);
                if(previous==null){
                    screen.retry=null;
                    return added(p);
                }
                return p.optString("blob").equals(previous.optString("blob"))?
                    "已核对订阅，节点未变化，原有选点和测速已保留":"订阅已更新，原有线路选择已保留";
            }catch(Exception error){
                if(previous==null&&!db.catalog.uncertain)screen.retry=new String[]{name==null?"":name,link==null?"":link};
                throw error;
            }
        });
    }
    private boolean idle(){return idle(false);}
    private boolean idle(boolean input){
        if(db==null||db.catalog.locked){warn("请先恢复订阅目录");return false;}
        if(input?Tunnel.isStopping():Tunnel.busy){warn("连接状态正在变化，请稍后重试");return false;}
        if(!task.isEmpty()){Toast.makeText(this,"有操作正在进行，请完成后重试",Toast.LENGTH_SHORT).show();return false;}
        return true;
    }
    EditText input(String hint){
        EditText field=new EditText(this);field.setHint(hint);field.setTextColor(ink);field.setHintTextColor(dim);
        field.setSingleLine(true);field.setTextSize(15);field.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        field.setFilters(new android.text.InputFilter[]{new android.text.InputFilter.LengthFilter(8192)});
        return field;
    }
    private String clipboardLink(){
        try{
            ClipboardManager manager=(ClipboardManager)getSystemService(CLIPBOARD_SERVICE);
            ClipData clip=manager==null?null:manager.getPrimaryClip();
            if(clip==null||clip.getItemCount()==0)return "";
            CharSequence value=clip.getItemAt(0).getText();
            if(value!=null&&value.length()<=Profiles.LINK_LIMIT&&Subscription.nodeLink(value.toString()))
                return value.toString();
            return Profiles.extractLink(value);
        }catch(Exception ignored){return "";}
    }
    static String sharedLink(Intent intent){
        try{
            if(intent==null||!Intent.ACTION_SEND.equals(intent.getAction())
                    ||!"text/plain".equalsIgnoreCase(intent.getType()))return "";
            return Profiles.extractLink(intent.getCharSequenceExtra(Intent.EXTRA_TEXT));
        }catch(RuntimeException malformed){return "";}
    }
    private void shareConflict(){
        Toast.makeText(this,"已保留当前导入内容，请处理后再分享新链接",Toast.LENGTH_SHORT).show();
    }
    private void consumeShare(){
        if(!liveHost()||db==null)return;
        String link=screen.requests.share;
        screen.requests.share="";
        if(link.isEmpty())return;
        if(importing!=null&&importing.isShowing()){shareConflict();return;}
        if(db.catalog.locked){warn("请先恢复本机目录，再导入订阅");return;}
        if(!task.isEmpty()||Tunnel.isStopping()){warn("请先等待当前操作完成，再导入分享的订阅");return;}
        switchTab(1);
        addDialog("",link,"已从系统分享填入订阅链接，确认后导入。");
    }
    static String fileTitle(String display){
        if(display==null)return "";
        String name=display.trim().replaceFirst("(?i)\\.(ya?ml|txt|conf|json)$","").trim();
        // Reject URLs, paths, opaque tokens and control characters in provider metadata.
        if(!name.matches("[\\p{L}\\p{N} _·.-]{1,40}")||!name.matches(".*[\\p{L}\\p{N}].*")
                ||name.matches(".*[A-Za-z0-9_-]{20,}.*"))return "";
        return name;
    }
    private static String fileTitle(ContentResolver resolver,android.net.Uri uri,CancellationSignal signal){
        String column=android.provider.OpenableColumns.DISPLAY_NAME;
        try(android.database.Cursor row=resolver.query(uri,new String[]{column},null,null,null,signal)){
            if(row!=null&&row.moveToFirst()){
                int i=row.getColumnIndex(column);
                if(i>=0)return fileTitle(row.getString(i));
            }
        }catch(RuntimeException ignored){/* Documents providers may omit this metadata. */}
        return "";
    }
    private void openFile(String label){
        if(!liveHost()||screen.requests.fileLabel!=null)return;
        screen.requests.fileLabel=label;
        try{
            startActivityForResult(new Intent(Intent.ACTION_OPEN_DOCUMENT)
                .addCategory(Intent.CATEGORY_OPENABLE).setType("*/*"),FILE);
        }catch(RuntimeException missing){
            screen.requests.fileLabel=null;
            warn("系统文件选择器不可用，请使用订阅链接");
        }
    }
    private void addDialog(){
        addDialog("","","");
    }
    private void addDialog(String presetName,String presetLink,String hint){
        if(!liveHost()||(importing!=null&&importing.isShowing()))return;
        LinearLayout form=layout(false);pad(form,20,8);
        EditText label=input("订阅名称（选填）"),url=input("HTTPS 订阅或单个节点链接");
        url.setSaveEnabled(false);label.setSaveEnabled(false);
        // Never submit a silently truncated password-style URL.
        url.setFilters(new android.text.InputFilter[0]);
        label.setText(presetName==null?"":presetName);url.setText(presetLink==null?"":presetLink);
        url.setInputType(InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_VARIATION_PASSWORD);
        form.addView(label);gap(form,8);form.addView(url);gap(form,10);
        TextView tip=label(hint==null||hint.isEmpty()?"支持 HTTPS 订阅。单个节点链接会作为本地来源导入，可与其他来源聚合。":hint,13,dim,false);
        tip.setMaxLines(4);form.addView(tip);gap(form,10);
        form.addView(button("读取剪贴板",false,()->{
            String link=clipboardLink();
            if(link.isEmpty())Toast.makeText(this,"剪贴板里没有可用的订阅或节点链接",Toast.LENGTH_SHORT).show();
            else{
                url.setText(link);
                tip.setText(Subscription.nodeLink(link)?"已读取节点链接，将在本机校验。":"已读取剪贴板中的 HTTPS 订阅链接。");
            }
        }),new LinearLayout.LayoutParams(-2,-2));
        gap(form,8);
        form.addView(label("请使用可信的 Clash 订阅。仅导入节点，不会执行订阅里的脚本。",13,dim,false));
        ScrollView fields=new ScrollView(this);
        fields.addView(form,-1,-2);
        AlertDialog dlg=dialog().setTitle("导入订阅或节点").setView(fields).setPositiveButton("导入",null)
            .setNegativeButton("取消",null).create();
        importing=dlg;
        captureDraft=()->screen.draft=new String[]{label.getText().toString(),
            url.length()<=Profiles.SHARE_LIMIT?url.getText().toString():""};
        dlg.setOnDismissListener(d->{if(importing==dlg){importing=null;captureDraft=null;}});
        dlg.show();dlg.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v->{
            if(url.length()>Profiles.LINK_LIMIT){url.setError("订阅链接不得超过 8192 个字符");return;}
            String entered=url.getText().toString();
            if(entered.chars().anyMatch(Character::isISOControl)){url.setError("请仅粘贴一条完整链接");return;}
            String link=entered.trim(),name=label.getText().toString().trim();
            if(Subscription.nodeLink(link)){
                if(!idle(true))return;
                dlg.dismiss();screen.retry=null;
                inputJob("正在校验节点",job->{
                    byte[] data=link.getBytes(java.nio.charset.StandardCharsets.UTF_8);
                    try{return added(db.importData(job,getApplicationContext(),name,"",null,data,null));}
                    finally{Arrays.fill(data,(byte)0);}
                });
                return;
            }
            try{Profiles.checked(link);}catch(Exception e){url.setError(Tunnel.explain(e,"请输入 HTTPS 订阅链接"));return;}
            if(!idle(true))return;
            dlg.dismiss();importLink(name,link,null);
        });
    }
    private String added(JSONObject p){
        if(p!=db.active()){
            main.post(()->{if(!isDestroyed()&&tab==1)scroll.scrollTo(0,0);});
            return "已保存 "+sourceTitle(p)+"，当前连接不变。点「切换」即可使用";
        }
        main.post(()->{if(!isDestroyed()&&tab==1){tab=0;scroll.scrollTo(0,0);}});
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
    private boolean connectionNotifications(){
        NotificationManager manager=getSystemService(NotificationManager.class);
        if(!manager.areNotificationsEnabled())return false;
        NotificationChannel channel=manager.getNotificationChannel(Tunnel.CHANNEL);
        return channel==null||channel.getImportance()!=NotificationManager.IMPORTANCE_NONE;
    }
    private void notificationSettings(){
        NotificationManager manager=getSystemService(NotificationManager.class);
        boolean channel=manager.areNotificationsEnabled()&&manager.getNotificationChannel(Tunnel.CHANNEL)!=null;
        Intent settings=new Intent(channel?android.provider.Settings.ACTION_CHANNEL_NOTIFICATION_SETTINGS:
            android.provider.Settings.ACTION_APP_NOTIFICATION_SETTINGS);
        settings.putExtra(android.provider.Settings.EXTRA_APP_PACKAGE,getPackageName());
        if(channel)settings.putExtra(android.provider.Settings.EXTRA_CHANNEL_ID,Tunnel.CHANNEL);
        try{startActivity(settings);}
        catch(RuntimeException missing){warn("请在系统设置中查看本应用的通知权限和 VPN 连接通知渠道");}
    }
    private void tools(JSONObject p){
        body.addView(label("本机状态",19,ink,true));gap(body,12);
        LinearLayout state=layout(false);state.setBackground(rounded(card,20));pad(state,16,12);
        boolean online=Tunnel.online();
        stat(state,"VPN",online?"已连接":"未连接",online?green:dim);
        stat(state,"订阅",p==null?"尚未导入":sourceTitle(p)+" · "+p.optJSONArray("nodes").length()+" 个节点",p==null?dim:ink);
        if(p!=null&&Profiles.expiryMillis(p)>0){
            long now=System.currentTimeMillis();
            stat(state,"代理订阅",Profiles.expirySummary(p,now),Profiles.expiryMillis(p)<=now?alert:dim);
        }
        stat(state,"自动换点",autoSwitch?"已开启 · "+Tunnel.interval(prefs)+" 秒":"关闭",autoSwitch?green:dim);
        body.addView(state);gap(body,12);
        LinearLayout actions=layout(true);
        fill(actions,button(checks.isEmpty()?"开始自查":"重新自查",true,()->runDiagnostics()));
        if(hasRepairable){
            actions.addView(new Space(this),dp(8),1);
            fill(actions,button("修复线路",false,()->repairIssues()));
        }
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
        if(!connectionNotifications()){
            if(Build.VERSION.SDK_INT>=33&&checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS)!=android.content.pm.PackageManager.PERMISSION_GRANTED){
                gap(body,12);body.addView(button("允许连接通知",false,()->requestPermissions(
                    new String[]{android.Manifest.permission.POST_NOTIFICATIONS},53)));
            }
            gap(body,8);body.addView(button("查看系统通知设置",false,this::notificationSettings));
            small("通知关闭不影响连接。允许应用通知并开启「VPN 连接」渠道后，可从通知栏断开。");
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
        clearChecks();
        job("正在自查本机代理",()->{
            Engine inspecting=Tunnel.running;boolean online=Tunnel.online();
            JSONObject p=db.active();List<String> out=new ArrayList<>();boolean repairable=false;
            if(p==null){
                out.add("warn|尚未导入订阅");
            }else{
                try{
                    byte[] raw=db.load(p);
                    if(raw.length>=8)out.add("ok|订阅文件完整 · "+p.optJSONArray("nodes").length()+" 个节点");
                    else out.add("error|订阅文件为空或损坏，请重新导入");
                    Arrays.fill(raw,(byte)0);
                }catch(Exception failure){out.add("error|订阅文件丢失或损坏，请重新导入或更新");}
                int bad=db.invalidPicks(p);
                if(bad==0)out.add("ok|五条代理线路均已选择有效节点");
                else{out.add("error|有 "+bad+" 条线路选择了已移除节点，可点修复");repairable=true;}
                long expire=Profiles.expiryMillis(p);
                if(expire>0)out.add(expire<=System.currentTimeMillis()?
                    "warn|代理订阅已过期，请向订阅服务续期后更新":"ok|代理订阅仍在有效期内");
                if(!online)out.add("warn|VPN 未连接，本轮只检查了本机订阅");
                else if(inspecting==null||!inspecting.alive())out.add("error|本机内核未运行，请断开后重连");
                else{
                    try{
                        JSONObject info=inspecting.inspectRoutes();
                        out.add(info.optBoolean("tun")&&Tunnel.ownsDescriptor(inspecting)?"ok|VPN 接口和内核已启用，未验证每个应用的流量":"error|VPN 接口未启用");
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
            String summary="自查完成 · "+ok+" 项正常"+(issues>0?" · "+issues+" 项需留意":"");
            main.post(()->{
                if(isDestroyed())return;
                if(db.active()!=p||inspecting!=Tunnel.running||online!=Tunnel.online()||Tunnel.busy){
                    clearChecks();note="连接或订阅已变化，请重新自查";
                }else{
                    clearChecks();inspected=p;checkedEngine=inspecting;checkedOnline=online;
                    checks.addAll(out);hasRepairable=canFix;checkSummary=summary;note=summary;
                }
                render();
            });
            return "";
        });
    }
    private void repairIssues(){
        if(!task.isEmpty()||Tunnel.busy)return;
        if(!hasRepairable||!valid(inspected)||checkedOnline!=Tunnel.online()||checkedEngine!=Tunnel.running){
            clearChecks();warn("状态已变化，请重新自查");return;
        }
        JSONObject original=inspected;Engine previous=checkedEngine;
        dialog().setTitle("修复线路选择？")
            .setMessage(checkedOnline?"按本机保存的节点重新应用偏离的线路。只影响新连接。":
                "仅将失效的线路改为订阅内的首个可用节点，其他选择保持不变。")
            .setNegativeButton("取消",null).setPositiveButton("修复",(d,i)->repair(original,previous)).show();
    }
    private void repair(JSONObject original,Engine previous){
        if(!valid(original)||previous!=Tunnel.running||checkedOnline!=Tunnel.online()){
            clearChecks();warn("状态已变化，请重新自查");return;
        }
        clearChecks();
        if(previous!=null){
            Tunnel.manualChoice();
            job("正在修复当前线路",()->{
                Engine engine=Tunnel.running;JSONObject p=db.active(),stored=p==null?null:p.optJSONObject("chosen");
                if(engine==null||engine!=previous||p!=original||stored==null||!Tunnel.online())throw new Engine.Problem("连接状态已改变，请重新连接后再试");
                int fixed=engine.repair(stored,()->engine==Tunnel.running&&!Tunnel.busy&&p==db.active()
                    &&p.optString("id").equals(Tunnel.runningId)&&Tunnel.online());
                if(fixed==0)return "当前线路正常，没有需要修复的选择";
                return "已恢复 "+fixed+" 条线路到保存的节点，请重新自查";
            });
        }else{
            job("正在修复本机订阅",()->{
                if(Tunnel.running!=null||db.active()!=original)throw new Engine.Problem("状态已变化，请重新自查");
                int fixed=db.repairPicks();
                if(fixed==0)return "当前没有可自动修复的订阅项";
                return "已修复 "+fixed+" 条失效线路选择，请重新自查";
            });
        }
    }
    @Override public void onRequestPermissionsResult(int code,String[] perms,int[] results){
        super.onRequestPermissionsResult(code,perms,results);
        if(code==53&&liveHost()){
            if(!connectionNotifications())Toast.makeText(this,"通知未开启，仍可在连接页断开 VPN",Toast.LENGTH_LONG).show();
            render();
        }
    }
    @Override protected void onActivityResult(int request,int status,Intent data){
        super.onActivityResult(request,status,data);
        if(!liveHost()||screen==null)return;
        android.net.Uri uri=null;
        if(request==FILE&&status==RESULT_OK&&data!=null){
            try{
                android.net.Uri candidate=data.getData();
                if(candidate!=null&&"content".equals(candidate.getScheme())&&candidate.getAuthority()!=null)uri=candidate;
            }catch(RuntimeException malformed){/* Invalid document result. */}
        }
        screen.requests.receive(request,status,uri);
        if(!opening)drainResults();
    }
    private void drainResults(){
        while(liveHost()&&!screen.requests.pending.isEmpty())activityResult(screen.requests.pending.remove());
    }
    private void activityResult(Result result){
        if(result.request==VPN){
            if(result.status==RESULT_OK)connect(result.value);
            else warn("未获得 VPN 授权，点连接可重新申请");
        }else if(result.request==FILE){
            final String title=result.value;
            if(result.status!=RESULT_OK)return;
            if(result.uri==null){
                warn("未读到文件，请重新从设备中选择");
                return;
            }
            if(!idle(true))return;
            final android.net.Uri uri=result.uri;
            final Context app=getApplicationContext();
            final ContentResolver resolver=app.getContentResolver();
            inputJob(FILE_JOB,job->{
                ProfileIO.Payload file=job.read(input->{
                    CancellationSignal signal=new CancellationSignal();
                    input.track(signal::cancel);
                    String name=title.isEmpty()?fileTitle(resolver,uri,signal):title;
                    input.check();
                    try(android.content.res.AssetFileDescriptor fd=resolver.openAssetFileDescriptor(uri,"r",signal)){
                        if(fd==null)throw new Engine.Problem("文件不可读，请重新选择本地文件");
                        input.track(()->closeInput(fd));
                        return new ProfileIO.Payload(Engine.bytes(fd.createInputStream(),Profiles.LIMIT,input),name);
                    }
                });
                try{return added(db.importData(job,app,file.info,"",null,file.data,null));}
                finally{Arrays.fill(file.data,(byte)0);}
            });
        }
    }
    private interface Work {String run() throws Exception;}
    private static void closeInput(java.io.Closeable input){
        try{input.close();}catch(java.io.IOException failure){Engine.cleanupLog("file close",failure);}
    }
    private interface InputWork {String run(ProfileIO input)throws Exception;}
    private void inputJob(String description,InputWork action){
        ProfileIO input=new ProfileIO();
        job(description,ProfileIO.jobs,()->{
            try{return action.run(input);}
            catch(java.util.concurrent.CancellationException|OperationCanceledException cancelled){
                throw new Engine.Problem(FILE_JOB.equals(description)?"已取消文件导入，原订阅已保留":"已取消订阅下载，未完成的订阅已保留");
            }
        });
    }
    private void job(String description,Work action){job(description,false,action);}
    private void job(String description,boolean measurement,Work action){
        if(Tunnel.busy)return;
        job(description,measurement?r->new Thread(r,"route-latency").start():Tunnel.worker,action);
    }
    private void job(String description,java.util.concurrent.Executor executor,Work action){
        if(!task.isEmpty())return;
        nodes.cancel(false);
        task=description;screen.clear();note="";render();
        if(tab==0||tab==1)scroll.scrollTo(0,0);
        Runnable perform=()->{
            String text="";
            try{text=action.run();}
            catch(Exception e){
                String fallback=FILE_JOB.equals(description)?"请重新选择可读取的订阅文件，并检查可用空间":
                    "请检查网络、订阅和可用空间后重试";
                text="操作未完成  ·  "+Tunnel.explain(e,fallback);
            }
            finally{
                String completed=text;
                long revision=Profiles.revision;
                Engine session=Tunnel.running;
                main.post(()->{
                    if(!completed.isEmpty()&&(failed(completed)||
                            revision==Profiles.revision&&session==Tunnel.running))screen.show(completed,0);
                    task="";
                    if(!isDestroyed()){
                        render();
                        if(failed(completed)&&(tab==0||tab==1))scroll.scrollTo(0,0);
                    }
                });
            }
        };
        executor.execute(perform);
    }
}
