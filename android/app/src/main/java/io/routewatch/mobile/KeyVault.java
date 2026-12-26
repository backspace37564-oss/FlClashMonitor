package io.routewatch.mobile;

import javax.crypto.SecretKey;

/** JVM checks supply a private in-memory key. The app never falls back to disk keys. */
interface KeyVault {
    SecretKey key(boolean create)throws Exception;
    default void prepareReset()throws Exception{key(true);}
}
