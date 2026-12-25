package com.weidian.posaging;

import android.content.*;
import android.os.*;
import org.json.*;
import java.io.File;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicLong;

/** One run at a time. Load, sampling and protection use the POS monotonic clock. */
final class BurnIn {
    static final int CORES = Runtime.getRuntime().availableProcessors();
    static final int BLOCK = 65536;
    private final SharedPreferences prefs;
    private final Context context;
    private final File sensor = LoadPlan.sensor();
    private static final String[] KEYS = {"cpu", "ddr", "screen", "wifi"};
    private JSONArray selected = new JSONArray();
    private final String[] items = {"CPU", "DDR", "屏幕", "Wi-Fi"};
    private final int[] failures = new int[4];
    private final long[] previous = new long[4];
    private String state = "IDLE", message = "等待电脑启动", run = "", owner = "";
    private int frames, packets, temperature, peak, seq, seconds, threads, mib;
    private long start, elapsed, cpu, memory, nextSample;
    private ExecutorService pool;
    private Work work;
    private LoadPlan plan;
    private JSONArray events = new JSONArray();
    private boolean visible;

    BurnIn(SharedPreferences prefs, Context context) {
        this.prefs = prefs;
        this.context = context;
        try {
            JSONObject old = new JSONObject(prefs.getString("last", "{}"));
            owner = old.optString("account");
            state = old.optString("state", state);
            message = old.optString("message", message);
            run = old.optString("run");
            seconds = old.optInt("seconds");
            threads = old.optInt("threads");
            mib = old.optInt("mib");
            peak = old.optInt("peak_c", -1);
            frames = old.optInt("frames");
            packets = old.optInt("packets");
            cpu = old.optLong("cpu");
            memory = old.optLong("memory");
            elapsed = old.optLong("elapsed") * 1000;
            if (old.has("items")) selected = old.getJSONArray("items");
            if (old.has("events")) events = old.getJSONArray("events");
            if (running()) finish("FAIL", "服务中断，未完成老化");
        } catch (JSONException ignored) {
            state = "FAIL";
            message = "上次结果无法读取";
        }
        temperature = LoadPlan.temperature(sensor);
    }

    synchronized boolean running() { return state.equals("RUNNING"); }
    synchronized boolean belongs(String account, String task) {
        return !run.isEmpty() && run.equals(task) && owner.equals(account);
    }

    synchronized void visible(boolean value) {
        visible = value;
        if (!visible && running()) finish("FAIL", "老化应用离开前台");
    }

    synchronized void start(JSONObject cmd) throws JSONException {
        if (running() || pool != null && !pool.isTerminated())
            throw new IllegalStateException("已有任务运行或正在释放资源");
        if (!visible || !interactive()) throw new IllegalStateException("请在 POS 前台打开老化工具");
        LoadPlan config = new LoadPlan(cmd, context);
        temperature = LoadPlan.temperature(sensor);
        if (config.stopC > 0 && temperature < 0)
            throw new IllegalStateException("系统不提供 CPU 温度，无法执行指定温度上限");
        if (LoadPlan.hot(context) || config.stopC > 0 && temperature >= config.stopC)
            throw new IllegalStateException("设备温度过高，请先降温");
        run = cmd.getString("run");
        owner = cmd.getString("account");
        plan = config;
        selected = new JSONArray(plan.items);
        seconds = plan.seconds;
        threads = plan.threads;
        mib = plan.mib;
        start = now();
        nextSample = 30000;
        cpu = memory = packets = frames = seq = 0;
        peak = temperature;
        elapsed = 0;
        events = new JSONArray();
        java.util.Arrays.fill(failures, 0);
        java.util.Arrays.fill(previous, 0);
        state = "RUNNING";
        message = "老化进行中";
        save();
        work = new Work(mib, plan.cpuPct);
        try {
            int workers = threads + (mib > 0 ? 1 : 0);
            pool = workers > 0 ? Executors.newFixedThreadPool(workers) : null;
            if (mib > 0) pool.execute(work::memory);
            for (int i = 0; i < threads; i++) pool.execute(work::cpu);
        } catch (RuntimeException | OutOfMemoryError ex) {
            finish("FAIL", "无法分配老化资源");
        }
    }

    synchronized void stop(String id) {
        if (running() && run.equals(id)) finish("STOPPED", "已手动停止");
    }

    synchronized boolean cycling() {
        return running() && plan.items.contains("screen");
    }

    synchronized void frame() {
        if (cycling()) {
            frames++;
        }
    }

    synchronized void probe(String id) {
        if (running() && plan.items.contains("wifi") && run.equals(id)) {
            packets++;
            tick();
        }
    }

    private long now() { return SystemClock.elapsedRealtime(); }
    private boolean interactive() { return context.getSystemService(PowerManager.class).isInteractive(); }

    private void event(int index, String kind, long value) {
        try {
            events.put(new JSONObject().put("seq", ++seq).put("elapsed", elapsed / 1000)
                .put("item", items[index]).put("kind", kind).put("attempt", failures[index])
                .put("value", value).put("previous", previous[index]));
            // The controller imports events by sequence. Keep a bounded tail for reconnects.
            if (events.length() > 64) events.remove(0);
        } catch (JSONException ex) { throw new IllegalStateException(ex); }
    }

