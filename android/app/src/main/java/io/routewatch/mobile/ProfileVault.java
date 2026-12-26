package io.routewatch.mobile;

import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.security.GeneralSecurityException;
import javax.crypto.Cipher;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/** File format: versioned magic, provider-generated 96-bit IV, ciphertext and 128-bit tag. */
final class ProfileVault {
    private static final byte[] MAGIC={0x52,0x57,1,0};
    private static final int HEADER=MAGIC.length+12;
    static final int OVERHEAD=HEADER+16;
    private final KeyVault keys;
    private volatile boolean existing;
    ProfileVault(KeyVault keys){this.keys=keys;}
    static String nodes(String blob){return "nodes/"+blob;}
    static boolean sealed(byte[] bytes){
        return bytes.length>=MAGIC.length&&bytes[0]==MAGIC[0]&&bytes[1]==MAGIC[1]
            &&bytes[2]==MAGIC[2]&&bytes[3]==MAGIC[3];
    }
    private SecretKey key(boolean create)throws Exception{
        try{
            SecretKey key=keys.key(create&&!existing);
            existing=true;
            return key;
        }catch(IOException unavailable){
            // Keep provider I/O distinct from malformed file contents.
            throw new GeneralSecurityException("Profile key unavailable",unavailable);
        }
    }
    void prepareReset()throws Exception{
        keys.prepareReset();
        existing=true;
    }
    private Cipher encrypt(OutputStream out,String scope)throws Exception{
        Cipher cipher=Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE,key(true));
        byte[] iv=cipher.getIV();
        if(iv.length!=12)throw new GeneralSecurityException("Unsupported GCM IV");
        cipher.updateAAD(scope.getBytes(StandardCharsets.UTF_8));
        out.write(MAGIC);
        out.write(iv);
        return cipher;
    }
    byte[] protect(byte[] raw,String scope)throws Exception{
        ByteArrayOutputStream out=new ByteArrayOutputStream(raw.length+OVERHEAD);
        Cipher cipher=encrypt(out,scope);
        out.write(cipher.doFinal(raw));
        return out.toByteArray();
    }
    byte[] open(byte[] bytes,String scope)throws Exception{
        if(!sealed(bytes)){
            if(bytes.length>Profiles.LIMIT)throw new IOException("Oversized legacy file");
            return bytes;
        }
        existing=true;
        if(bytes.length<OVERHEAD||bytes.length>Profiles.LIMIT+OVERHEAD)
            throw new IOException("Invalid encrypted length");
        Cipher cipher=Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE,key(false),
            new GCMParameterSpec(128,bytes,MAGIC.length,12));
        cipher.updateAAD(scope.getBytes(StandardCharsets.UTF_8));
        return cipher.doFinal(bytes,HEADER,bytes.length-HEADER);
    }

    // Read only the header on subsequent starts. Keep orphaned files recoverable.
    private static boolean encrypted(BufferedInputStream in)throws IOException{
        in.mark(MAGIC.length);
        try{
            for(byte b:MAGIC)if(in.read()!=(b&255))return false;
            return true;
        }finally{in.reset();}
    }
    void verifyMigrated(File directory,org.json.JSONArray rows)throws Exception{
        for(int i=0;i<rows.length();i++){
            String blob=rows.getJSONObject(i).getString("blob");
            File file=new File(directory,blob);
            if(!file.isFile()||Files.isSymbolicLink(file.toPath()))continue;
            try(BufferedInputStream in=new BufferedInputStream(new FileInputStream(file))){
                if(encrypted(in))open(Engine.bytes(in,Profiles.LIMIT+OVERHEAD),nodes(blob));
            }
        }
    }
    void migrateFiles(File directory)throws Exception{
        File[] files=directory.listFiles();
        if(files==null)throw new IOException("Cannot list subscriptions");
        for(File file:files){
            String name=file.getName();
            if(!file.isFile()||Files.isSymbolicLink(file.toPath()))continue;
            if(name.matches("[.]sealing-[0-9]+[.]tmp|[0-9a-f-]{36}[.]nodes[.]tmp-[0-9a-f-]{36}")){
                Files.delete(file.toPath());
                continue;
            }
            // AtomicFile owns these rollback files. openRead() consumes them.
            if(name.equals("index.json.bak")||name.equals("index.recovery.json.bak"))continue;
            if(!name.endsWith(".nodes")&&!name.endsWith(".bak"))continue;
            try(BufferedInputStream in=new BufferedInputStream(new FileInputStream(file))){
                if(!encrypted(in))rewrite(in,file,name.endsWith(".nodes")?nodes(name):"archive/"+name,false);
            }
        }
    }
    void archive(InputStream source,File path)throws Exception{
        BufferedInputStream in=new BufferedInputStream(source);
        // In particular, preserve oversized damaged ciphertext byte for byte.
        rewrite(in,path,"catalog",encrypted(in));
    }
    private void rewrite(InputStream in,File file,String scope,boolean verbatim)throws Exception{
        File stage=File.createTempFile(".sealing-",".tmp",file.getParentFile());
        try{
            try(InputStream source=in;FileOutputStream out=new FileOutputStream(stage)){
                Cipher cipher=verbatim?null:encrypt(out,scope);
                byte[] buffer=new byte[32768];
                for(int n;(n=source.read(buffer))!=-1;){
                    if(cipher==null)out.write(buffer,0,n);
                    else{
                        byte[] part=cipher.update(buffer,0,n);
                        if(part!=null)out.write(part);
                    }
                }
                if(cipher!=null)out.write(cipher.doFinal());
                out.getFD().sync();
            }
            Files.move(stage.toPath(),file.toPath(),StandardCopyOption.ATOMIC_MOVE,StandardCopyOption.REPLACE_EXISTING);
        }finally{stage.delete();}
    }
}
