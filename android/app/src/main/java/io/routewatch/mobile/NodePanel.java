package io.routewatch.mobile;

import android.content.Context;
import android.graphics.Color;
import android.graphics.drawable.RippleDrawable;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.text.*;
import android.view.*;
import android.view.inputmethod.InputMethodManager;
import android.widget.*;
import org.json.JSONObject;
import java.util.*;
import java.util.concurrent.*;

/** The search field and virtualized list survive status changes and background checks. */
final class NodePanel extends LinearLayout {
    private final MainActivity a;
    private final NodeBook book;
    private final LinearLayout top, routes;
    private final HorizontalScrollView rail;
    private final TextView favorite, locate, status, action, empty, source, clear, options;
    private final EditText query;
    private final ListView list;
    private final FrameLayout results;
    private final ScrollView optionSheet;
    private final LinearLayout optionCard;
    private boolean restoreOptions;
    private final Rows adapter=new Rows();
    private final Handler main=new Handler(Looper.getMainLooper());
    private final ThreadPoolExecutor workers=(ThreadPoolExecutor)Executors.newFixedThreadPool(3);
    private final List<String> visible=new ArrayList<>();
    private JSONObject profile;
    private Engine session;
    private String current="", report="";
    private boolean stars,resetting,regionsOnly;
    private int sourceFilter=-1;
    private int group;
    private volatile Batch active;
    private long lastTap;
    private int topRow,topOffset;
    private String restoreName,restoreBlob,hostReport="";
    private String batchReport="";
    private long batchUntil;
    private static final int[] GROUPS={0,1,2,3,5};
    private static final String[] LABELS={"Google","Codex","Claude","Muse","","其他流量"};

