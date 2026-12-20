package io.routewatch.mobile;

import java.io.*;
import java.nio.file.Files;
import java.util.Arrays;
import org.json.JSONObject;

public final class CatalogChecks {
    private static void check(boolean ok,String why){
        if(!ok)throw new AssertionError(why);
    }
    public static void run(android.content.Context app,Profiles db)throws Exception{
        File dir=Files.createTempDirectory(app.getCacheDir().toPath(),"catalog-check-").toFile();
        try{
            File main=new File(dir,"index.json"),copy=new File(dir,"index.recovery.json");
            Catalog c=new Catalog(dir);
            c.open();
            c.save(Catalog.empty().put("fixture",1));
            byte[] old=Files.readAllBytes(main.toPath());
            c.save(Catalog.empty().put("fixture",2));
            Files.write(main.toPath(),old);
            c=new Catalog(dir);c.open();
            check(c.locked,"stale main");
            try{c.save(Catalog.empty());throw new AssertionError("overwrote conflict");}
            catch(Engine.Problem expected){}
            check(c.recover(db,false).getInt("fixture")==2,"lost newer backup");
            Files.write(copy.toPath(),old);
            c=new Catalog(dir);c.open();
            check(c.locked&&c.recover(db,false).getInt("fixture")==2,"stale backup");

            try(RandomAccessFile f=new RandomAccessFile(main,"rw")){f.setLength(Profiles.LIMIT+1L);}
            c=new Catalog(dir);c.open();
            check(c.locked&&c.recover(db,false).getInt("fixture")==2,"oversized main");
            Files.write(main.toPath(),new byte[]{0});
            try(RandomAccessFile f=new RandomAccessFile(copy,"rw")){f.setLength(Profiles.LIMIT+2L);}
            c=new Catalog(dir);c.open();
            check(c.locked&&c.recover(db,true).getJSONArray("sources").length()==0,"oversized copy");
            boolean first=false,second=false;
            for(File f:dir.listFiles())if(f.getName().startsWith("saved-")){
                first|=f.length()==Profiles.LIMIT+1L;
                second|=f.length()==Profiles.LIMIT+2L;
            }
            check(first&&second,"missing archives");

            int[] calls={0};
            c=new Catalog(dir,file->{
                if(++calls[0]==1)throw new IOException("transient");
                return Engine.bytes(file.openRead(),Profiles.LIMIT);
            });
            c.open();c.save(Catalog.empty().put("fixture",3));
            check(calls[0]==2&&!c.locked&&!c.unsynced&&!c.uncertain,"false rollback");
            check(new Catalog(dir).open().getInt("fixture")==3,"lost commit");
            byte[] saved=Files.readAllBytes(main.toPath());
            c=new Catalog(dir,file->{
                Files.write(main.toPath(),saved);
                return saved;
            });
            c.open();
            try{c.save(Catalog.empty());throw new AssertionError("accepted old bytes");}
            catch(IOException expected){}
            check(!c.uncertain&&!c.locked&&!new File(dir,"write.pending").exists(),"old commit");
            c=new Catalog(dir,file->{throw new IOException("unreadable");});
            c.open();
            try{c.save(Catalog.empty().put("fixture",4));throw new AssertionError("false success");}
            catch(Engine.Problem expected){}
            check(c.locked&&c.uncertain&&new File(dir,"write.pending").exists(),"not protected");

            JSONObject prior=Engine.obj("link","L","expire","unknown","upload",-1,"download","45","total",50);
            JSONObject next=Engine.obj("link","L","total",0);
            Profiles.inheritUsage(next,prior);
            check(!next.has("expire")&&!next.has("upload")&&next.getLong("download")==45&&next.getLong("total")==0,"usage");
            JSONObject picks=Profiles.retainedPicks(null,Arrays.asList("X","Y"));
            prior.put("chosen",picks.put("legacy","removed").put("codex","Y"));
            JSONObject kept=Profiles.retainedPicks(prior,Arrays.asList("X","Y"));
            check(kept.length()==5&&"Y".equals(kept.getString("codex"))&&!kept.has("legacy"),"picks");
            try{Profiles.retainedPicks(prior,Arrays.asList("X"));throw new AssertionError("removed current");}
            catch(Engine.Problem expected){}
        }finally{Engine.erase(dir);}
    }
}