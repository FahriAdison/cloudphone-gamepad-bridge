package com.gpbridge.cursor;

import android.app.Notification;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.PixelFormat;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;

import java.lang.reflect.Constructor;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;

public class CursorService extends Service {
    private static final int UDP_PORT = 18766;
    private static final int TYPE_APPLICATION_OVERLAY = 2038;
    private static final int LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES = 1;
    private static final float BASE_DENSITY = 2.0f; // 320dpi / 720p baseline
    private static final int BASE_CURSOR_SIZE_PX = 32;

    private WindowManager windowManager;
    private WindowManager.LayoutParams params;
    private CursorView cursorView;
    private Handler mainHandler;
    private DatagramSocket socket;
    private Thread udpThread;
    private volatile boolean running = false;

    // Coalesced cursor update state (zero per-packet Runnable allocation)
    private final AtomicInteger pendingX = new AtomicInteger(0);
    private final AtomicInteger pendingY = new AtomicInteger(0);
    private final AtomicBoolean pendingVisible = new AtomicBoolean(false);
    private final AtomicBoolean updateScheduled = new AtomicBoolean(false);

    private final Runnable applyUpdateRunnable = new Runnable() {
        @Override
        public void run() {
            updateScheduled.set(false);
            if (cursorView == null || windowManager == null) {
                return;
            }
            boolean show = pendingVisible.get();
            if (!show) {
                if (cursorView.getVisibility() != View.GONE) {
                    cursorView.setVisibility(View.GONE);
                }
                return;
            }
            int x = pendingX.get();
            int y = pendingY.get();
            boolean visChanged = cursorView.getVisibility() != View.VISIBLE;
            if (!visChanged && params.x == x && params.y == y) {
                return;
            }
            params.x = x;
            params.y = y;
            if (visChanged) {
                cursorView.setVisibility(View.VISIBLE);
            }
            windowManager.updateViewLayout(cursorView, params);
        }
    };

    private static class CursorView extends View {
        private final Path path = new Path();
        private final Paint fillPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Paint strokePaint = new Paint(Paint.ANTI_ALIAS_FLAG);

        CursorView(Context context, float scale) {
            super(context);
            // Classic crisp arrow cursor; hotspot (tip) is at exact (0, 0)
            path.moveTo(0f, 0f);
            path.lineTo(0f, 25f * scale);
            path.lineTo(6.5f * scale, 19.5f * scale);
            path.lineTo(11f * scale, 29f * scale);
            path.lineTo(15f * scale, 27f * scale);
            path.lineTo(10.5f * scale, 17.5f * scale);
            path.lineTo(19f * scale, 17.5f * scale);
            path.close();

            fillPaint.setStyle(Paint.Style.FILL);
            fillPaint.setColor(Color.WHITE);

            strokePaint.setStyle(Paint.Style.STROKE);
            strokePaint.setColor(Color.BLACK);
            strokePaint.setStrokeWidth(Math.max(1.8f, 2.2f * scale));
            strokePaint.setStrokeJoin(Paint.Join.MITER);
            strokePaint.setStrokeMiter(4f);
        }

        @Override
        protected void onDraw(Canvas canvas) {
            canvas.drawPath(path, fillPaint);
            canvas.drawPath(path, strokePaint);
        }
    }

