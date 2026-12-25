package com.weidian.posaging;

import android.app.ActivityManager;
import android.content.Context;
import android.os.Build;
import android.os.PowerManager;
import java.io.*;
import java.util.*;
import org.json.*;

/** Keep the system reserve and Java heap margin even if an excessive quota is requested. */
final class LoadPlan {
    final int seconds, threads, cpuPct, retries, stopC, mib;
    final Set<String> items = new LinkedHashSet<>();
    static final int MIB = 1024 * 1024;

    LoadPlan(JSONObject plan, Context context) throws JSONException {
        JSONArray selected = plan.optJSONArray("items");
        if (selected == null || selected.length() == 0)
            throw new IllegalArgumentException("请至少选择一个老化项");
        for (int i = 0; i < selected.length(); i++) {
            String key = selected.optString(i);
            if (!Arrays.asList("cpu", "ddr", "wifi", "screen").contains(key) || !items.add(key))
                throw new IllegalArgumentException("老化项无效或重复");
        }
        seconds = range(plan, "seconds", 60, 43200 * 60);
        threads = items.contains("cpu") ? range(plan, "threads", 1, BurnIn.CORES) : 0;
        cpuPct = threads > 0 ? range(plan, "cpu_pct", 1, 100) : 0;
        retries = range(plan, "retries", 1, 10);
        stopC = range(plan, "temp_c", 0, 120);
        if (!items.contains("ddr")) {
            mib = 0;
            return;
        }
        int ddrPct = range(plan, "ddr_pct", 1, 70);
        int reserve = range(plan, "reserve_mib", 128, 1048576);
        ActivityManager.MemoryInfo mem = new ActivityManager.MemoryInfo();
        context.getSystemService(ActivityManager.class).getMemoryInfo(mem);
        long reserved = Math.max((long)reserve * MIB, Math.max(mem.threshold, mem.availMem * 30 / 100));
        Runtime vm = Runtime.getRuntime();
        long heap = vm.maxMemory() - vm.totalMemory() + vm.freeMemory();
        long budget = Math.min(mem.totalMem * ddrPct / 100, mem.availMem - reserved);
        mib = (int)(Math.min(budget, heap * 65 / 100) / MIB);
        if (mem.lowMemory || mib < 16) throw new IllegalStateException("可用内存不足 16 MiB，请检查保留内存");
    }

    private static int range(JSONObject plan, String name, int low, int high) throws JSONException {
        int value = plan.getInt(name);
        if (value < low || value > high) throw new IllegalArgumentException("加压计划超出范围 " + name);
        return value;
    }

    static boolean hot(Context context) {
        return Build.VERSION.SDK_INT >= 29 && context.getSystemService(PowerManager.class)
                .getCurrentThermalStatus() >= PowerManager.THERMAL_STATUS_SEVERE;
    }

    private static String read(File file) throws IOException {
        try (BufferedReader reader = new BufferedReader(new FileReader(file))) {
            return reader.readLine();
        }
    }

    static File sensor() {
        File[] zones = new File("/sys/class/thermal").listFiles();
        if (zones != null) for (File zone : zones) {
            if (!zone.getName().startsWith("thermal_zone")) continue;
            try {
                String name = read(new File(zone, "type")).toLowerCase(Locale.ROOT);
                if (name.contains("soc") || name.contains("cpu")) return new File(zone, "temp");
            } catch (IOException | RuntimeException ignored) {}
        }
        return new File("/sys/class/thermal/thermal_zone0/temp");
    }

    static int temperature(File sensor) {
        try {
            String type = read(new File(sensor.getParentFile(), "type")).toLowerCase(Locale.ROOT);
            if (!type.contains("soc") && !type.contains("cpu")) return -1;
            int raw = Integer.parseInt(read(sensor).trim());
            if (raw > 1000) raw /= 1000;
            return raw >= 0 && raw <= 200 ? raw : -1;
        } catch (IOException | RuntimeException ignored) { return -1; }
    }
}
