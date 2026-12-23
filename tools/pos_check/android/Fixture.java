package com.weidian.posfixture;

import android.app.Activity;
import android.content.Intent;
import android.graphics.*;
import android.media.*;
import android.net.wifi.*;
import android.os.*;
import android.view.*;
import android.widget.TextView;

import org.json.JSONObject;
import java.io.*;
import java.util.*;
import java.util.concurrent.*;

/** Short-lived station UI. Only shell/system callers can send commands. */
public final class Fixture extends Activity {
    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Runnable watchdog = this::finish;
    private final Runnable stopStress = this::stopLoad;
    private AudioManager audio;
    private int originalVolume = -1;
    private final Runnable stopTone = this::releaseTone;
    private ToneGenerator tone;
    private MediaRecorder recorder;
    private MediaPlayer player;
    private File clip;
    private Grid grid;
    private ExecutorService load;
    private String request;
    private final int[] colors = {Color.RED, 0xffffa500, Color.YELLOW, Color.GREEN,
            Color.BLUE, 0xff4b0082, 0xff800080, Color.WHITE, Color.BLACK};
    private int colorIndex;
    private boolean manualScreen;
    private final Runnable rotate = new Runnable() {
        public void run() {
            if (load == null) return;
            getWindow().getDecorView().setBackgroundColor(colors[colorIndex++ % colors.length]);
            handler.postDelayed(this, 5000);
        }
    };

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        getWindow().getDecorView().setSystemUiVisibility(5894); // immersive sticky
        audio = getSystemService(AudioManager.class);
        clip = new File(getCacheDir(), "mic.m4a");
        command(getIntent());
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        command(intent);
    }

    private void show(String message) {
        TextView label = new TextView(this);
        label.setGravity(Gravity.CENTER);
        label.setTextSize(28);
        label.setTextColor(Color.DKGRAY);
        label.setBackgroundColor(Color.WHITE);
        label.setText(message);
        setContentView(label);
    }

    private void reply(String error, int value) {
        try {
            JSONObject status = new JSONObject().put("id", request).put("error", error)
                .put("value", value).put("count", grid == null ? 0 : grid.cells.cardinality())
                .put("total", grid == null ? 0 : Grid.SIZE);
            File dir = getExternalFilesDir(null);
            File temp = new File(dir, "next");
            try (Writer out = new OutputStreamWriter(new FileOutputStream(temp), "UTF-8")) {
                out.write(status.toString());
            }
            if (!temp.renameTo(new File(dir, "status.json"))) throw new IOException();
        } catch (Exception e) { finish(); }
    }

    private void command(Intent intent) {
        handler.removeCallbacks(watchdog);
        handler.postDelayed(watchdog, 240000);
        request = intent.getStringExtra("id");
        String action = intent.getStringExtra("op");
        String arg = intent.getStringExtra("arg");
        int result = 0;
        try {
            switch (action) {
                case "start": show("生产模式检测"); break;
                case "wifi":
                    connect(new JSONObject(arg));
                    show("正在连接 Wi-Fi"); break;
                case "quieter":
                case "louder":
                case "headphone":
                    boolean headphone = "headphone".equals(action);
                    int volume = headphone ? 5 : ("quieter".equals(action) ? 10 : 15);
                    result = playTone(headphone, volume);
                    break;
                case "record":
                    show("拾音器检测\n请对着麦克风说话");
                    recorder = new MediaRecorder();
                    recorder.setAudioSource(MediaRecorder.AudioSource.MIC);
                    recorder.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4);
                    recorder.setAudioEncoder(MediaRecorder.AudioEncoder.AAC);
                    recorder.setOutputFile(clip.getPath());
                    recorder.setMaxDuration(15000);
                    recorder.prepare();
                    recorder.start();
                    recorder.getMaxAmplitude();
                    break;
                case "stop":
                    result = recorder.getMaxAmplitude();
                    recorder.stop();
                    recorder.release();
                    recorder = null;
                    if (result <= 0) throw new IOException("未检测到声音");
                    break;
                case "play":
                    show("拾音器检测\n正在回放");
                    player = new MediaPlayer();
                    player.setDataSource(clip.getPath());
                    player.prepare();
                    player.start();
                    result = player.getDuration();
                    break;
                case "brightness":
                    int percent = Integer.parseInt(arg);
                    if (percent < -1 || percent > 100) throw new IllegalArgumentException();
                    WindowManager.LayoutParams attrs = getWindow().getAttributes();
                    attrs.screenBrightness = percent == -1 ? -1f : percent / 100f;
                    getWindow().setAttributes(attrs);
                    result = Math.round(getWindow().getAttributes().screenBrightness * 100);
                    show(percent == -1 ? "亮度已恢复" : "屏幕亮度  " + percent + "%");
                    break;
                case "grid":
                case "clear":
                    grid = new Grid();
                    setContentView(grid);
                    break;
                case "leave":
                    grid = null;
                    show("触摸检测结束");
                    break;
                case "qr":
                    JSONObject qr = new JSONObject(arg);
                    show("SN  " + qr.getString("sn"));
                    TextView label = (TextView)((ViewGroup)findViewById(android.R.id.content)).getChildAt(0);
                    String bits = qr.getString("matrix");
                    int n = (int)Math.sqrt(bits.length());
                    Bitmap image = Bitmap.createBitmap(n, n, Bitmap.Config.ARGB_8888);
                    for (int i = 0; i < bits.length(); i++)
                        image.setPixel(i % n, i / n, bits.charAt(i) == '1' ? Color.BLACK : Color.WHITE);
                    int size = Math.min(720, getResources().getDisplayMetrics().widthPixels * 2 / 3);
                    android.graphics.drawable.BitmapDrawable icon = new android.graphics.drawable.BitmapDrawable(
                            getResources(), Bitmap.createScaledBitmap(image, size, size, false));
                    icon.setBounds(0, 0, size, size);
                    label.setCompoundDrawables(null, icon, null, null);
                    break;
                case "stress":
                    endStress();
                    manualScreen = "manual".equals(arg);
                    setContentView(new View(this));
                    int cores = Runtime.getRuntime().availableProcessors();
                    load = Executors.newFixedThreadPool(cores);
                    for (int i = 0; i < cores; i++) load.submit(() -> {
                        double x = 1;
                        while (!Thread.currentThread().isInterrupted()) {
                            for (int j = 0; j < 10000; j++) x = Math.sqrt(x + j);
                            Thread.yield();
                        }
                        return x;
                    });
                    colorIndex = 0;
                    if (manualScreen) {
                        getWindow().getDecorView().setBackgroundColor(colors[0]);
                    } else {
                        rotate.run();
                    }
                    handler.postDelayed(stopStress, 120000);
                    break;
                case "color":
                    int next = Integer.parseInt(arg);
                    if (!manualScreen || next != colorIndex + 1 || next >= colors.length)
                        throw new IOException("切色顺序异常");
                    colorIndex = next;
                    getWindow().getDecorView().setBackgroundColor(colors[colorIndex]);
                    result = colorIndex;
                    break;
                case "hold":
                    if (!manualScreen || colorIndex != Integer.parseInt(arg))
                        throw new IOException("手动屏幕检查已中断");
                    result = colorIndex;
                    break;
                case "end":
                    if (load == null && !manualScreen) throw new IOException("烤鸡已中断");
                    endStress();
                    show("屏幕检测结束");
                    break;
                case "finish": finish(); break;
                default: throw new IllegalArgumentException();
            }
            reply("", result);
        } catch (Exception e) {
            reply(action + " 执行失败 " + e.getClass().getSimpleName(), 0);
        }
    }

    private int playTone(boolean headphone, int volume) throws IOException {
        releaseTone();
        int stream = AudioManager.STREAM_MUSIC;
        originalVolume = audio.getStreamVolume(stream);
        try {
            audio.setStreamVolume(stream, volume, 0);
            int actual = audio.getStreamVolume(stream);
            show((headphone ? "耳机检测  " : "喇叭检测  ") + actual + " / " + audio.getStreamMaxVolume(stream));
            if (!headphone && actual != volume) {
                releaseTone();
                return actual;
            }
            int duration = headphone ? 1800 : 1200;
            tone = new ToneGenerator(stream, 85);
            if (!tone.startTone(ToneGenerator.TONE_DTMF_5, duration))
                throw new IOException("播放失败");
            handler.postDelayed(stopTone, duration);
            return actual;
        } catch (IOException | RuntimeException e) {
            releaseTone();
            throw e;
        }
    }

    private void releaseTone() {
        handler.removeCallbacks(stopTone);
        if (tone != null) {
            tone.release();
            tone = null;
        }
        if (originalVolume >= 0)
            audio.setStreamVolume(AudioManager.STREAM_MUSIC, originalVolume, 0);
        originalVolume = -1;
    }

    // Legacy managed Wi-Fi APIs are supported for targetSdk 28 on the factory image.
    @SuppressWarnings("deprecation")
    private void connect(JSONObject network) throws Exception {
        WifiManager wifi = getApplicationContext().getSystemService(WifiManager.class);
        WifiConfiguration config = new WifiConfiguration();
        config.SSID = JSONObject.quote(network.getString("ssid"));
        String password = network.getString("password");
        if (password.isEmpty()) config.allowedKeyManagement.set(WifiConfiguration.KeyMgmt.NONE);
        else {
            config.allowedKeyManagement.set(WifiConfiguration.KeyMgmt.WPA_PSK);
            config.preSharedKey = JSONObject.quote(password);
        }
        int id = wifi.addNetwork(config);
        if (id < 0 || !wifi.enableNetwork(id, true)) throw new IOException();
    }

    private void stopLoad() {
        handler.removeCallbacks(rotate);
        handler.removeCallbacks(stopStress);
        if (load != null) load.shutdownNow();
        load = null;
    }

    private void endStress() {
        stopLoad();
        manualScreen = false;
        getWindow().getDecorView().setBackgroundColor(Color.WHITE);
    }

    @Override protected void onDestroy() {
        handler.removeCallbacksAndMessages(null);
        endStress();
        releaseTone();
        if (player != null) player.release();
        if (recorder != null) recorder.release();
        clip.delete();
        super.onDestroy();
    }

    private final class Grid extends View {
        static final int COLS = 6, ROWS = 10, SIZE = COLS * ROWS;
        final BitSet cells = new BitSet(SIZE);
        final Paint paint = new Paint();
        Grid() { super(Fixture.this); }
        @Override protected void onDraw(Canvas canvas) {
            canvas.drawColor(Color.WHITE);
            float width = getWidth() / (float)COLS, height = getHeight() / (float)ROWS;
            for (int i = 0; i < SIZE; i++) {
                paint.setColor(cells.get(i) ? 0xff16a173 : 0xff233a59);
                float x = (i % COLS) * width, y = (i / COLS) * height;
                canvas.drawRect(x, y, x + width - 2, y + height - 2, paint);
            }
        }
        void mark(float x, float y) {
            if (x >= 0 && y >= 0 && x < getWidth() && y < getHeight())
                cells.set((int)(y * ROWS / getHeight()) * COLS + (int)(x * COLS / getWidth()));
        }
        @Override public boolean onTouchEvent(MotionEvent event) {
            int before = cells.cardinality();
            for (int i = 0; i < event.getHistorySize(); i++)
                mark(event.getHistoricalX(i), event.getHistoricalY(i));
            mark(event.getX(), event.getY());
            if (before != cells.cardinality()) {
                invalidate();
                reply("", 0);
            }
            return true;
        }
    }
}