    NodePanel(MainActivity host,NodeBook store,Bundle saved){
        super(host);
        a=host;book=store;
        setOrientation(VERTICAL);
        setPadding(a.dp(14),a.dp(10),a.dp(14),0);
        group=a.prefs.getInt(NodeBook.GROUP,0);
        if(group<0||group>=Engine.KEYS.length||group==4)group=0;
        top=a.layout(true);
        LinearLayout title=a.layout(false);
        title.addView(a.label("全部节点",23,a.ink,true));
        source=line("",12,a.dim,false);title.addView(source);
        a.fill(top,title);
        action=command("测速",a.green,true);
        action.setOnClickListener(v->probeOrStop());
        top.addView(action);
        addView(top,-1,-2);
        rail=new HorizontalScrollView(a);
        rail.setHorizontalScrollBarEnabled(false);
        routes=a.layout(true);
        for(int i:GROUPS){
            TextView label=command(LABELS[i],a.dim,false);
            label.setContentDescription(Engine.TITLES[i]+"，切换查看线路");
            label.setOnClickListener(v->selectGroup(i));
            routes.addView(label);
        }
        rail.addView(routes,-2,-2);
        addView(rail,-1,-2);

        LinearLayout filter=a.layout(true);
        filter.setBackground(a.rounded(a.card,16));
        query=a.input("搜索节点，可用空格分词");
        query.setBackground(null);query.setMinHeight(a.dp(48));a.pad(query,12,6);
        query.setFilters(new InputFilter[]{new InputFilter.LengthFilter(128)});
        query.setInputType(InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS);
        query.setImeOptions(android.view.inputmethod.EditorInfo.IME_ACTION_SEARCH|android.view.inputmethod.EditorInfo.IME_FLAG_NO_EXTRACT_UI);
        query.setOnEditorActionListener((v,id,event)->{hideInput();return true;});
        a.fill(filter,query);
        clear=command("×",a.dim,false);clear.setTextSize(23);clear.setContentDescription("清空搜索");
        clear.setOnClickListener(v->query.setText(""));clear.setVisibility(GONE);filter.addView(clear);
        favorite=command("☆",a.green,false);favorite.setTextSize(23);
        favorite.setOnClickListener(v->{dismissOptions();stars=!stars;refilter();});
        filter.addView(favorite);
        options=command("选项",a.green,false);
        options.setOnClickListener(v->{if(!dismissOptions())openOptions();});filter.addView(options);
        addView(filter,-1,-2);
        LinearLayout line=a.layout(true);
        status=this.line("",13,a.dim,false);
        a.pad(status,4,3);a.fill(line,status);
        locate=command("定位",a.green,false);
        locate.setContentDescription("定位本组当前节点并清除筛选");
        locate.setOnClickListener(v->locate());
        line.addView(locate);
        addView(line,-1,-2);
        list=new ListView(a);list.setAdapter(adapter);
        list.setDivider(null);list.setDividerHeight(a.dp(6));list.setClipToPadding(false);
        list.setPadding(0,0,0,a.dp(10));list.setVerticalScrollBarEnabled(true);
        list.setSelector(new android.graphics.drawable.ColorDrawable(Color.TRANSPARENT));
        list.setOnItemClickListener((parent,child,position,id)->use((Row)child.getTag()));
        list.setOnScrollListener(new AbsListView.OnScrollListener(){
            public void onScrollStateChanged(AbsListView v,int mode){
                if(mode==SCROLL_STATE_TOUCH_SCROLL&&query.hasFocus())hideInput();
            }
            public void onScroll(AbsListView v,int first,int count,int total){}
        });
        results=new FrameLayout(a);
        results.addView(list,-1,-1);
        addView(results,new LayoutParams(-1,0,1));
        empty=a.label("",15,a.dim,false);
        empty.setGravity(Gravity.CENTER);empty.setMinHeight(a.dp(56));
        empty.setOnClickListener(v->reset());
        results.addView(empty,-1,-1);list.setEmptyView(empty);
        optionSheet=new ScrollView(a);optionSheet.setVisibility(GONE);
        optionSheet.setClipToPadding(false);optionSheet.setPadding(0,0,0,a.dp(12));
        optionCard=a.layout(false);optionCard.setBackground(a.rounded(a.card,20));a.pad(optionCard,14,14);
        optionSheet.addView(optionCard,-1,-2);
        addView(optionSheet,new LayoutParams(-1,0,1));
        query.setOnFocusChangeListener((v,on)->{if(on)dismissOptions();});
        if(saved!=null){
            restoreBlob=saved.getString("nodeBlob","");
            stars=saved.getBoolean("stars");
            sourceFilter=saved.getInt("sourceFilter",-1);
            regionsOnly=saved.getBoolean("regionsOnly");
            restoreOptions=saved.getBoolean("nodeOptions");
            query.setText(saved.getString("filter",""));
            restoreName=saved.getString("firstNode","");
            topRow=saved.getInt("topRow");topOffset=saved.getInt("topOffset");
        }
        query.addTextChangedListener(new TextWatcher(){
            public void beforeTextChanged(CharSequence s,int start,int count,int after){}
            public void onTextChanged(CharSequence s,int start,int before,int count){if(!resetting)refilter();}
            public void afterTextChanged(Editable s){}
        });
        paintGroups();
    }
    private TextView line(String name,int size,int color,boolean strong){
        TextView l=a.label(name,size,color,strong);
        l.setSingleLine(true);l.setEllipsize(TextUtils.TruncateAt.END);
        return l;
    }
    private void surface(View v,int color,int radius){
        v.setBackground(new RippleDrawable(android.content.res.ColorStateList.valueOf(0x2844b9a2),a.rounded(color,radius),null));
    }
    private TextView command(String label,int color,boolean filled){
        TextView t=line(label,14,filled?(a.night?0xff0d3535:Color.WHITE):color,true);
        t.setMinWidth(a.dp(48));t.setMinHeight(a.dp(48));
        a.pad(t,12,6);t.setGravity(Gravity.CENTER);t.setFocusable(true);
        surface(t,filled?color:Color.TRANSPARENT,16);
        return t;
    }
    void save(Bundle b){
        b.putString("nodeBlob",profile==null?restoreBlob:profile.optString("blob"));
        b.putString("filter",query.getText().toString());b.putBoolean("stars",stars);
        b.putInt("sourceFilter",sourceFilter);b.putBoolean("regionsOnly",regionsOnly);
        b.putBoolean("nodeOptions",optionSheet.getVisibility()==VISIBLE);
        if(list.getChildCount()>0){
            int row=list.getFirstVisiblePosition();
            if(row>=0&&row<visible.size())b.putString("firstNode",visible.get(row));
            b.putInt("topRow",row);b.putInt("topOffset",list.getChildAt(0).getTop());
        }
    }
    void hideInput(){
        if(query.hasFocus()){
            ((InputMethodManager)a.getSystemService(Context.INPUT_METHOD_SERVICE)).hideSoftInputFromWindow(query.getWindowToken(),0);
            query.clearFocus();list.requestFocus();
        }
    }
    void leave(){hideInput();dismissOptions();cancel(false);}
    void destroy(){cancel(false);workers.shutdownNow();main.removeCallbacksAndMessages(null);}
    void selectGroup(int index){
        if(index==4||index<0||index>=Engine.KEYS.length)return;
        group=index;report="";status.setTextColor(a.dim);
        a.prefs.edit().putInt(NodeBook.GROUP,index).apply();
        a.clearFeedback();
        if(profile!=null)current=a.pick(profile,Engine.KEYS[group]);
        if(regionsOnly)cancel(false);
        paintGroups();refresh(false);
        if(optionSheet.getVisibility()==VISIBLE)drawOptions();
    }
    private void paintGroups(){
        for(int j=0;j<GROUPS.length;j++){
            TextView chip=(TextView)routes.getChildAt(j);
            boolean on=GROUPS[j]==group;
            surface(chip,on?a.tint:Color.TRANSPARENT,16);
            chip.setSelected(on);chip.setTextColor(on?a.green:a.dim);
            if(on)rail.post(()->{
                int start=chip.getLeft(),end=chip.getRight(),offset=rail.getScrollX();
                if(start<offset)rail.smoothScrollTo(start,0);
                else if(end>offset+rail.getWidth())rail.smoothScrollTo(end-rail.getWidth(),0);
            });
        }
    }
    void bind(JSONObject p,String feedback,boolean issue){
        Engine e=Tunnel.running;
        boolean changed=!MainActivity.samePayload(profile,p);
        if(restoreBlob!=null&&!restoreBlob.equals(p.optString("blob"))){
            resetting=true;query.setText("");stars=false;resetting=false;
            regionsOnly=false;sourceFilter=-1;
            restoreName=null;restoreOptions=false;
        }
        restoreBlob=null;
        if(changed&&profile!=null)dismissOptions();
        if(profile!=p)report="";
        if(changed||e!=session){
            cancel(false);report="";
            if(changed&&profile!=null){
                resetting=true;query.setText("");stars=false;resetting=false;
                regionsOnly=false;sourceFilter=-1;
            }
        }
        profile=p;session=e;
        current=a.pick(profile,Engine.KEYS[group]);
        if(!feedback.isEmpty()||report.equals(hostReport))report=feedback;
        hostReport=feedback;
        status.setTextColor(issue?a.alert:a.dim);
        refresh(changed);
        if(restoreName!=null){
            int old=visible.indexOf(restoreName);
            list.setSelectionFromTop(Math.max(0,old<0?topRow:old),topOffset);
            restoreName=null;
        }
        paintGroups();
        if(restoreOptions){restoreOptions=false;openOptions();}
        else if(optionSheet.getVisibility()==VISIBLE)drawOptions();
    }
    private void refilter(){
        dismissOptions();
        cancel(false);report="";a.clearFeedback();
        refresh(true);
    }
    void refresh(boolean top){
        if(sourceFilter>=book.sources.size())sourceFilter=-1;
        if(profile!=null)source.setText((sourceFilter<0?a.sourceTitle(profile):book.sources.get(sourceFilter))+
            (regionsOnly?"  ·  所选地区":"")+(Tunnel.online()?"  ·  已连接":"  ·  连接时生效"));
        clear.setVisibility(query.length()==0?GONE:VISIBLE);
        favorite.setText(stars?"★":"☆");
        favorite.setSelected(stars);
        favorite.setContentDescription(stars?"查看全部节点":"只看收藏");
        surface(favorite,stars?a.tint:Color.TRANSPARENT,14);
        RoutePolicy policy=regionsOnly&&profile!=null?RoutePolicy.read(a.prefs,profile,Engine.KEYS[group]):null;
        visible.clear();visible.addAll(book.filter(query.getText().toString(),stars,sourceFilter,policy));
        adapter.notifyDataSetChanged();if(top)list.setSelection(0);
        empty.setText(book.names.isEmpty()?"订阅里没有可选节点\n请检查订阅内容":
            stars&&query.length()==0?"还没有收藏，点节点右侧的星标添加\n点这里查看全部":"没有匹配的节点\n点这里清除筛选");
        updateStatus();
    }
    private void reset(){
        sourceFilter=-1;regionsOnly=false;
        resetting=true;query.setText("");stars=false;resetting=false;hideInput();refilter();
    }
    private void locate(){
        dismissOptions();hideInput();
        if(!visible.contains(current))reset();
        int position=visible.indexOf(current);
        if(position>=0)list.setSelectionFromTop(position,a.dp(8));
        else a.warn("本组没有可用的已选节点，请重新选择或前往自查");
    }
    private void updateStatus(){
        Batch b=active;
        boolean online=session!=null&&Tunnel.online()&&session==Tunnel.running;
        action.setText(b!=null?"停止":online?"测筛选结果":"去连接");
        action.setEnabled(b!=null||(!online||!visible.isEmpty()));
        action.setAlpha(action.isEnabled()?1f:.55f);
        action.setContentDescription(b!=null?"停止测速":online?"测速当前筛选的 "+visible.size()+" 个节点":"前往连接页");
        if(report.equals(batchReport)&&SystemClock.elapsedRealtime()>=batchUntil)report="";
        String state=b!=null?"已测 "+b.done+" / "+b.size:report;
        if(state.isEmpty()){
            String strategy=profile!=null&&a.prefs.getBoolean(Tunnel.holdKey(profile,Engine.KEYS[group]),false)?"固定":
                Tunnel.automatic(a.prefs,profile,Engine.KEYS[group])?"自动":"手动";
            state=visible.size()+" / "+book.names.size()+"  ·  "+strategy+"  ·  "+(current.isEmpty()?"待选":current);
        }
        status.setText(state);status.setContentDescription(state);
        status.setOnClickListener(v->{
            if(profile!=null)a.dialog().setTitle(Engine.TITLES[group]).setMessage(
                a.sourceTitle(profile)+"\n"+(online?"当前选择":"预选节点")+"  "+current+
                "\n\n"+status.getText()+"\n\n只测筛选到的节点。结果在当前连接的五条线路间共享，保留 10 分钟。")
                .setPositiveButton("知道了",null).show();
        });
    }
    private void openOptions(){
        if(profile==null)return;
        hideInput();options.requestFocus();
        results.setVisibility(GONE);
        optionSheet.setVisibility(VISIBLE);optionSheet.scrollTo(0,0);
        options.setSelected(true);options.setText("收起");
        options.setContentDescription("收起选项并返回节点列表");
        surface(options,a.tint,14);
        drawOptions();
        if(a.appearance.animate()){
            optionSheet.animate().cancel();optionSheet.setAlpha(.72f);optionSheet.setTranslationY(a.dp(6));
            optionSheet.animate().alpha(1f).translationY(0).setDuration(155)
                .setInterpolator(new android.view.animation.DecelerateInterpolator()).start();
        }
    }
    boolean dismissOptions(){
        if(optionSheet.getVisibility()!=VISIBLE)return false;
        optionSheet.animate().cancel();optionSheet.setVisibility(GONE);
        optionCard.removeAllViews();
        options.setSelected(false);options.setText("选项");
        options.setContentDescription("本组模式、地区、节点来源和排序");
        surface(options,Color.TRANSPARENT,14);results.setVisibility(VISIBLE);
        return true;
    }
    private void drawOptions(){
        final JSONObject p=profile;
        final int index=group;
        optionCard.removeAllViews();
        if(p==null)return;
        drawPolicy(p,index);
        if(!book.sources.isEmpty()){
            TextView filter=command("来源 · "+(sourceFilter<0?"全部来源":book.sources.get(sourceFilter))+"  ›",a.green,false);
            filter.setOnClickListener(v->{
                List<String> titles=new ArrayList<>(book.sources);titles.add(0,"全部来源");
                a.dialog().setTitle("按来源筛选列表")
                    .setSingleChoiceItems(titles.toArray(new String[0]),sourceFilter+1,(d,i)->{
                        d.dismiss();
                        if(validOptions(p,index)){sourceFilter=i-1;refilter();}
                    }).setNegativeButton("取消",null).show();
            });
            optionCard.addView(filter,-1,-2);
        }
        Appearance.choices(a,optionCard,"节点排序",NodeBook.ORDERS,book.order,false,which->{
            if(book.order==which)return;
            book.order=which;a.prefs.edit().putInt(NodeBook.ORDER,which).apply();
            refresh(true);drawOptions();
        });
        Appearance.choices(a,optionCard,"收藏位置",new String[]{"按当前排序","收藏置顶"},
            book.favoritesFirst?1:0,false,which->{
                book.favoritesFirst=which==1;
                a.prefs.edit().putBoolean(NodeBook.FAVORITES_FIRST,book.favoritesFirst).apply();
                refresh(true);drawOptions();
            });
        Appearance.choices(a,optionCard,"节点列表",new String[]{"舒展","紧凑"},book.compact?1:0,false,which->{
            book.compact=which==1;
            a.prefs.edit().putBoolean(NodeBook.COMPACT,book.compact).apply();refresh(false);drawOptions();
        });
        String key=Tunnel.holdKey(p,Engine.KEYS[index]);
        boolean held=a.prefs.getBoolean(key,false);
        String auto=a.prefs.getBoolean(Tunnel.AUTO_SWITCH,false)?"已开启":"已关闭";
        Appearance.choices(a,optionCard,LABELS[index]+"  ·  自动换点",new String[]{"跟随总开关","固定本组"},
            held?1:0,false,which->{
                if(!validOptions(p,index))return;
                boolean hold=which==1;
                if(a.prefs.getBoolean(key,false)==hold)return;
                a.prefs.edit().putBoolean(key,hold).apply();Tunnel.policyChanged();
                report=hold?"已固定本组，仍可手动选点":"已跟随总开关";
                updateStatus();drawOptions();
            });
        optionCard.addView(new Space(a),1,a.dp(6));
        optionCard.addView(a.label("总开关"+auto+"，可在连接页调整。固定后只允许手动换点。",13,a.dim,false));
        Appearance.choices(a,optionCard,"全局巡检间隔",MainActivity.PERIOD_NAMES,a.periodChoice(),false,which->{
            if(validOptions(p,index)&&which!=a.periodChoice())a.setPeriod(which);
        });
        LinearLayout row=a.layout(true);
        TextView unify=command("统一选点",a.green,false);
        unify.setOnClickListener(v->{if(validOptions(p,index)){cancel(false);a.unify(p);}});
        TextView profiles=command("管理订阅",a.green,false);
        profiles.setOnClickListener(v->a.switchTab(1));
        a.fill(row,unify);a.fill(row,profiles);
        optionCard.addView(new Space(a),1,a.dp(10));optionCard.addView(row,-1,-2);
    }
    private void drawPolicy(JSONObject p,int index){
        String key=Engine.KEYS[index];
        RoutePolicy policy=RoutePolicy.read(a.prefs,p,key);
        Appearance.choices(a,optionCard,LABELS[index]+" · 切换模式",RoutePolicy.MODES,
            Arrays.asList(RoutePolicy.MODES).indexOf(policy.mode),false,which->
                savePolicy(p,index,RoutePolicy.MODES[which],policy.regions));
        String hint=RoutePolicy.STABLE.equals(policy.mode)?
            "健康时保持当前节点。连续两次失败后，先试所选地区中的同区节点，再尝试其他已选地区。":
            RoutePolicy.SPEED.equals(policy.mode)?
            "在所选地区中优先选择速度快的节点。当前节点达标时，至少快 "+RoutePolicy.SPEED_DELTA_MS+" ms 才切换。":
            "当前节点连续两次失败或超过 "+RoutePolicy.LIMIT_MS+" ms 后，在所选地区中选择达标节点。";
        optionCard.addView(new Space(a),1,a.dp(8));
        optionCard.addView(a.label(hint,13,a.dim,false));
        Set<String> areas=RoutePolicy.available(p);
        LinearLayout row=a.layout(true);
        TextView choose=command("地区 "+policy.regions.size()+"/"+areas.size()+" ›",a.green,false);
        choose.setContentDescription("多选地区，已选 "+policy.regions.size()+" 个");
        choose.setOnClickListener(v->{
            String[] titles=areas.toArray(new String[0]);
            boolean[] selected=new boolean[titles.length];
            for(int i=0;i<titles.length;i++)selected[i]=policy.regions.contains(titles[i]);
            a.dialog().setTitle(LABELS[index]+" · 多选地区")
                .setMultiChoiceItems(titles,selected,(d,i,on)->selected[i]=on)
                .setPositiveButton("保存",(d,i)->{
                    Set<String> next=new TreeSet<>();
                    for(int j=0;j<titles.length;j++)if(selected[j])next.add(titles[j]);
                    savePolicy(p,index,policy.mode,next);
                }).setNegativeButton("取消",null).show();
        });
        TextView all=command("全选",a.green,false),clearAreas=command("清空",a.green,false);
        all.setOnClickListener(v->savePolicy(p,index,policy.mode,areas));
        clearAreas.setOnClickListener(v->savePolicy(p,index,policy.mode,Collections.emptySet()));
        a.fill(row,choose);row.addView(all);row.addView(clearAreas);optionCard.addView(row,-1,-2);
        String regions=policy.regions.isEmpty()?"未选择地区，本组暂停自动换点":String.join("、",policy.regions);
        TextView summary=a.label(regions,13,a.dim,false);
        summary.setMaxLines(3);summary.setEllipsize(TextUtils.TruncateAt.END);optionCard.addView(summary);
        Appearance.choices(a,optionCard,"列表范围",new String[]{"所有地区","仅所选地区"},regionsOnly?1:0,false,which->{
            if(validOptions(p,index)){regionsOnly=which==1;refilter();}
        });
    }
    private void savePolicy(JSONObject p,int index,String mode,Set<String> regions){
        if(!validOptions(p,index))return;
        RoutePolicy.save(a.prefs,p,Engine.KEYS[index],mode,regions);
        cancel(false);report="";refresh(true);drawOptions();
    }
    private boolean validOptions(JSONObject p,int index){
        if(optionSheet.getVisibility()==VISIBLE&&a.valid(p)&&group==index&&session==Tunnel.running)return true;
        a.warn("线路正在变化，请核对当前分组后重试");return false;
    }
    private void use(Row row){
        if(row==null||profile==null||profile!=row.profile||session!=row.engine||row.group!=group||!visible.contains(row.name))return;
        long now=SystemClock.elapsedRealtime();if(now-lastTap<350)return;
        lastTap=now;
        if(!a.valid(profile)||session!=Tunnel.running){a.warn("连接或订阅已变化，请重新选择");return;}
        if(row.name.equals(current)){report="已选中 "+row.name;updateStatus();return;}
        hideInput();cancel(false);
        a.applyNode(profile,group,row.name,session);
    }
    private void probeOrStop(){
        if(active!=null){cancel(true);return;}
        if(!Tunnel.online()){a.switchTab(0);return;}
        if(visible.isEmpty()||!a.valid(profile)||session==null||session!=Tunnel.running)return;
        dismissOptions();
        if(visible.size()>40){
            final JSONObject p=profile;final Engine e=session;
            List<String> subset=new ArrayList<>(visible);
            a.dialog().setTitle("测速 "+visible.size()+" 个节点？")
                .setMessage("只测试当前筛选结果。并发最多 3 个，可随时停止。测速会向 gstatic.com 发起请求。")
                .setNegativeButton("取消",null).setPositiveButton("开始",(d,i)->{
                    if(a.valid(p)&&session==e&&e==Tunnel.running&&subset.equals(visible)&&getVisibility()==VISIBLE)start();
                    else a.warn("筛选或连接已变化，请重新测速");
                }).show();
        }else start();
    }
    private final class Batch {
        final Engine target=session;
        final String blob=profile.optString("blob");
        final int size=visible.size();
        final ArrayDeque<String> remaining=new ArrayDeque<>(visible);
        int done,ok;
    }
    private void start(){
        if(active!=null||visible.isEmpty()||!Tunnel.online()||!a.valid(profile)||!book.matches(profile,Tunnel.running))return;
        a.clearFeedback();hideInput();report="";status.setTextColor(a.dim);
        Batch b=new Batch();active=b;updateStatus();
        for(int i=0;i<3;i++)next(b);
    }
    private void next(Batch b){
        if(active!=b||b.remaining.isEmpty())return;
        String name=b.remaining.removeFirst();
        workers.execute(()->{
            if(active!=b||b.target!=Tunnel.running)return;
            int ms=NodeBook.probe(b.target,name);
            if(active!=b)return;
            main.post(()->{
                if(active!=b)return;
                if(!a.sameSource(b.blob,b.target)||!Tunnel.online()||!book.matches(profile,b.target)){
                    cancel(false);return;
                }
                long now=SystemClock.elapsedRealtime();
                book.record(name,ms,now);
                b.done++;if(ms>0)b.ok++;
                if(b.done==b.size){
                    active=null;
                    batchUntil=now+NodeBook.TTL;
                    batchReport=report="本批 "+b.ok+" / "+b.size+" 可测通  ·  单项保留 10 分钟";
                    refresh(book.order==1);status.announceForAccessibility(report);
                }else{
                    updateStatus();adapter.notifyDataSetChanged();next(b);
                }
            });
        });
    }
    void cancel(boolean announce){
        Batch b=active;
        if(b==null)return;
        active=null;workers.getQueue().clear();
        if(announce){
            report="已停止  ·  已测 "+b.done+" / "+b.size;
            refresh(false);
        }
    }
    private final class Row {
        final LinearLayout root=a.layout(true);
        final TextView nameView=a.label("",15,a.ink,true);
        final TextView hint=line("",12,a.dim,false);
        final TextView latency=line("",13,a.dim,false);
        final TextView star=command("☆",a.dim,false);
        JSONObject profile;
        Engine engine;
        int group;
        String name;
        Row(){
            root.setTag(this);root.setDescendantFocusability(FOCUS_BLOCK_DESCENDANTS);
            LinearLayout left=a.layout(false);left.addView(nameView);left.addView(hint);a.fill(root,left);
            nameView.setEllipsize(TextUtils.TruncateAt.END);
            root.addView(latency);
            star.setFocusable(false);star.setTextSize(24);a.pad(star,5,0);
            star.setOnClickListener(v->{
                if(profile!=NodePanel.this.profile||!a.valid(profile))return;
                book.toggle(name);
                if(stars){cancel(false);report="";refresh(false);}
                else if(book.favoritesFirst){refresh(false);}
                else{paintStar();star.announceForAccessibility(book.starred(name)?"已收藏":"已取消收藏");}
            });
            root.addView(star);
        }
        void paintStar(){
            boolean on=book.starred(name);
            star.setText(on?"★":"☆");star.setTextColor(on?a.green:a.dim);
            star.setSelected(on);star.setContentDescription((on?"取消收藏 ":"收藏 ")+name);
        }
        void bind(String item){
            name=item;profile=NodePanel.this.profile;engine=session;group=NodePanel.this.group;
            boolean on=name.equals(current);
            surface(root,on?a.tint:a.card,book.compact?13:17);
            root.setPadding(a.dp(14),a.dp(book.compact?2:8),a.dp(3),a.dp(book.compact?2:8));
            nameView.setText((on?"✓  ":"")+item);nameView.setMaxLines(book.compact?1:2);
            nameView.setTextColor(on?a.green:a.ink);
            String detail="";
            if(!book.compact){
                int count=0;String other="";
                for(int i=0;i<Engine.KEYS.length;i++)
                    if(i!=group&&!LABELS[i].isEmpty()&&name.equals(a.pick(profile,Engine.KEYS[i]))){
                        other=LABELS[i];count++;
                    }
                if(on)detail=engine==null?"已预选":"当前节点";
                if(count>0){
                    String shared=count==1?other:count+" 个组";
                    detail=on?detail+" · 另有 "+shared+" 共用":(engine==null?"已预选 · ":"正在使用 · ")+shared;
                }
            }
            hint.setVisibility(detail.isEmpty()?GONE:VISIBLE);
            hint.setText(detail);
            Integer ms=book.delay(name);
            latency.setVisibility(ms==null&&engine==null?GONE:VISIBLE);
            latency.setText(NodeBook.display(ms));
            latency.setTextColor(ms==null||ms<0?a.dim:ms>0?a.green:a.alert);
            a.pad(latency,4,0);paintStar();
        }
    }
    private final class Rows extends BaseAdapter {
        public int getCount(){return visible.size();}
        public String getItem(int position){return visible.get(position);}
        public long getItemId(int position){return position;}
        public View getView(int position,View convert,ViewGroup parent){
            Row row=convert==null?new Row():(Row)convert.getTag();
            row.bind(getItem(position));return row.root;
        }
    }
}
