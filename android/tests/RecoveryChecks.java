package io.routewatch.mobile;

import android.content.Context;
import android.content.ContextWrapper;
import java.io.*;
import java.lang.reflect.Constructor;
import java.nio.file.Files;
import java.util.Arrays;
import org.json.JSONObject;

public final class RecoveryChecks {
    private static void check(boolean ok,String reason){
        if(!ok)throw new AssertionError(reason);
    }
    private static boolean same(File file,byte[] expected)throws IOException{
        return Arrays.equals(expected,Files.readAllBytes(file.toPath()));
    }
    public static void run(Context app)throws Exception{
        check("io.routewatch.mobile.preview.lab".equals(app.getPackageName())
            &&Tunnel.running==null&&!Tunnel.busy,"offline lab only");
        File root=Files.createTempDirectory(app.getCacheDir().toPath(),"resync-").toFile();
        try{
            Context isolated=new ContextWrapper(app){
                @Override public File getNoBackupFilesDir(){return root;}
                @Override public File getCacheDir(){return root;}
            };
            File dir=new File(root,"sources");
            check(dir.mkdir(),"fixture directory");
            File main=new File(dir,"index.json"),copy=new File(dir,"index.recovery.json");
            File marker=new File(dir,"write.pending"),block=new File(marker,"block");
            Catalog initial=new Catalog(dir);
            initial.open();
            initial.save(Catalog.empty().put("fixture",1));
            byte[] original=Files.readAllBytes(main.toPath());
            check(copy.delete()&&marker.mkdir()&&block.createNewFile(),"block marker removal");
            Constructor<Profiles> ctor=Profiles.class.getDeclaredConstructor(Context.class);
            ctor.setAccessible(true);
            Profiles db=ctor.newInstance(isolated);
            long revision=Profiles.revision;
            try{db.resync();throw new AssertionError("false sync success");}
            catch(Engine.Problem expected){}
            check(same(main,original)&&same(copy,original)&&db.catalog.unsynced
                &&!db.catalog.locked&&!db.catalog.uncertain,"failed retry changed primary");
            check(block.delete()&&marker.delete()&&marker.createNewFile(),"unblock");
            db.resync();db.resync();
            check(!marker.exists()&&!db.catalog.unsynced&&same(main,original)&&same(copy,original)
                &&Profiles.revision==revision,"resync republished main");
            Catalog reopened=new Catalog(dir);
            check(reopened.open().getInt("fixture")==1&&!reopened.locked&&!reopened.unsynced,"cold open");

            check(copy.delete(),"remove fixture copy");
            Catalog stale=new Catalog(dir);
            stale.open();
            byte[] other=Catalog.empty().put("fixture",99).toString().getBytes("UTF-8");
            Files.write(main.toPath(),other);
            try{stale.resync();throw new AssertionError("stale primary accepted");}
            catch(Engine.Problem expected){}
            check(!copy.exists()&&same(main,other),"copied stale data");
            Files.write(main.toPath(),original);
            Files.write(copy.toPath(),other);
            try{stale.resync();throw new AssertionError("new conflict ignored");}
            catch(Engine.Problem expected){}
            check(same(copy,other)&&same(main,original),"overwrote valid conflict");

            Files.write(copy.toPath(),original);
            Catalog uncertain=new Catalog(dir,file->{throw new IOException("readback");});
            uncertain.open();
            try{uncertain.save(Catalog.empty().put("fixture",2));throw new AssertionError("false commit");}
            catch(Engine.Problem expected){}
            byte[] committed=Files.readAllBytes(main.toPath());
            Files.write(main.toPath(),other);
            try{uncertain.recheck();throw new AssertionError("accepted unrelated data");}
            catch(Engine.Problem expected){}
            check(uncertain.locked&&uncertain.uncertain&&same(copy,original),"premature unlock");
            Files.write(main.toPath(),committed);
            check(uncertain.recheck().getInt("fixture")==2&&uncertain.unsynced,"recheck");
            uncertain.resync();
            check(same(main,committed)&&same(copy,committed)&&!marker.exists(),"replica mismatch");

            JSONObject p=Engine.obj("id","A","blob","one.nodes");
            String request=Tunnel.target(p);
            check(Tunnel.matches(request,new JSONObject(p.toString())),"same payload");
            check(!Tunnel.matches(request,p.put("id","B")),"wrong source");
            check(!Tunnel.matches(request,p.put("id","A").put("blob","two.nodes")),"replaced nodes");
            check(!Tunnel.matches(null,p)&&!Tunnel.matches("",null),"missing request");
            String msg=MainActivity.feedback(0,"","retry","old","revoked");
            check(msg.contains("retry")&&msg.contains("revoked")&&!msg.contains("old"),"masked retry");
        }finally{Engine.erase(root);}
    }
}