    private void startAsForeground() {
        try {
            Notification.Builder builder;
            if (Build.VERSION.SDK_INT >= 26) {
                String chId = "cursor_overlay";
                NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
                Class<?> chClass = Class.forName("android.app.NotificationChannel");
                Constructor<?> chCtor = chClass.getConstructor(new Class<?>[] { String.class, CharSequence.class, int.class });
                Method ctorInvoke = Constructor.class.getMethod("newInstance", new Class<?>[] { Object[].class });
                Object ch = ctorInvoke.invoke(chCtor, new Object[] { new Object[] { chId, "Cursor Overlay", Integer.valueOf(1) } });
                Method createCh = nm.getClass().getMethod("createNotificationChannel", new Class<?>[] { chClass });
                createCh.invoke(nm, new Object[] { ch });
                Constructor<Notification.Builder> bCtor =
                        Notification.Builder.class.getConstructor(new Class<?>[] { Context.class, String.class });
                builder = (Notification.Builder) ctorInvoke.invoke(bCtor, new Object[] { new Object[] { this, chId } });
            } else {
                builder = new Notification.Builder(this);
            }
            Notification notif = builder
                    .setContentTitle("Gamepad Cursor")
                    .setContentText("Virtual cursor overlay active")
                    .setSmallIcon(android.R.drawable.ic_menu_mylocation)
                    .setOngoing(true)
                    .build();
            startForeground(1, notif);
        } catch (Exception ignored) {
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        startAsForeground();
        mainHandler = new Handler(Looper.getMainLooper());
        windowManager = (WindowManager) getSystemService(Context.WINDOW_SERVICE);
        float density = getResources().getDisplayMetrics().density;
        float scale = Math.max(0.75f, Math.min(2.5f, density / BASE_DENSITY));
        int sizePx = Math.round(BASE_CURSOR_SIZE_PX * scale);
        cursorView = new CursorView(this, scale);
        cursorView.setVisibility(View.GONE);

        int flags = WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE
                | WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE
                | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN
                | WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS;

        params = new WindowManager.LayoutParams(
                sizePx,
                sizePx,
                TYPE_APPLICATION_OVERLAY,
                flags,
                PixelFormat.TRANSLUCENT);
        params.gravity = Gravity.TOP | Gravity.LEFT;
        params.x = 0;
        params.y = 0;

        if (Build.VERSION.SDK_INT >= 28) {
            try {
                Field cutout = WindowManager.LayoutParams.class.getField("layoutInDisplayCutoutMode");
                cutout.setInt(params, LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES);
            } catch (Exception ignored) {
            }
        }

        windowManager.addView(cursorView, params);
        startUdpListener();
    }

    private void startUdpListener() {
        running = true;
        udpThread = new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    socket = new DatagramSocket(UDP_PORT, InetAddress.getByName("127.0.0.1"));
                } catch (Exception ignored) {
                    return;
                }
                byte[] buf = new byte[128];
                DatagramPacket pkt = new DatagramPacket(buf, buf.length);
                while (running) {
                    try {
                        socket.receive(pkt);
                        String msg = new String(pkt.getData(), 0, pkt.getLength(), "UTF-8").trim();
                        if (msg.length() == 0) {
                            continue;
                        }
                        if ("H".equals(msg)) {
                            pendingVisible.set(false);
                            scheduleApply();
                        } else if (msg.length() > 2 && msg.charAt(0) == 'M' && msg.charAt(1) == ' ') {
                            int sp = msg.indexOf(' ', 2);
                            if (sp > 2 && msg.indexOf(' ', sp + 1) < 0) {
                                float fx = Float.parseFloat(msg.substring(2, sp).trim());
                                float fy = Float.parseFloat(msg.substring(sp + 1).trim());
                                if (Float.isNaN(fx) || Float.isInfinite(fx)
                                        || Float.isNaN(fy) || Float.isInfinite(fy)) {
                                    continue;
                                }
                                pendingX.set(Math.round(fx));
                                pendingY.set(Math.round(fy));
                                pendingVisible.set(true);
                                scheduleApply();
                            }
                        }
                    } catch (NumberFormatException ignored) {
                    } catch (IllegalArgumentException ignored) {
                    } catch (Exception e) {
                        if (!running) {
                            break;
                        }
                    }
                }
            }
        }, "CursorUdp");
        udpThread.setDaemon(true);
        udpThread.start();
    }

    private void scheduleApply() {
        if (updateScheduled.compareAndSet(false, true)) {
            mainHandler.post(applyUpdateRunnable);
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        running = false;
        if (socket != null) {
            socket.close();
            socket = null;
        }
        if (cursorView != null && windowManager != null) {
            try {
                windowManager.removeView(cursorView);
            } catch (Exception ignored) {
            }
            cursorView = null;
        }
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
