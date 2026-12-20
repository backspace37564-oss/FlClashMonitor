package io.routewatch.mobile;

import android.graphics.*;
import android.graphics.drawable.*;
import android.widget.*;
import java.io.InputStream;
import java.util.HashMap;

/** Shared desktop brand assets, plus scale-independent navigation strokes. */
final class MobileArt {
    private final MainActivity app;
    private final HashMap<String,Bitmap> decoded=new HashMap<>();
    MobileArt(MainActivity app){this.app=app;}

    private Drawable brand(String key){
        String asset="codex".equals(key)?"openai":key;
        if(!decoded.containsKey(key)){
            Bitmap image=null;
            try(InputStream in=app.getAssets().open("service/"+asset+".png")){
                BitmapFactory.Options options=new BitmapFactory.Options();
                int original="google".equals(key)?192:640;
                options.inSampleSize=Integer.highestOneBit(Math.max(1,original/app.dp(32)));
                image=BitmapFactory.decodeStream(in,null,options);
            }catch(java.io.IOException ignored){}
            decoded.put(key,image);
        }
        Bitmap image=decoded.get(key);
        if(image==null)return new Mark("world",app.dim);
        BitmapDrawable out=new BitmapDrawable(app.getResources(),image);
        out.setFilterBitmap(true);
        if("codex".equals(key))out.setTint(app.ink);
        return out;
    }

    void service(LinearLayout row,String key){
        ImageView v=new ImageView(app);
        Drawable icon;
        switch(key){
            case "google":case "codex":case "muse": icon=brand(key);break;
            case "claude": icon=new Mark("rays",app.night?0xffffaf83:0xffbb562d);break;
            case "domestic": icon=new Mark("house",app.green);break;
            default: icon=new Mark("world",app.dim);
        }
        v.setImageDrawable(icon);
        v.setImportantForAccessibility(android.view.View.IMPORTANT_FOR_ACCESSIBILITY_NO);
        LinearLayout.LayoutParams params=new LinearLayout.LayoutParams(app.dp(21),app.dp(21));
        params.setMarginEnd(app.dp(13));
        row.addView(v,params);
    }

    void tab(TextView view,int tab,boolean selected){
        String name=new String[]{"home","layers","health","grid"}[tab];
        Mark mark=new Mark(name,selected?app.green:app.dim);
        int size=app.dp(21);
        mark.setBounds(0,0,size,size);
        view.setCompoundDrawablesRelative(null,mark,null,null);
        view.setCompoundDrawablePadding(app.dp(4));
    }

    void leading(TextView view,String name,int color){
        Mark mark=new Mark(name,color);
        mark.setBounds(0,0,app.dp(20),app.dp(20));
        view.setCompoundDrawablePadding(app.dp(10));
        view.setCompoundDrawablesRelative(mark,null,null,null);
    }

    static final class Mark extends Drawable {
        private final Paint p=new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Path path=new Path();
        private final String key;
        Mark(String key,int color){
            this.key=key;
            p.setColor(color);p.setStyle(Paint.Style.STROKE);p.setStrokeWidth(1.85f);
            p.setStrokeCap(Paint.Cap.ROUND);p.setStrokeJoin(Paint.Join.ROUND);
        }
        private void line(Canvas c,float... pts){
            path.rewind();path.moveTo(pts[0],pts[1]);
            for(int i=2;i<pts.length;i+=2)path.lineTo(pts[i],pts[i+1]);
            c.drawPath(path,p);
        }
        public void draw(Canvas c){
            Rect box=getBounds();
            int save=c.save();
            c.translate(box.left,box.top);c.scale(box.width()/24f,box.height()/24f);
            switch(key){
                case "home":
                case "house":
                    line(c,2,10,12,2.6f,22,10);
                    line(c,4,9,4,19,5.5f,21,18.5f,21,20,19,20,9);
                    if("home".equals(key))line(c,9,21,9,14,15,14,15,21);
                    else line(c,8.6f,14,11,16.5f,15.6f,11.6f);
                    break;
                case "grid":
                    for(int i=0;i<4;i++){
                        float x=3+10.7f*(i%2),y=3+10.7f*(i/2);
                        c.drawRoundRect(x,y,x+7.3f,y+7.3f,2,2,p);
                    }
                    break;
                case "layers":
                    line(c,2,7.5f,12,2.5f,22,7.5f,12,12.5f,2,7.5f);
                    line(c,2.5f,12.1f,12,17,21.5f,12.1f);
                    line(c,2.5f,16.6f,12,21.5f,21.5f,16.6f);
                    break;
                case "health":
                    c.drawCircle(12,12,9.7f,p);
                    line(c,5.5f,12.5f,9,12.5f,11,8,14,16,16,12,18.5f,12);
                    break;
                case "rays":
                    for(int i=0;i<12;i++){
                        c.rotate(30,12,12);c.drawLine(12,9.6f,12,i%3==0?2.7f:1.7f,p);
                    }
                    break;
                case "file":
                    line(c,6,2,14,2,20,8,20,20,18.5f,22,5.5f,22,4,20,4,4,6,2);
                    line(c,13.8f,2.6f,13.8f,8.3f,19.5f,8.3f);
                    c.drawLine(8,13,16,13,p);c.drawLine(8,17,13,17,p);
                    break;
                case "link":
                    c.rotate(-45,12,12);
                    c.drawArc(1.8f,7.5f,10.8f,16.5f,90,180,false,p);
                    c.drawArc(13.2f,7.5f,22.2f,16.5f,-90,180,false,p);
                    c.drawLine(6.3f,7.5f,10,7.5f,p);c.drawLine(6.3f,16.5f,10,16.5f,p);
                    c.drawLine(14,7.5f,17.7f,7.5f,p);c.drawLine(14,16.5f,17.7f,16.5f,p);
                    c.drawLine(7.6f,12,16.4f,12,p);
                    break;
                default:
                    c.drawCircle(12,12,9.6f,p);
                    c.drawOval(7.7f,2.5f,16.3f,21.5f,p);c.drawLine(2.7f,12,21.3f,12,p);
            }
            c.restoreToCount(save);
        }
        public void setAlpha(int alpha){p.setAlpha(alpha);invalidateSelf();}
        public void setColorFilter(ColorFilter filter){p.setColorFilter(filter);invalidateSelf();}
        public int getOpacity(){return PixelFormat.TRANSLUCENT;}
    }
}
