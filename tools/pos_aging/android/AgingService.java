package com.weidian.posaging;

import android.app.*;
import android.content.*;
import android.net.*;
import android.os.*;
import java.io.*;
import java.net.*;
import java.security.GeneralSecurityException;
import java.util.regex.*;

public final class AgingService extends Service {
    final class Local extends Binder { AgingService service() { return AgingService.this; } }
    private final Handler handler = new Handler(Looper.getMainLooper());
    private LanServer server;
    private InetAddress bound;
    String sn, endpoint = "正在连接 Wi-Fi…";
    BurnIn engine;

    @Override public void onCreate() {
        super.onCreate();
        NotificationManager notifications = getSystemService(NotificationManager.class);
        notifications.createNotificationChannel(new NotificationChannel("aging", "POS 整机老化工具",
            NotificationManager.IMPORTANCE_LOW));
        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, Station.class),
            PendingIntent.FLAG_IMMUTABLE);
        startForeground(1, new Notification.Builder(this, "aging").setContentTitle("POS 整机老化工具服务")
            .setContentText("点击返回老化界面").setContentIntent(open)
            .setSmallIcon(android.R.drawable.ic_menu_manage).setOngoing(true).build());
        SharedPreferences prefs = getSharedPreferences("station", MODE_PRIVATE);
        sn = readSerial();
        engine = new BurnIn(prefs, this);
        monitor();
    }

    // Same source and validation as the POS production test.
    private static String readSerial() {
        Pattern serial = Pattern.compile("^Serial\\s*:\\s*(\\S+)");
        try (BufferedReader reader = new BufferedReader(new FileReader("/proc/cpuinfo"))) {
            String line;
            while ((line = reader.readLine()) != null) {
                Matcher match = serial.matcher(line);
                if (!match.find()) continue;
                String value = match.group(1);
                if (value.matches("[a-zA-Z0-9_-]{3,100}") && !value.matches("0+")
                        && !value.equalsIgnoreCase("unknown") && !value.equalsIgnoreCase("null"))
                    return value;
                break;
            }
        } catch (IOException | SecurityException ignored) {}
        return "";
    }

    private InetAddress wifiAddress() {
        ConnectivityManager cm = getSystemService(ConnectivityManager.class);
        Network network = cm.getActiveNetwork();
        if (network == null) return null;
        NetworkCapabilities caps = cm.getNetworkCapabilities(network);
        LinkProperties link = cm.getLinkProperties(network);
        if (link == null || caps == null || !caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
                || !caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN)) return null;
        for (LinkAddress addr : link.getLinkAddresses()) {
            if (addr.getAddress() instanceof Inet4Address) return addr.getAddress();
        }
        return null;
    }

    private void monitor() {
        engine.tick();
        InetAddress ip = wifiAddress();
        if (server != null && (!bound.equals(ip) || server.closed())) closeServer();
        if (ip == null) endpoint = "请断开网线并连接 Wi-Fi";
        else if (server == null) {
            try {
                server = new LanServer(ip, engine, sn);
                bound = ip;
                endpoint = ip.getHostAddress();
            } catch (GeneralSecurityException e) { endpoint = "无法初始化设备证书"; }
            catch (IOException e) { endpoint = "服务端口不可用，正在重试"; }
        }
        handler.postDelayed(this::monitor, 1000);
    }

    private void closeServer() {
        if (server != null) server.close();
        server = null;
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) { return START_NOT_STICKY; }
    @Override public IBinder onBind(Intent intent) { return new Local(); }
    @Override public void onDestroy() {
        handler.removeCallbacksAndMessages(null);
        engine.visible(false);
        closeServer();
        super.onDestroy();
    }
}
