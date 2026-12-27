package io.routewatch.mobile;

import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.security.GeneralSecurityException;
import java.util.Arrays;
import java.util.HashSet;
import java.util.Set;
import java.util.regex.Pattern;
import javax.crypto.Cipher;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/** File format: versioned magic, provider-generated 96-bit IV, ciphertext and 128-bit tag. */
final class ProfileVault {
    private static final byte[] MAGIC={0x52,0x57,1,0};
    private static final Pattern BLOB=Pattern.compile("[A-Za-z0-9_-]{1,96}[.]nodes");
    private static final int HEADER=MAGIC.length+12;
    static final int OVERHEAD=HEADER+16;
    private final KeyVault keys;
    private volatile boolean existing;
    ProfileVault(KeyVault keys){this.keys=keys;}
    static boolean validBlob(String name){return name!=null&&BLOB.matcher(name).matches();}
    static String nodes(String blob){
        if(!validBlob(blob))throw new IllegalArgumentException("Invalid node file name");
        return "nodes/"+blob;
    }
    static void noLink(File path)throws IOException{
        if(Files.isSymbolicLink(path.toPath()))throw new IOException("Linked profile path");
    }
    static File nodeFile(File directory,String blob)throws IOException{
        if(!validBlob(blob))throw new IOException("Invalid node file name");
        noLink(directory);
        File file=new File(directory,blob);
        noLink(file);
        return file;
    }
    static boolean sealed(byte[] bytes){
        return bytes!=null&&bytes.length>=MAGIC.length&&bytes[0]==MAGIC[0]&&bytes[1]==MAGIC[1]
            &&bytes[2]==MAGIC[2]&&bytes[3]==MAGIC[3];
    }
    private SecretKey key(boolean create)throws Exception{
        try{
            SecretKey key=KeyVault.requireAes(keys.key(create&&!existing));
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
        if(iv==null||iv.length!=12)throw new GeneralSecurityException("Unsupported GCM IV");
        cipher.updateAAD(scope.getBytes(StandardCharsets.UTF_8));
        out.write(MAGIC);
        out.write(iv);
        return cipher;
    }
    byte[] protect(byte[] raw,String scope)throws Exception{
        if(raw==null||raw.length>Profiles.LIMIT)throw new IOException("Invalid profile length");
        ByteArrayOutputStream out=new ByteArrayOutputStream(raw.length+OVERHEAD);
        Cipher cipher=encrypt(out,scope);
        out.write(cipher.doFinal(raw));
        return out.toByteArray();
    }
    // Only migration and explicit legacy restore can admit an unsealed payload.
    // A damaged magic/version must never turn a normal read into a plaintext read.
    byte[] openLegacy(byte[] bytes,String scope)throws Exception{
        if(sealed(bytes))return open(bytes,scope);
        if(bytes==null||bytes.length==0||bytes.length>Profiles.LIMIT)throw new IOException("Invalid legacy length");
        for(byte b:bytes)if((b&255)<32&&b!='\t'&&b!='\r'&&b!='\n')throw new IOException("Invalid legacy data");
        return bytes;
    }
    byte[] open(byte[] bytes,String scope)throws Exception{
        if(!sealed(bytes))throw new IOException("Invalid encrypted header");
        existing=true;
        if(bytes.length<OVERHEAD||bytes.length>Profiles.LIMIT+OVERHEAD)
            throw new IOException("Invalid encrypted length");
        Cipher cipher=Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE,key(false),
            new GCMParameterSpec(128,bytes,MAGIC.length,12));
        cipher.updateAAD(scope.getBytes(StandardCharsets.UTF_8));
        return cipher.doFinal(bytes,HEADER,bytes.length-HEADER);
    }

    // Read only the header for unreferenced files. Keep orphans recoverable.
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
            File file=nodeFile(directory,blob);
            if(!file.isFile())continue;
            try(BufferedInputStream in=new BufferedInputStream(new FileInputStream(file))){
                byte[] raw=openLegacy(Engine.bytes(in,Profiles.LIMIT+OVERHEAD),nodes(blob));
                Arrays.fill(raw,(byte)0);
            }
        }
    }
    void migrateFiles(File directory,org.json.JSONArray sealedRows)throws Exception{
        noLink(directory);
        Set<String> protectedNames=new HashSet<>();
        if(sealedRows!=null)for(int i=0;i<sealedRows.length();i++)
            protectedNames.add(sealedRows.getJSONObject(i).getString("blob"));
        File[] files=directory.listFiles();
        if(files==null)throw new IOException("Cannot list subscriptions");
        for(File file:files){
            String name=file.getName();
            // An encrypted catalog is published AFTER migrating its nodes.
            // Never re-seal damaged/replaced content as if it were legacy data.
            if(protectedNames.contains(name)||Files.isSymbolicLink(file.toPath())||!file.isFile())continue;
            if(name.matches("[.]sealing-[0-9]+[.]tmp|[0-9a-f-]{36}[.]nodes[.]tmp-[0-9a-f-]{36}")){
                Files.delete(file.toPath());
                continue;
            }
            // AtomicFile owns these rollback files. openRead() consumes them.
            if(name.equals("index.json.bak")||name.equals("index.recovery.json.bak"))continue;
            if(!name.endsWith(".nodes")&&!name.endsWith(".bak"))continue;
            try(BufferedInputStream in=new BufferedInputStream(new FileInputStream(file))){
                if(!encrypted(in))rewrite(in,file,validBlob(name)?nodes(name):"archive/"+name,false);
            }
        }
    }
    void archive(InputStream source,File path)throws Exception{
        try(BufferedInputStream in=new BufferedInputStream(source)){
            // In particular, preserve oversized damaged ciphertext byte for byte.
            rewrite(in,path,"catalog",encrypted(in));
        }
    }
    private void rewrite(InputStream in,File file,String scope,boolean verbatim)throws Exception{
        noLink(file.getParentFile());
        noLink(file);
        File stage=File.createTempFile(".sealing-",".tmp",file.getParentFile());
        byte[] buffer=new byte[32768];
        try{
            try(InputStream source=in;FileOutputStream out=new FileOutputStream(stage)){
                Cipher cipher=verbatim?null:encrypt(out,scope);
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
        }finally{
            Arrays.fill(buffer,(byte)0);
            stage.delete();
        }
    }
}
