package com.weidian.posaging;

import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import org.json.JSONObject;
import javax.net.ssl.*;
import java.io.*;
import java.net.*;
import java.security.*;
import java.util.concurrent.*;
import static java.nio.charset.StandardCharsets.UTF_8;

/** Bounded, single-request HTTPS/1.1 connections on the Wi-Fi address only. */
final class LanServer implements Closeable {
    static final int PORT = 18766;
    private final ServerSocket server;
    private final ThreadPoolExecutor workers = new ThreadPoolExecutor(2, 4, 10, TimeUnit.SECONDS,
        new ArrayBlockingQueue<>(8));
    private final BurnIn engine;
    private final String sn;

    // Per-install certificate. The desktop pins its fingerprint when discovering the device.
    private static ServerSocket secureSocket() throws IOException, GeneralSecurityException {
        String alias = "pos-aging";
        KeyStore store = KeyStore.getInstance("AndroidKeyStore");
        store.load(null);
        if (!store.containsAlias(alias)) {
            KeyPairGenerator generator = KeyPairGenerator.getInstance("EC", "AndroidKeyStore");
            generator.initialize(new KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_SIGN)
                    // Conscrypt passes the already hashed TLS transcript to the keystore.
                    .setDigests(KeyProperties.DIGEST_NONE, KeyProperties.DIGEST_SHA256).build());
            generator.generateKeyPair();
        }
        KeyManagerFactory keys = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm());
        keys.init(store, null);
        SSLContext tls = SSLContext.getInstance("TLS");
        tls.init(keys.getKeyManagers(), null, null);
        return tls.getServerSocketFactory().createServerSocket();
    }

    LanServer(InetAddress address, BurnIn engine, String sn) throws IOException, GeneralSecurityException {
        this.engine = engine;
        this.sn = sn;
        server = secureSocket();
        server.setReuseAddress(true);
        server.bind(new InetSocketAddress(address, PORT));
        new Thread(this::listen, "pos-aging-http").start();
    }

    private void listen() {
        while (!server.isClosed()) {
            try {
                Socket socket = server.accept();
                try { workers.execute(() -> handle(socket)); }
                catch (RejectedExecutionException full) { socket.close(); }
            } catch (IOException e) { if (!server.isClosed()) close(); }
        }
    }

    boolean closed() { return server.isClosed(); }

    public void close() {
        try { server.close(); } catch (IOException ignored) {}
        workers.shutdown();
    }

    private static String line(InputStream in) throws IOException {
        StringBuilder s = new StringBuilder();
        while (s.length() < 1024) {
            int c = in.read();
            if (c == -1) throw new EOFException();
            if (c == '\n') return s.toString();
            if (c != '\r') s.append((char)c);
        }
        throw new IOException("line too long");
    }

    private void reply(Socket client, JSONObject payload) throws IOException {
        byte[] body = payload.toString().getBytes(UTF_8);
        String headers = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n" +
            "Cache-Control: no-store\r\nConnection: close\r\nContent-Length: " + body.length + "\r\n\r\n";
        OutputStream out = client.getOutputStream();
        out.write(headers.getBytes(UTF_8));
        out.write(body);
        out.flush();
    }

    private void handle(Socket client) {
        try (Socket socket = client) {
            socket.setSoTimeout(3000);
            DataInputStream in = new DataInputStream(new BufferedInputStream(socket.getInputStream()));
            String request = line(in);
            int length = 0;
            for (int i = 0; ; i++) {
                if (i >= 24) return;
                String header = line(in);
                if (header.isEmpty()) break;
                int colon = header.indexOf(':');
                if (colon < 1) return;
                String name = header.substring(0, colon), value = header.substring(colon + 1).trim();
                if (name.equalsIgnoreCase("Content-Length")) length = Integer.parseInt(value);
            }
            // Keep discovery stable so the desktop can identify older installations.
            if (request.equals("GET /v3/identity HTTP/1.1")) {
                reply(socket, new JSONObject().put("service", "com.weidian.posaging")
                        .put("version", 4).put("sn", sn).put("model", android.os.Build.MODEL));
                return;
            }
            if (!request.equals("POST /v4 HTTP/1.1") || length < 1 || length > BurnIn.BLOCK + 1024) return;
            byte[] body = new byte[length];
            in.readFully(body);
            JSONObject cmd = new JSONObject(new String(body, UTF_8));
            if (closed() || sn.isEmpty() || !sn.equals(cmd.optString("sn"))) return;
            JSONObject result;
            synchronized (engine) {
                String account = cmd.getString("account"), task = cmd.optString("run");
                if (!account.matches("[a-zA-Z0-9_-]{1,64}")) return;
                if (!task.isEmpty() && !task.matches("[a-f0-9]{32}")) return;
                boolean own = engine.belongs(account, task);
                if (!own && engine.running()) {
                    reply(socket, new JSONObject().put("sn", sn).put("state", "BUSY"));
                    return;
                }
                String error = "";
                try {
                    switch (cmd.getString("op")) {
                        case "start":
                            if (task.isEmpty()) return;
                            engine.start(cmd);
                            break;
                        case "stop": if (own) engine.stop(cmd.getString("run")); break;
                        case "probe":
                            if (own && cmd.getString("block").length() == BurnIn.BLOCK)
                                engine.probe(cmd.getString("run"));
                            break;
                        case "status": if (own) engine.tick(); break;
                        default: error = "未知指令";
                    }
                } catch (IllegalStateException | IllegalArgumentException ex) { error = ex.getMessage(); }
                result = engine.status();
                if (!engine.belongs(account, task)) {
                    result = new JSONObject().put("state", "IDLE").put("run", "")
                            .put("model", android.os.Build.MODEL).put("cores", BurnIn.CORES)
                            .put("temp_c", result.optInt("temp_c", -1)).put("message", "等待启动");
                }
                result.put("sn", sn).put("error", error);
            }
            reply(socket, result);
        } catch (Exception ignored) {
            // Malformed or interrupted requests have no effect on the worker pool.
        }
    }
}
