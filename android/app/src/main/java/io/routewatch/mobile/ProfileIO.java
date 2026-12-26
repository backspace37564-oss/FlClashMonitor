package io.routewatch.mobile;

import java.io.IOException;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicLong;

/** The coordinator waits for input and validation. The VPN worker only receives
 * the final publication, serialized with live node switches and connection setup. */
final class ProfileIO {
    private static ThreadPoolExecutor pool(int size,String name,BlockingQueue<Runnable> queue){
        ThreadPoolExecutor pool=new ThreadPoolExecutor(size,size,20,TimeUnit.SECONDS,queue,r->{
            Thread t=new Thread(r,name);
            t.setDaemon(true);
            return t;
        });
        pool.allowCoreThreadTimeOut(true);
        return pool;
    }
    static final ExecutorService jobs=pool(1,"profile-job",new LinkedBlockingQueue<>());
    private static final ExecutorService readers=pool(2,"profile-input",new SynchronousQueue<>());
    private static final ExecutorService closers=pool(2,"profile-cancel",new LinkedBlockingQueue<>());
    private static final AtomicLong stops=new AtomicLong();
    private final long epoch=stops.get();
    private final boolean alreadyStopping=Tunnel.isStopping();

    // A stop may finish between two polls, or while a batch is between URLs.
    static void stopped(){stops.incrementAndGet();}
    void check(){
        if(alreadyStopping||Tunnel.isStopping()||epoch!=stops.get())throw new CancellationException();
    }

    static final class Input {
        private final long epoch;
        Input(long epoch){this.epoch=epoch;}
        private volatile boolean cancelled;
        private volatile Runnable release;
        void track(Runnable close){
            release=close;
            check();
        }
        void check(){
            if(cancelled||epoch!=stops.get()||Thread.currentThread().isInterrupted())throw new CancellationException();
        }
        void cancel(){
            cancelled=true;
            Runnable close=release;
            // A provider's close() or an HTTP implementation may itself block.
            if(close!=null)closers.execute(()->{
                try{close.run();}
                catch(RuntimeException failed){Engine.cleanupLog("input cancellation",failed);}
            });
        }
    }
    interface Read<T> { T run(Input input)throws Exception; }
    static final class Payload {
        final byte[] data;
        final String info;
        Payload(byte[] data,String info){this.data=data;this.info=info;}
    }

    <T> T read(Read<T> operation)throws Exception{return read(operation,60000);}
    <T> T read(Read<T> operation,long timeoutMs)throws Exception{
        check();
        Input input=new Input(epoch);
        Future<T> task;
        try{task=readers.submit(()->{input.check();return operation.run(input);});}
        catch(RejectedExecutionException full){
            throw new Engine.Problem("上次读取还未结束，请稍后重试");
        }
        long deadline=System.nanoTime()+TimeUnit.MILLISECONDS.toNanos(timeoutMs);
        try{
            for(;;){
                check();
                long left=deadline-System.nanoTime();
                if(left<=0)throw new Engine.Problem("订阅读取超时，已保留原订阅");
                try{
                    T value=task.get(Math.min(left,TimeUnit.MILLISECONDS.toNanos(50)),TimeUnit.NANOSECONDS);
                    check();
                    return value;
                }catch(TimeoutException pending){/* Check stop and the total read budget. */}
            }
        }catch(ExecutionException failure){
            check();
            throw cause(failure);
        }catch(InterruptedException stop){
            Thread.currentThread().interrupt();
            throw new CancellationException();
        }finally{
            if(!task.isDone()){
                input.cancel();
                task.cancel(true);
            }
        }
    }

    <T> T commit(Callable<T> action)throws Exception{
        check();
        Future<T> result=Tunnel.worker.submit(()->{check();return action.call();});
        // Once a commit starts the caller must not discard its stage until
        // publication or rollback has a definite outcome.
        boolean interrupted=false;
        try{
            for(;;){
                try{return result.get();}
                catch(InterruptedException stop){interrupted=true;}
                catch(ExecutionException failure){throw cause(failure);}
            }
        }finally{if(interrupted)Thread.currentThread().interrupt();}
    }
    private static Exception cause(ExecutionException failure){
        Throwable cause=failure.getCause();
        if(cause instanceof Error)throw (Error)cause;
        return cause instanceof Exception?(Exception)cause:new IOException("Input failed",cause);
    }
}
