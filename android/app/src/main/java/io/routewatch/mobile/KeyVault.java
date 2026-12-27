package io.routewatch.mobile;

import java.security.InvalidKeyException;
import javax.crypto.SecretKey;

/** JVM checks supply a private in-memory key. The app never falls back to disk keys. */
interface KeyVault {
    SecretKey key(boolean create)throws Exception;
    static SecretKey requireAes(SecretKey candidate)throws InvalidKeyException{
        if(candidate==null||!"AES".equalsIgnoreCase(candidate.getAlgorithm()))
            throw new InvalidKeyException("Profile key unavailable");
        return candidate;
    }
    default void prepareReset()throws Exception{requireAes(key(true));}
}
