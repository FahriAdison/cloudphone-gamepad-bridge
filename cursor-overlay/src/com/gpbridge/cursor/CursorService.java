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

public class CursorService extends Service {
    private static final int UDP_PORT = 18766;
    private static final int TYPE_APPLICATION_OVERLAY = 2038;
    private static final int LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES = 1;
    private static final int CURSOR_SIZE_PX = 32;

    private WindowManager windowManager;
    private WindowManager.LayoutParams params;
    private CursorView cursorView;
    private Handler mainHandler;
    private DatagramSocket socket;
    private Thread udpThread;
    private volatile boolean running = false;

    private static class CursorView extends View {
        private final Path path = new Path();
        private final Paint fillPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Paint strokePaint = new Paint(Paint.ANTI_ALIAS_FLAG);

        CursorView(Context context) {
            super(context);
            // Classic crisp arrow cursor; hotspot (tip) is at exact (0, 0)
            path.moveTo(0f, 0f);
            path.lineTo(0f, 25f);
            path.lineTo(6.5f, 19.5f);
            path.lineTo(11f, 29f);
            path.lineTo(15f, 27f);
            path.lineTo(10.5f, 17.5f);
            path.lineTo(19f, 17.5f);
            path.close();

            fillPaint.setStyle(Paint.Style.FILL);
            fillPaint.setColor(Color.WHITE);

            strokePaint.setStyle(Paint.Style.STROKE);
            strokePaint.setColor(Color.BLACK);
            strokePaint.setStrokeWidth(2.2f);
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
                    .setContentText("Overlay kursor aktif")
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
        cursorView = new CursorView(this);
        cursorView.setVisibility(View.GONE);

        int flags = WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE
                | WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE
                | WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN
                | WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS;

        params = new WindowManager.LayoutParams(
                CURSOR_SIZE_PX,
                CURSOR_SIZE_PX,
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
                            mainHandler.post(new Runnable() {
                                @Override
                                public void run() {
                                    if (cursorView != null && cursorView.getVisibility() != View.GONE) {
                                        cursorView.setVisibility(View.GONE);
                                    }
                                }
                            });
                        } else if (msg.startsWith("M ")) {
                            String[] parts = msg.split("\\s+");
                            if (parts.length == 3) {
                                float fx = Float.parseFloat(parts[1]);
                                float fy = Float.parseFloat(parts[2]);
                                if (Float.isNaN(fx) || Float.isInfinite(fx)
                                        || Float.isNaN(fy) || Float.isInfinite(fy)) {
                                    continue;
                                }
                                final int x = Math.round(fx);
                                final int y = Math.round(fy);
                                mainHandler.post(new Runnable() {
                                    @Override
                                    public void run() {
                                        if (cursorView == null || windowManager == null) {
                                            return;
                                        }
                                        params.x = x;
                                        params.y = y;
                                        if (cursorView.getVisibility() != View.VISIBLE) {
                                            cursorView.setVisibility(View.VISIBLE);
                                        }
                                        windowManager.updateViewLayout(cursorView, params);
                                    }
                                });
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
