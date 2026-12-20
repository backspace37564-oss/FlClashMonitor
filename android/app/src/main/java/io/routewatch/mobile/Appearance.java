package io.routewatch.mobile;

import android.content.SharedPreferences;
import android.content.res.Configuration;
import android.view.Gravity;
import android.view.View;
import android.widget.LinearLayout;
import android.widget.Space;
import android.widget.TextView;

/** Mobile-only presentation state. No subscription, network or guard settings live here. */
final class Appearance {
    enum Option {
        THEME("theme","界面主题","跟随系统","浅色","深色"),
        COLOR("accent","强调色","青松","海蓝","鸢尾","琥珀"),
        START("start","启动时打开","连接","节点","订阅","自查"),
        HOME("dense","首页策略组","舒展","紧凑"),
        MOTION("motion","切页动画","跟随系统","关闭");

        final String key,title;
        final String[] labels;
        Option(String key,String title,String... labels){
            this.key="appearance."+key;this.title=title;this.labels=labels;
        }
    }
    private static final int[] TABS={0,3,1,2};
    private static final int[][] INKS={
        {0xff087660,0xff92e7c9},{0xff2059bd,0xffa5c7ff},
        {0xff6741ad,0xffd0bcff},{0xff8c500b,0xffffc582}};
    private static final int[][] SURFACES={
        {0xffdff5ed,0xff213e3c},{0xffe3edff,0xff233958},
        {0xffefe9ff,0xff3b3156},{0xffffefd7,0xff493320}};
    private final SharedPreferences prefs;
    Appearance(SharedPreferences prefs){this.prefs=prefs;}

    int value(Option key){
        int v;
        try{v=prefs.getInt(key.key,0);}catch(ClassCastException invalid){return 0;}
        return v>=0&&v<key.labels.length?v:0;
    }
    int startTab(){return TABS[value(Option.START)];}
    boolean night(Configuration c){
        int mode=value(Option.THEME);
        return mode==2||mode==0&&(c.uiMode&Configuration.UI_MODE_NIGHT_MASK)==Configuration.UI_MODE_NIGHT_YES;
    }
    boolean animate(){return value(Option.MOTION)==0&&android.animation.ValueAnimator.areAnimatorsEnabled();}
    boolean dense(){return value(Option.HOME)==1;}
    void apply(MainActivity a){
        int color=value(Option.COLOR), i=a.night?1:0;
        a.green=INKS[color][i];a.tint=SURFACES[color][i];
    }

    private void choose(MainActivity a,Option key,int index){
        if(value(key)==index||a.isFinishing()||a.isDestroyed())return;
        prefs.edit().putInt(key.key,index).apply();
        if(key==Option.THEME||key==Option.COLOR)a.recreate();
        else a.showAppearance(true);
    }
    /** Reuse one accessible, wrapping choice row for appearance and node options. */
    static void choices(MainActivity a,LinearLayout panel,String title,String[] labels,int selected,
                        boolean swatches,java.util.function.IntConsumer select){
        boolean narrow=a.getResources().getConfiguration().screenWidthDp<346||
            a.getResources().getConfiguration().fontScale>1.22f;
        if(panel.getChildCount()>0)panel.addView(new Space(a),1,a.dp(13));
        panel.addView(a.label(title,15,a.ink,true));
        int columns=narrow&&labels.length>2?(labels.length==3?1:2):labels.length;
        LinearLayout row=null;
        for(int i=0;i<labels.length;i++){
            if(i%columns==0){
                panel.addView(new Space(a),1,a.dp(6));
                row=a.layout(true);panel.addView(row,-1,-2);
            }else row.addView(new Space(a),a.dp(6),1);
            boolean on=selected==i;
            int color=swatches?INKS[i][a.night?1:0]:a.green;
            TextView item=a.label(labels[i],14,on?(a.night?a.paper:0xffffffff):swatches?color:a.dim,on);
            item.setMinHeight(a.dp(48));a.pad(item,4,8);item.setGravity(Gravity.CENTER);
            item.setSelected(on);
            item.setContentDescription(title+"，"+labels[i]+(on?"，已选":""));
            int index=i;
            a.click(item,on?color:a.paper,15,()->select.accept(index));
            a.fill(row,item);
        }
    }
    void draw(MainActivity a, LinearLayout parent){
        LinearLayout panel=a.layout(false);
        panel.setBackground(a.rounded(a.card,22));
        a.pad(panel,16,18);
        for(Option key:Option.values())
            choices(a,panel,key.title,key.labels,value(key),key==Option.COLOR,i->choose(a,key,i));
        parent.addView(panel,-1,-2);
        parent.addView(new Space(a),1,a.dp(13));
        parent.addView(a.label("选择后自动保存。外观和启动页不会改变 VPN、节点或自动换点设置。",13,a.dim,false));
    }
}