    private void sample() {
        long[] counters = {cpu, memory, frames, packets};
        boolean pending = false;
        String failure = "";
        for (int i = 0; i < counters.length; i++) {
            if (!plan.items.contains(KEYS[i])) continue;
            if (counters[i] <= previous[i]) {
                failures[i]++;
                boolean exhausted = failures[i] > plan.retries;
                event(i, exhausted ? "failed" : "retry", counters[i]);
                if (exhausted) failure = items[i] + " 连续采样异常，重试已用尽";
                pending = true;
                message = items[i] + " 采样异常，等待复测 " + failures[i] + "/" + plan.retries;
            } else if (failures[i] > 0) {
                event(i, "recovered", counters[i]);
                failures[i] = 0;
            }
            previous[i] = counters[i];
        }
        nextSample += 30000;
        if (!failure.isEmpty()) finish("FAIL", failure);
        else if (!pending) {
            message = "老化进行中";
            if (elapsed >= seconds * 1000L && (!cycling() || frames >= 9))
                finish("PASS", "所选老化项已通过");
        }
    }

    synchronized void tick() {
        if (!running()) return;
        elapsed = now() - start;
        cpu = work.cycles.get();
        memory = work.passes.get();
        temperature = LoadPlan.temperature(sensor);
        peak = Math.max(peak, temperature);
        if (work.error != null) finish("FAIL", work.error);
        else if (LoadPlan.hot(context)) finish("FAIL", "系统报告严重过热");
        else if (plan.stopC > 0 && temperature < 0) finish("FAIL", "CPU 温度保护读数失效");
        else if (plan.stopC > 0 && temperature >= plan.stopC) finish("FAIL", "CPU 温度达到停止阈值");
        else if (!interactive()) finish("FAIL", "屏幕熄灭");
        // Allow an in-flight sample ten seconds of network jitter at each 30 s boundary.
        else if (elapsed >= nextSample && (!plan.items.contains("wifi")
                || packets > previous[3] || elapsed >= nextSample + 10000))
            sample();
    }

    synchronized void finish(String result, String reason) {
        if (!running()) return;
        if (pool != null) pool.shutdownNow();
        state = result;
        message = reason;
        save();
    }

    synchronized JSONObject status() {
        try {
            return new JSONObject().put("items", selected).put("run", run).put("state", state).put("message", message)
                .put("elapsed", elapsed / 1000).put("seconds", seconds).put("cores", CORES)
                .put("threads", threads).put("cpu", cpu).put("memory", memory).put("mib", mib)
                .put("packets", packets).put("frames", frames).put("model", Build.MODEL)
                .put("account", owner).put("temp_c", temperature).put("peak_c", peak)
                .put("events", new JSONArray(events.toString()));
        } catch (JSONException e) { throw new IllegalStateException(e); }
    }

    private void save() { prefs.edit().putString("last", status().toString()).commit(); }

    private static final class Work {
        final AtomicLong cycles = new AtomicLong(), passes = new AtomicLong();
        final int mib, duty;
        volatile String error;

        Work(int mib, int duty) { this.mib = mib; this.duty = duty; }

        void cpu() {
            android.os.Process.setThreadPriority(android.os.Process.THREAD_PRIORITY_BACKGROUND);
            while (!Thread.currentThread().isInterrupted()) {
                long begin = System.nanoTime();
                do {
                    int x = 1;
                    for (int i = 0; i < 1000000; i++) x = x * 1664525 + 1013904223;
                    if (x != 0x15d54c41) {
                        error = "CPU 计算结果异常";
                        return;
                    }
                    cycles.incrementAndGet();
                } while (System.nanoTime() - begin < duty * 1000000L && !Thread.currentThread().isInterrupted());
                long rest = 100000000L - (System.nanoTime() - begin);
                if (rest > 0) java.util.concurrent.locks.LockSupport.parkNanos(rest);
            }
        }

        void memory() {
            android.os.Process.setThreadPriority(android.os.Process.THREAD_PRIORITY_BACKGROUND);
            try {
                int[][] blocks = new int[mib][LoadPlan.MIB / 4];
                int pattern = 0x55555555;
                while (!Thread.currentThread().isInterrupted()) {
                    for (int b = 0; b < blocks.length; b++) {
                        if (Thread.currentThread().isInterrupted()) return;
                        int[] data = blocks[b];
                        for (int i = 0; i < data.length; i++) data[i] = (b * data.length + i) ^ pattern;
                    }
                    for (int b = 0; b < blocks.length; b++) {
                        if (Thread.currentThread().isInterrupted()) return;
                        int[] data = blocks[b];
                        for (int i = 0; i < data.length; i++) {
                            if (data[i] != ((b * data.length + i) ^ pattern)) {
                                error = "DDR 读写校验失败";
                                return;
                            }
                        }
                    }
                    passes.incrementAndGet();
                    pattern = ~pattern;
                }
            } catch (OutOfMemoryError e) { error = "DDR 测试内存分配失败"; }
        }
    }
}
