package com.quicktransfer.app;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.media.MediaScannerConnection;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Environment;
import android.os.IBinder;
import android.os.PowerManager;
import android.util.Log;
import android.webkit.MimeTypeMap;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.util.Locale;

/** 前台服务：屏幕关闭、切到后台时也保持快传运行（通知栏可见，可一键停止） */
public class ServerService extends Service {

    static final String ACTION_STOP = "com.quicktransfer.app.STOP";
    static final String CHANNEL = "quicktransfer";
    static volatile HttpServer server;
    static volatile String error;

    private PowerManager.WakeLock wake;
    private WifiManager.WifiLock wifi;
    private File share;

    /** 收到的文件放在「下载/快传」；不能写入时退回到应用自己的目录 */
    static File pickShare(Context c) {
        File pub = new File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), "快传");
        if (writable(pub)) return pub;
        File ext = c.getExternalFilesDir(null);
        if (ext != null) {
            File own = new File(ext, "快传");
            if (writable(own)) return own;
        }
        File in = new File(c.getFilesDir(), "share");
        in.mkdirs();
        return in;
    }

    private static boolean writable(File d) {
        try {
            if (!d.isDirectory() && !d.mkdirs()) return false;
            File probe = new File(d, ".probe-" + System.nanoTime());
            new FileOutputStream(probe).close();
            return probe.delete();
        } catch (Exception e) {
            return false;
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (Build.VERSION.SDK_INT >= 26) {
            NotificationChannel ch = new NotificationChannel(CHANNEL, "快传运行状态", NotificationManager.IMPORTANCE_LOW);
            ch.setShowBadge(false);
            nm.createNotificationChannel(ch);
        }
        goForeground("正在启动…");

        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        wake = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "QuickTransfer:server");
        wake.acquire();
        WifiManager wm = (WifiManager) getApplicationContext().getSystemService(WIFI_SERVICE);
        if (wm != null) {
            wifi = wm.createWifiLock(Build.VERSION.SDK_INT >= 29 ? WifiManager.WIFI_MODE_FULL_LOW_LATENCY
                    : WifiManager.WIFI_MODE_FULL_HIGH_PERF, "QuickTransfer:wifi");
            wifi.acquire();
        }

        share = pickShare(this);
        new Thread(() -> {
            HttpServer s = new HttpServer(new AndroidHost());
            try {
                s.start();
                server = s;
                error = null;
                goForeground("其他设备扫码即可互传 · 点此打开");
            } catch (Exception e) {
                error = "启动失败：" + e;
                goForeground(error);
            }
        }, "qt-start").start();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && ACTION_STOP.equals(intent.getAction())) {
            stopSelf();
            return START_NOT_STICKY;
        }
        return START_NOT_STICKY;
    }

    @Override
    public void onDestroy() {
        HttpServer s = server;
        server = null;
        if (s != null) new Thread(s::stop).start();
        if (wake != null && wake.isHeld()) wake.release();
        if (wifi != null && wifi.isHeld()) wifi.release();
        if (Build.VERSION.SDK_INT >= 24) stopForeground(STOP_FOREGROUND_REMOVE); else stopForeground(true);
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) { return null; }

    private void goForeground(String text) {
        int fl = Build.VERSION.SDK_INT >= 23 ? PendingIntent.FLAG_IMMUTABLE : 0;
        PendingIntent open = PendingIntent.getActivity(this, 0,
                new Intent(this, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP), fl);
        PendingIntent stop = PendingIntent.getService(this, 1,
                new Intent(this, ServerService.class).setAction(ACTION_STOP), fl);
        Notification.Builder b = Build.VERSION.SDK_INT >= 26 ? new Notification.Builder(this, CHANNEL) : new Notification.Builder(this);
        b.setSmallIcon(android.R.drawable.stat_sys_upload_done)
         .setContentTitle("快传正在运行")
         .setContentText(text)
         .setContentIntent(open)
         .setOngoing(true)
         .addAction(android.R.drawable.ic_menu_close_clear_cancel, "停止", stop);
        Notification n = b.build();
        if (Build.VERSION.SDK_INT >= 29) startForeground(1, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
        else startForeground(1, n);
    }

    private final class AndroidHost implements HttpServer.Host {
        @Override public File shareDir() { return share; }

        @Override public String shareLabel() {
            String p = share.getAbsolutePath();
            String dl = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS).getAbsolutePath();
            return p.startsWith(dl) ? "下载" + p.substring(dl.length()).replace('/', '/') + "（文件管理 → 下载 → 快传）" : p;
        }

        @Override public File dataDir() { return getFilesDir(); }

        @Override public byte[] asset(String name) throws IOException {
            try (InputStream in = getAssets().open(name)) {
                ByteArrayOutputStream b = new ByteArrayOutputStream();
                byte[] buf = new byte[16 * 1024];
                for (int n; (n = in.read(buf)) > 0; ) b.write(buf, 0, n);
                return b.toByteArray();
            }
        }

        @Override public String mime(String name) {
            int dot = name.lastIndexOf('.');
            String m = dot >= 0 ? MimeTypeMap.getSingleton().getMimeTypeFromExtension(name.substring(dot + 1).toLowerCase(Locale.ROOT)) : null;
            return m != null ? m : "application/octet-stream";
        }

        @Override public void onFileChanged(File f) {
            // 让相册 / 文件管理立刻看到（或移除）这个文件
            MediaScannerConnection.scanFile(ServerService.this, new String[]{f.getAbsolutePath()}, null, null);
        }

        @Override public void log(String msg) { Log.i("QuickTransfer", msg); }
    }
}
