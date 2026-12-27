package io.routewatch.mobile;

import android.app.*;
import android.content.Intent;
import android.os.SystemClock;
import android.view.*;
import android.widget.*;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import org.json.JSONObject;
import java.lang.reflect.Field;
import java.util.concurrent.FutureTask;

public final class PanelChecks {
    private static void check(boolean ok,String reason){
        if(!ok)throw new AssertionError(reason);
    }
    private static Object field(Object owner,String name)throws Exception{
        Field f=owner.getClass().getDeclaredField(name);
        f.setAccessible(true);
        return f.get(owner);
    }
    private static View find(View view,String prefix){
        if(prefix==null&&view instanceof ProgressBar)return view;
        if(prefix!=null&&view instanceof TextView&&((TextView)view).getText().toString().startsWith(prefix))return view;
        if(view instanceof ViewGroup){
            ViewGroup group=(ViewGroup)view;
            for(int i=0;i<group.getChildCount();i++){
                View found=find(group.getChildAt(i),prefix);
                if(found!=null)return found;
            }
        }
        return null;
    }
    static void emptyImport(Instrumentation lab,Profiles db)throws Exception{
        check("io.routewatch.mobile.preview.lab".equals(lab.getTargetContext().getPackageName())
            &&db.list().length()==0&&Tunnel.running==null&&!Tunnel.busy,"empty offline lab only");
        MainActivity a=(MainActivity)lab.startActivitySync(new Intent(lab.getTargetContext(),MainActivity.class)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        try{importFailure(lab,a,true);}
        finally{lab.runOnMainSync(a::finish);lab.waitForIdleSync();}
        check(db.list().length()==0,"failed import modified catalog");
    }
    private static void importFailure(Instrumentation lab,MainActivity a,boolean empty)throws Exception{
        View body=(View)field(a,"body");
        CountDownLatch release=new CountDownLatch(1);
        Tunnel.worker.execute(()->{
            try{release.await(10,TimeUnit.SECONDS);}catch(InterruptedException e){Thread.currentThread().interrupt();}
        });
        try{
            FutureTask<Void> during=new FutureTask<>(()->{
                a.switchTab(1);
                Intent missing=new Intent().setData(android.net.Uri.parse("content://io.routewatch.mobile.preview.lab.missing/fixture"));
                ((MainActivity.Screen)field(a,"screen")).requests.fileLabel="";
                a.onActivityResult((Integer)field(a,"FILE"),Activity.RESULT_OK,missing);
                check(find(body,null)!=null&&find(body,"正在读取并校验节点")!=null,"no progress");
                check(find(body,"还没有订阅")==null,"empty state during import");
                for(String name:new String[]{"订阅链接","本地文件"}){
                    View v=find(body,name);
                    check(empty?v==null:v!=null&&!v.isEnabled()&&!v.isClickable(),"import guard "+name);
                }
                a.switchTab(0);
                if(empty)check(find(body,"添加第一份订阅")==null,"duplicate onboarding");
                else check(!find(body,"统一选点").isEnabled()&&!find(body,"连接").isEnabled(),"home guard");
                a.switchTab(1);
                return null;
            });
            lab.runOnMainSync(during);during.get();
        }finally{release.countDown();}
        // Input and its UI completion are now scheduled independently of the VPN worker.
        ProfileIO.jobs.submit(()->{}).get(10,TimeUnit.SECONDS);
        Tunnel.worker.submit(()->{}).get(10,TimeUnit.SECONDS);
        FutureTask<Void> after=new FutureTask<>(()->{
            check(find(body,null)==null&&find(body,"操作未完成")!=null,"missing file error");
            check(find(body,"本地文件").isEnabled()&&find(body,"订阅链接").isClickable(),"retry blocked");
            check((find(body,"还没有订阅")!=null)==empty,"wrong empty state");
            return null;
        });
        lab.runOnMainSync(after);after.get();
    }
    private static void homeBounds(Instrumentation lab,MainActivity a)throws Exception{
        FutureTask<Void> bounds=new FutureTask<>(()->{
            View body=(View)field(a,"body"),viewport=(View)field(a,"scroll");
            check(find(body,"已导入 2 个节点")!=null,"missing import result");
            for(String title:Engine.TITLES)check(find(body,title)!=null,"missing "+title);
            View last=(View)find(body,"其他流量").getParent().getParent();
            check(last.getHeight()>=a.dp(48),"small group target");
            if(viewport.getWidth()>=a.dp(380)&&viewport.getHeight()>=a.dp(640)
                    &&a.getResources().getConfiguration().fontScale<=1.01f){
                int[] row=new int[2],top=new int[2];
                last.getLocationOnScreen(row);viewport.getLocationOnScreen(top);
                check(viewport.getScrollY()==0&&row[1]+last.getHeight()<=top[1]+viewport.getHeight(),"sixth row clipped");
            }
            return null;
        });
        FutureTask<Void> prepare=new FutureTask<>(()->{
            a.switchTab(0);
            ((MainActivity.Screen)field(a,"screen")).show("已导入 2 个节点，请确认线路后连接",0);
            java.lang.reflect.Method render=MainActivity.class.getDeclaredMethod("render");
            render.setAccessible(true);render.invoke(a);
            View root=a.getWindow().getDecorView();
            root.getViewTreeObserver().addOnPreDrawListener(new ViewTreeObserver.OnPreDrawListener(){
                public boolean onPreDraw(){
                    root.getViewTreeObserver().removeOnPreDrawListener(this);
                    bounds.run();return true;
                }
            });
            root.requestLayout();return null;
        });
        lab.runOnMainSync(prepare);prepare.get();bounds.get(5,TimeUnit.SECONDS);
    }
    private static void tap(View parent,String title){
        View v=find(parent,title);
        check(v!=null&&v.isEnabled()&&v.performClick(),"missing inline control: "+title);
    }
    private static void regions(MainActivity a,NodePanel panel,View opts,JSONObject p){
        java.util.Set<String> areas=RoutePolicy.available(p);
        check(areas.size()>=2,"multi-region fixture required");
        for(int index:new int[]{0,1,2,3,5}){
            String slot=Engine.KEYS[index],prefix="policy."+p.optString("id")+"."+slot+".";
            String oldMode=a.prefs.getString(prefix+"mode",null);
            java.util.Set<String> oldAreas=a.prefs.getStringSet(prefix+"regions",null);
            try{
                panel.selectGroup(index);
                tap(opts,"全选");
                for(String mode:RoutePolicy.MODES){
                    tap(opts,mode);
                    RoutePolicy after=RoutePolicy.read(a.prefs,p,slot);
                    check(mode.equals(after.mode)&&areas.equals(after.regions),"mode lost selection: "+slot);
                    tap(opts,"清空");
                    check(RoutePolicy.read(a.prefs,p,slot).regions.isEmpty(),"clear failed: "+slot);
                    tap(opts,"全选");
                    check(RoutePolicy.read(a.prefs,p,slot).regions.equals(areas),"select all failed: "+slot);
                }
            }finally{
                a.prefs.edit().putString(prefix+"mode",oldMode).putStringSet(prefix+"regions",oldAreas).apply();
                Tunnel.policyChanged();
            }
        }
    }
    private static void options(MainActivity a,NodePanel panel,JSONObject p)throws Exception{
        int previous=(Integer)field(panel,"group");
        String[] keys={NodeBook.ORDER,NodeBook.COMPACT,NodeBook.FAVORITES_FIRST,
            Tunnel.holdKey(p,"codex"),Tunnel.holdKey(p,"google"),Tunnel.INTERVAL,NodeBook.GROUP};
        android.content.SharedPreferences.Editor restore=a.prefs.edit();
        for(String k:keys){
            Object v=a.prefs.getAll().get(k);
            if(v instanceof Boolean)restore.putBoolean(k,(Boolean)v);
            else if(v instanceof Integer)restore.putInt(k,(Integer)v);
            else restore.remove(k);
        }
        String saved=p.toString();
        NodeBook book=(NodeBook)field(panel,"book");
        boolean compact=book.compact,starred=book.favoritesFirst;
        int order=book.order;
        try{
            panel.selectGroup(1);
            View trigger=(View)field(panel,"options");
            check(trigger.performClick(),"open options");
            View opts=(View)field(panel,"optionCard");
            View sheet=(View)field(panel,"optionSheet"), rows=(View)field(panel,"results");
            check(rows.getVisibility()==View.GONE&&sheet.getVisibility()==View.VISIBLE,"options overlap");
            regions(a,panel,opts,p);
            panel.selectGroup(1);
            tap(opts,"延迟优先");tap(opts,"紧凑");tap(opts,"收藏置顶");
            NodeBook next=new NodeBook(a.prefs);
            check(next.order==1&&next.compact&&next.favoritesFirst,"display choices did not persist");
            tap(opts,"固定本组");
            a.prefs.edit().putBoolean(Tunnel.holdKey(p,"google"),true).apply();
            panel.selectGroup(0);
            tap(opts,"跟随总开关");
            check(a.prefs.getBoolean(Tunnel.holdKey(p,"codex"),false)
                &&!a.prefs.getBoolean(Tunnel.holdKey(p,"google"),true),"wrong hold scope");
            tap(opts,"5 分钟");
            check(Tunnel.interval(a.prefs)==300&&!a.prefs.getBoolean(Tunnel.AUTO_SWITCH,false),"timer enabled auto");
            a.onBackPressed();
            check(rows.getVisibility()==View.VISIBLE&&sheet.getVisibility()==View.GONE
                &&(Integer)field(a,"tab")==3,"back from options");
            check(saved.equals(p.toString())&&Tunnel.running==null,"settings changed node");
        }finally{
            panel.dismissOptions();panel.selectGroup(previous);
            restore.apply();book.compact=compact;book.order=order;book.favoritesFirst=starred;panel.refresh(false);
        }
    }
    public static void run(Instrumentation lab,Profiles db)throws Exception{
        check("io.routewatch.mobile.preview.lab".equals(lab.getTargetContext().getPackageName())
            &&Tunnel.running==null&&!Tunnel.busy,"isolated offline lab only");
        JSONObject p=db.active(),copy=new JSONObject(p.toString());
        check(MainActivity.samePayload(p,copy),"snapshot copy");
        check(!MainActivity.samePayload(p,copy.put("blob","changed")),"changed payload");
        check(!MainActivity.samePayload(p,new JSONObject(p.toString()).put("id","other")),"other source");
        Intent intent=new Intent(lab.getTargetContext(),MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        MainActivity first=(MainActivity)lab.startActivitySync(intent);
        lab.waitForIdleSync();
        Instrumentation.ActivityMonitor monitor=lab.addMonitor(MainActivity.class.getName(),null,false);
        MainActivity current=first;
        try{
            importFailure(lab,first,false);
            homeBounds(lab,first);
            FutureTask<MainActivity.Screen> before=new FutureTask<>(()->{
                first.switchTab(3);
                NodePanel panel=(NodePanel)field(first,"nodes");
                options(first,panel,p);
                panel.bind(p,"正在巡检",false);
                panel.bind(p,"",false);
                check(!"正在巡检".contentEquals(((TextView)field(panel,"status")).getText()),"stuck notice");
                MainActivity.Screen s=(MainActivity.Screen)field(first,"screen");
                s.book.record("Portland",31,SystemClock.elapsedRealtime());
                s.retry=new String[]{"fixture","https://example.invalid/retry"};
                first.onNewIntent(new Intent(Intent.ACTION_SEND).setType("text/plain")
                    .putExtra(Intent.EXTRA_TEXT,"https://example.invalid/draft"));
                Object dialog=field(first,"importing");
                first.onNewIntent(new Intent(Intent.ACTION_SEND).setType("text/plain")
                    .putExtra(Intent.EXTRA_TEXT,"https://example.invalid/second"));
                check(dialog==field(first,"importing"),"stacked import dialogs");
                ((Runnable)field(first,"captureDraft")).run();
                check("https://example.invalid/draft".equals(s.draft[1]),"share fixture");
                s.draft=null;
                first.recreate();
                return s;
            });
            lab.runOnMainSync(before);
            MainActivity.Screen kept=before.get();
            Activity next=lab.waitForMonitorWithTimeout(monitor,10000);
            check(next instanceof MainActivity&&next!=first,"recreation timeout");
            current=(MainActivity)next;
            lab.waitForIdleSync();
            MainActivity rotated=current;
            FutureTask<Void> after=new FutureTask<>(()->{
                MainActivity.Screen s=(MainActivity.Screen)field(rotated,"screen");
                check(s==kept&&Integer.valueOf(31).equals(s.book.delay("Portland")),"lost measurement");
                check(s.retry!=null&&"fixture".equals(s.retry[0]),"lost retry");
                AlertDialog dlg=(AlertDialog)field(rotated,"importing");
                check(dlg!=null&&dlg.isShowing(),"lost draft dialog");
                ((Runnable)field(rotated,"captureDraft")).run();
                check("https://example.invalid/draft".equals(s.draft[1]),"changed draft");
                s.draft=null;dlg.dismiss();
                s.show("speed",SystemClock.elapsedRealtime());
                check(s.message().isEmpty(),"expired report");
                s.show("saved",0);
                check("saved".equals(s.message()),"unrelated feedback lost");
                return null;
            });
            lab.runOnMainSync(after);after.get();
            check(db.active()==p,"unexpected catalog write");
            android.content.SharedPreferences preferences=rotated.prefs;
            android.content.SharedPreferences.Editor original=preferences.edit();
            for(Appearance.Option key:Appearance.Option.values()){
                if(preferences.contains(key.key))original.putInt(key.key,preferences.getInt(key.key,0));
                else original.remove(key.key);
            }
            try{
                preferences.edit().putInt("appearance.theme",2).putInt("appearance.accent",2)
                    .putInt("appearance.start",1).putInt("appearance.motion",1).putInt("appearance.dense",1).apply();
                // waitForMonitorWithTimeout removed the first monitor on return.
                monitor=lab.addMonitor(MainActivity.class.getName(),null,false);
                lab.runOnMainSync(()->{
                    rotated.switchTab(2);
                    rotated.showAppearance(true);
                    rotated.recreate();
                });
                Activity nextTheme=lab.waitForMonitorWithTimeout(monitor,20000);
                check(nextTheme instanceof MainActivity&&nextTheme!=rotated,"theme recreation timeout");
                current=(MainActivity)nextTheme;
                lab.waitForIdleSync();
                Appearance choices=new Appearance(preferences);
                check(current.night&&current.green==0xffd0bcff&&choices.dense()
                    &&!choices.animate()&&choices.startTab()==3,"appearance not restored");
                check((boolean)field(current,"customizing")&&((Integer)field(current,"tab"))==2,"lost appearance tab");
                check(db.active()==p&&Tunnel.running==null,"view edit changed connection");
            }finally{original.apply();}
        }finally{
            lab.removeMonitor(monitor);
            lab.runOnMainSync(current::finish);
            lab.waitForIdleSync();
        }
    }
}
