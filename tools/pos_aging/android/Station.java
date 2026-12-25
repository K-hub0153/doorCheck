package com.weidian.posaging;

import android.app.Activity;
import android.content.*;
import android.graphics.*;
import android.os.*;
import android.view.*;
import android.widget.*;
import org.json.JSONObject;

public final class Station extends Activity implements ServiceConnection {
    private final Handler handler = new Handler(Looper.getMainLooper());
    private AgingService service;
    private TextView address, serial, summary;
    private View panel, screen;
    private int shown = -1;
    private boolean resumed;
    private static final int[] COLORS = {Color.RED, 0xffffa500, Color.YELLOW, Color.GREEN,
        Color.BLUE, 0xff4b0082, 0xff800080, Color.WHITE, Color.BLACK};

    private TextView label(LinearLayout layout, String text, int size, int color) {
        TextView item = new TextView(this);
        item.setGravity(Gravity.CENTER);
        item.setTextSize(size);
        item.setTextColor(color);
        item.setText(text);
        item.setPadding(4, 8, 4, 8);
        layout.addView(item);
        return item;
    }

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        getWindow().getDecorView().setSystemUiVisibility(5894);
        FrameLayout root = new FrameLayout(this);
        LinearLayout content = new LinearLayout(this);
        panel = content;
        content.setOrientation(LinearLayout.VERTICAL);
        content.setGravity(Gravity.CENTER);
        content.setBackgroundColor(0xfff4f7fb);
        label(content, "POS 整机老化工具  ·  " + Build.MODEL, 20, 0xff203655);
        address = label(content, "正在启动服务…", 28, 0xff1767c4);
        serial = label(content, "", 30, 0xff203655);
        summary = label(content, "", 18, 0xff203655);
        label(content, "请在电脑端扫描子网，勾选设备后开始老化。老化时长按屏幕停止。\n完成后请手动卸载本应用。", 15, 0xff526987);
        root.addView(content);
        screen = new View(this) {
            @Override protected void onDraw(Canvas canvas) {
                if (service != null && shown >= 0) {
                    canvas.drawColor(COLORS[shown % COLORS.length]);
                    service.engine.frame();
                }
            }
        };
        panel.setOnLongClickListener(v -> { stopRun(); return true; });
        screen.setOnLongClickListener(v -> { stopRun(); return true; });
        screen.setVisibility(View.GONE);
        root.addView(screen);
        setContentView(root);
        Intent intent = new Intent(this, AgingService.class);
        startForegroundService(intent);
        bindService(intent, this, BIND_AUTO_CREATE);
    }

    private void render() {
        if (service != null) {
            JSONObject data = service.engine.status();
            boolean cycling = service.engine.cycling();
            panel.setVisibility(cycling ? View.GONE : View.VISIBLE);
            screen.setVisibility(cycling ? View.VISIBLE : View.GONE);
            if (cycling) {
                int next = data.optInt("elapsed") / 5;
                if (shown != next) {
                    shown = next;
                    screen.invalidate();
                }
            } else {
                shown = -1;
                address.setText(service.endpoint);
                serial.setText(service.sn.isEmpty() ? "机身 SN 读取失败" : "SN   " + service.sn);
                summary.setText(data.optString("state") + "   " + data.optString("message")
                    + (data.optInt("seconds") > 0 ? "   " + data.optInt("elapsed") + " / " + data.optInt("seconds") + " 秒" : ""));
            }
        }
        handler.postDelayed(this::render, 500);
    }

    private void stopRun() {
        if (service != null) service.engine.finish("STOPPED", "已在 POS 手动停止");
    }

    @Override public void onBackPressed() {
        if (service != null && service.engine.running()) stopRun();
        else {
            stopService(new Intent(this, AgingService.class));
            finish();
        }
    }
    @Override public void onServiceConnected(ComponentName name, IBinder binder) {
        service = ((AgingService.Local)binder).service();
        service.engine.visible(resumed);
    }
    @Override public void onServiceDisconnected(ComponentName name) { service = null; }
    @Override protected void onResume() {
        super.onResume();
        resumed = true;
        if (service != null) service.engine.visible(true);
        render();
    }
    @Override protected void onPause() {
        resumed = false;
        handler.removeCallbacksAndMessages(null);
        if (service != null) service.engine.visible(false);
        super.onPause();
    }
    @Override protected void onDestroy() {
        unbindService(this);
        super.onDestroy();
    }
}
