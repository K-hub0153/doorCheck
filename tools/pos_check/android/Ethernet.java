package com.weidian.posfixture;

import android.os.IBinder;
import android.os.SystemClock;
import java.io.File;
import java.lang.reflect.Method;

/** Temporary Android 13 Ethernet switch, run by the USB shell with NETWORK_SETTINGS. */
public final class Ethernet {
    private final Object service;
    private final Method toggle;

    private Ethernet() throws Exception {
        Object binder = Class.forName("android.os.ServiceManager")
                .getMethod("getService", String.class).invoke(null, "ethernet");
        service = Class.forName("android.net.IEthernetManager$Stub")
                .getMethod("asInterface", IBinder.class).invoke(null, binder);
        toggle = Class.forName("android.net.IEthernetManager")
                .getMethod("setEthernetEnabled", boolean.class);
    }

    public static void main(String[] args) throws Exception {
        if (args.length != 1 || !args[0].matches("[0-9a-f]{32}")) {
            throw new IllegalArgumentException("Missing station request ID");
        }
        String base = "/data/local/tmp/pos-net-" + args[0];
        File hold = new File(base + ".hold");
        File dex = new File(base + ".dex");
        try {
            Ethernet ethernet = new Ethernet();
            if (!hold.exists()) return;
            try {
                ethernet.toggle.invoke(ethernet.service, false);
                // A USB disconnect cannot leave the factory unit offline indefinitely.
                long deadline = SystemClock.elapsedRealtime() + 60000;
                while (hold.exists() && SystemClock.elapsedRealtime() < deadline) {
                    SystemClock.sleep(200);
                }
            } finally {
                ethernet.toggle.invoke(ethernet.service, true);
            }
        } finally {
            hold.delete();
            dex.delete();
        }
    }
}
