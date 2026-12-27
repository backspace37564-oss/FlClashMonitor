package io.routewatch.mobile;

import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.security.keystore.KeyPermanentlyInvalidatedException;
import java.security.*;
import javax.crypto.*;

final class AndroidKeyStoreVault implements KeyVault {
    private static final String PROVIDER="AndroidKeyStore";
    private static final String ALIAS="routewatch.profiles.v1";

    @Override public SecretKey key(boolean create)throws Exception{
        synchronized(AndroidKeyStoreVault.class){
            KeyStore store=KeyStore.getInstance(PROVIDER);
            store.load(null);
            Key key=store.getKey(ALIAS,null);
            if(key instanceof SecretKey)return KeyVault.requireAes((SecretKey)key);
            if(!create||key!=null||store.containsAlias(ALIAS))
                throw new InvalidKeyException("Profile key unavailable");
            return generate();
        }
    }
    private static SecretKey generate()throws GeneralSecurityException{
        KeyGenerator generator=KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES,PROVIDER);
        generator.init(new KeyGenParameterSpec.Builder(ALIAS,
            KeyProperties.PURPOSE_ENCRYPT|KeyProperties.PURPOSE_DECRYPT)
            .setKeySize(256).setRandomizedEncryptionRequired(true)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build());
        return KeyVault.requireAes(generator.generateKey());
    }
    // Only an explicitly confirmed reset can replace a permanently invalid key.
    // A bad GCM tag or temporary provider failure must never rotate a usable key.
    @Override public void prepareReset()throws Exception{
        synchronized(AndroidKeyStoreVault.class){
            try{
                Cipher.getInstance("AES/GCM/NoPadding").init(Cipher.ENCRYPT_MODE,key(true));
            }catch(GeneralSecurityException invalid){
                // A transient lookup failure (including null with an existing
                // alias) is not sufficient evidence to replace a device key.
                Throwable cause=invalid;
                for(int depth=0;depth<12&&cause!=null&&!(cause instanceof KeyPermanentlyInvalidatedException);depth++)
                    cause=cause.getCause();
                if(!(cause instanceof KeyPermanentlyInvalidatedException))throw invalid;
                // AndroidKeyStore generation replaces the alias. Never delete it up front.
                generate();
            }
        }
    }
}
