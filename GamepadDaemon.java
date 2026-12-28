import android.os.SystemClock;
import android.view.InputDevice;
import android.view.InputEvent;
import android.view.KeyCharacterMap;
import android.view.KeyEvent;
import android.view.MotionEvent;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.lang.reflect.Method;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.util.HashMap;
import java.util.Iterator;
import java.util.Map;

public class GamepadDaemon {
    private static final int DEFAULT_GAMEPAD_DEVICE_ID = 3;
    private static final int DEFAULT_MOUSE_DEVICE_ID = 0;
    private static final int TOUCH_DEVICE_ID = 0;
    private static final int INJECT_INPUT_EVENT_MODE_ASYNC = 0;
    private static final int MAX_POINTERS = 10;
    private static final int CURSOR_UDP_PORT = 18766;

    private static DatagramSocket cursorSocket;
    private static InetAddress cursorAddr;
    private static int lastCursorX = Integer.MIN_VALUE;
    private static int lastCursorY = Integer.MIN_VALUE;

    private static final int MOTION_SOURCE =
            InputDevice.SOURCE_JOYSTICK | InputDevice.SOURCE_GAMEPAD;
    private static final int KEY_SOURCE =
            InputDevice.SOURCE_GAMEPAD | InputDevice.SOURCE_KEYBOARD;

    private static int gamepadDeviceId = DEFAULT_GAMEPAD_DEVICE_ID;
    private static int mouseDeviceId = DEFAULT_MOUSE_DEVICE_ID;
    private static int keyboardDeviceId = KeyCharacterMap.VIRTUAL_KEYBOARD;
    private static Object inputManager;
    private static Method injectMethod;
    private static Method setActionButtonMethod;
    private static long stickDownTime;
    private static long touchDownTime;
    private static long mouseDownTime;
    private static long mousePressDownTime;
    private static int mouseButtonState = 0;
    private static float lastMouseX = 640.0f;
    private static float lastMouseY = 360.0f;

    // Reusable joystick objects
    private static final MotionEvent.PointerProperties[] JOY_PROPS = new MotionEvent.PointerProperties[1];
    private static final MotionEvent.PointerCoords[] JOY_COORDS = new MotionEvent.PointerCoords[1];
    private static final Map<Integer, Long> DOWN_TIMES = new HashMap<Integer, Long>();
    private static final Map<Integer, Long> RAW_DOWN_TIMES = new HashMap<Integer, Long>();

    // Reusable mouse hover objects (ACTION_HOVER_MOVE, SOURCE_MOUSE)
    private static final MotionEvent.PointerProperties[] MOUSE_PROPS = new MotionEvent.PointerProperties[1];
    private static final MotionEvent.PointerCoords[] MOUSE_COORDS = new MotionEvent.PointerCoords[1];

    // Multi-touch state (up to 10 pointers: id 0..9)
    private static final boolean[] PT_ACTIVE = new boolean[MAX_POINTERS];
    private static final float[] PT_X = new float[MAX_POINTERS];
    private static final float[] PT_Y = new float[MAX_POINTERS];
    private static int activeCount = 0;

    // Pre-allocated slot objects & arrays of lengths 1..MAX_POINTERS to avoid 60Hz GC churn
    private static final MotionEvent.PointerProperties[] PROP_POOL =
            new MotionEvent.PointerProperties[MAX_POINTERS];
    private static final MotionEvent.PointerCoords[] COORD_POOL =
            new MotionEvent.PointerCoords[MAX_POINTERS];
    private static final MotionEvent.PointerProperties[][] PROPS_BY_COUNT =
            new MotionEvent.PointerProperties[MAX_POINTERS + 1][];
    private static final MotionEvent.PointerCoords[][] COORDS_BY_COUNT =
            new MotionEvent.PointerCoords[MAX_POINTERS + 1][];

    static {
        JOY_PROPS[0] = new MotionEvent.PointerProperties();
        JOY_PROPS[0].id = 0;
        JOY_PROPS[0].toolType = MotionEvent.TOOL_TYPE_UNKNOWN;
        JOY_COORDS[0] = new MotionEvent.PointerCoords();

        MOUSE_PROPS[0] = new MotionEvent.PointerProperties();
        MOUSE_PROPS[0].id = 0;
        MOUSE_PROPS[0].toolType = MotionEvent.TOOL_TYPE_MOUSE;
        MOUSE_COORDS[0] = new MotionEvent.PointerCoords();

        for (int i = 0; i < MAX_POINTERS; i++) {
            PROP_POOL[i] = new MotionEvent.PointerProperties();
            PROP_POOL[i].toolType = MotionEvent.TOOL_TYPE_FINGER;
            COORD_POOL[i] = new MotionEvent.PointerCoords();
        }
        for (int count = 1; count <= MAX_POINTERS; count++) {
            PROPS_BY_COUNT[count] = new MotionEvent.PointerProperties[count];
            COORDS_BY_COUNT[count] = new MotionEvent.PointerCoords[count];
        }
    }

    private static String detectGamepadDevice(String[] args) {
        if (args != null && args.length > 0) {
            try {
                gamepadDeviceId = Integer.parseInt(args[0].trim());
                return "override";
            } catch (NumberFormatException ignored) {
            }
        }
        try {
            int[] ids = InputDevice.getDeviceIds();
            for (int i = 0; i < ids.length; i++) {
                InputDevice dev = InputDevice.getDevice(ids[i]);
                if (dev == null) {
                    continue;
                }
                int src = dev.getSources();
                boolean isPad = (src & InputDevice.SOURCE_GAMEPAD) == InputDevice.SOURCE_GAMEPAD;
                boolean isJoy = (src & InputDevice.SOURCE_JOYSTICK) == InputDevice.SOURCE_JOYSTICK;
                if (isPad || isJoy) {
                    gamepadDeviceId = ids[i];
                    return "auto(" + dev.getName() + ")";
                }
            }
        } catch (Exception ignored) {
        }
        gamepadDeviceId = DEFAULT_GAMEPAD_DEVICE_ID;
        return "fallback";
    }

    private static String detectMouseDevice() {
        int firstMouseId = -1;
        String firstMouseName = null;
        try {
            int[] ids = InputDevice.getDeviceIds();
            for (int i = 0; i < ids.length; i++) {
                InputDevice dev = InputDevice.getDevice(ids[i]);
                if (dev == null) {
                    continue;
                }
                int src = dev.getSources();
                boolean isMouse = (src & InputDevice.SOURCE_MOUSE) == InputDevice.SOURCE_MOUSE;
                if (!isMouse) {
                    continue;
                }
                String name = dev.getName();
                if (firstMouseId < 0) {
                    firstMouseId = ids[i];
                    firstMouseName = name;
                }
                if (name != null && name.toLowerCase().contains("mouse")) {
                    mouseDeviceId = ids[i];
                    return "auto(" + name + ")";
                }
            }
        } catch (Exception ignored) {
        }
        if (firstMouseId >= 0) {
            mouseDeviceId = firstMouseId;
            return "auto(" + firstMouseName + ")";
        }
        mouseDeviceId = DEFAULT_MOUSE_DEVICE_ID;
        return "fallback";
    }

    private static String detectKeyboardDevice() {
        try {
            int[] ids = InputDevice.getDeviceIds();
            for (int i = 0; i < ids.length; i++) {
                InputDevice dev = InputDevice.getDevice(ids[i]);
                if (dev == null) {
                    continue;
                }
                int src = dev.getSources();
                boolean isKb = (src & InputDevice.SOURCE_KEYBOARD) == InputDevice.SOURCE_KEYBOARD;
                if (isKb && !dev.isVirtual()) {
                    keyboardDeviceId = ids[i];
                    return "auto(" + dev.getName() + ")";
                }
            }
        } catch (Exception ignored) {
        }
        keyboardDeviceId = KeyCharacterMap.VIRTUAL_KEYBOARD;
        return "virtual(-1)";
    }

    private static void setActionButtonCompat(MotionEvent ev, int buttonBit) {
        if (setActionButtonMethod == null || buttonBit == 0) {
            return;
        }
        try {
            setActionButtonMethod.invoke(ev, Integer.valueOf(buttonBit));
        } catch (Exception ignored) {
        }
    }

    private static void inject(InputEvent event) throws Exception {
        injectMethod.invoke(inputManager, event, Integer.valueOf(INJECT_INPUT_EVENT_MODE_ASYNC));
    }

    private static int toScanCode(int keyCode) {
        switch (keyCode) {
            case 96: return 304;  // BUTTON_A
            case 97: return 305;  // BUTTON_B
            case 99: return 307;  // BUTTON_X
            case 100: return 308; // BUTTON_Y
            case 102: return 310; // BUTTON_L1
            case 103: return 311; // BUTTON_R1
            case 104: return 312; // BUTTON_L2
            case 105: return 313; // BUTTON_R2
            case 109: return 314; // BUTTON_SELECT
            case 108: return 315; // BUTTON_START
            case 106: return 317; // BUTTON_THUMBL
            case 107: return 318; // BUTTON_THUMBR
            case 19: return 103;  // DPAD_UP
            case 20: return 108;  // DPAD_DOWN
            case 21: return 105;  // DPAD_LEFT
            case 22: return 106;  // DPAD_RIGHT
            default: return 0;
        }
    }

    private static void sendAxes(float lx, float ly, float rx, float ry,
                                 float lt, float rt, float hx, float hy) throws Exception {
        JOY_COORDS[0].clear();
        JOY_COORDS[0].setAxisValue(MotionEvent.AXIS_X, lx);
        JOY_COORDS[0].setAxisValue(MotionEvent.AXIS_Y, ly);
        JOY_COORDS[0].setAxisValue(MotionEvent.AXIS_Z, rx);
        JOY_COORDS[0].setAxisValue(MotionEvent.AXIS_RZ, ry);
        JOY_COORDS[0].setAxisValue(MotionEvent.AXIS_RX, rx);
        JOY_COORDS[0].setAxisValue(MotionEvent.AXIS_RY, ry);
        JOY_COORDS[0].setAxisValue(MotionEvent.AXIS_LTRIGGER, lt);
        JOY_COORDS[0].setAxisValue(MotionEvent.AXIS_BRAKE, lt);
        JOY_COORDS[0].setAxisValue(MotionEvent.AXIS_RTRIGGER, rt);
        JOY_COORDS[0].setAxisValue(MotionEvent.AXIS_GAS, rt);
        JOY_COORDS[0].setAxisValue(MotionEvent.AXIS_HAT_X, hx);
        JOY_COORDS[0].setAxisValue(MotionEvent.AXIS_HAT_Y, hy);

        long now = SystemClock.uptimeMillis();
        MotionEvent ev = MotionEvent.obtain(
                stickDownTime,
                now,
                MotionEvent.ACTION_MOVE,
                1,
                JOY_PROPS,
                JOY_COORDS,
                0,
                0,
                1.0f,
                1.0f,
                gamepadDeviceId,
                0,
                MOTION_SOURCE,
                0);
        try {
            inject(ev);
        } finally {
            ev.recycle();
        }
    }

    private static void sendCursorUdp(String msg) {
        if (cursorSocket == null || cursorAddr == null) {
            return;
        }
        try {
            byte[] data = msg.getBytes("UTF-8");
            DatagramPacket pkt = new DatagramPacket(data, data.length, cursorAddr, CURSOR_UDP_PORT);
            cursorSocket.send(pkt);
        } catch (Exception ignored) {
        }
    }

    private static void sendMouseHover(float x, float y) throws Exception {
        sendMouseMove(x, y, true);
    }

    private static void sendMouseMove(float x, float y, boolean updateUdp) throws Exception {
        lastMouseX = x;
        lastMouseY = y;
        MOUSE_COORDS[0].clear();
        MOUSE_COORDS[0].x = x;
        MOUSE_COORDS[0].y = y;

        int action = (mouseButtonState != 0)
                ? MotionEvent.ACTION_MOVE
                : MotionEvent.ACTION_HOVER_MOVE;
        long downTime = (mouseButtonState != 0) ? mousePressDownTime : mouseDownTime;
        long now = SystemClock.uptimeMillis();
        MotionEvent ev = MotionEvent.obtain(
                downTime,
                now,
                action,
                1,
                MOUSE_PROPS,
                MOUSE_COORDS,
                0,
                mouseButtonState,
                1.0f,
                1.0f,
                mouseDeviceId,
                0,
                InputDevice.SOURCE_MOUSE,
                0);
        try {
            inject(ev);
        } finally {
            ev.recycle();
        }
        if (updateUdp) {
            int rx = Math.round(x);
            int ry = Math.round(y);
            if (rx != lastCursorX || ry != lastCursorY) {
                lastCursorX = rx;
                lastCursorY = ry;
                sendCursorUdp("M " + rx + " " + ry);
            }
        }
    }

    private static void sendMouseButton(int buttonBit, int state, float x, float y) throws Exception {
        lastMouseX = x;
        lastMouseY = y;
        MOUSE_COORDS[0].clear();
        MOUSE_COORDS[0].x = x;
        MOUSE_COORDS[0].y = y;
        long now = SystemClock.uptimeMillis();

        if (state == 1) {
            if ((mouseButtonState & buttonBit) != 0) {
                return;
            }
            boolean firstButton = (mouseButtonState == 0);
            mouseButtonState |= buttonBit;
            if (firstButton) {
                mousePressDownTime = now;
                MotionEvent downEv = MotionEvent.obtain(
                        mousePressDownTime,
                        now,
                        MotionEvent.ACTION_DOWN,
                        1,
                        MOUSE_PROPS,
                        MOUSE_COORDS,
                        0,
                        mouseButtonState,
                        1.0f,
                        1.0f,
                        mouseDeviceId,
                        0,
                        InputDevice.SOURCE_MOUSE,
                        0);
                try {
                    inject(downEv);
                } finally {
                    downEv.recycle();
                }
            }
            MotionEvent pressEv = MotionEvent.obtain(
                    mousePressDownTime,
                    now,
                    MotionEvent.ACTION_BUTTON_PRESS,
                    1,
                    MOUSE_PROPS,
                    MOUSE_COORDS,
                    0,
                    mouseButtonState,
                    1.0f,
                    1.0f,
                    mouseDeviceId,
                    0,
                    InputDevice.SOURCE_MOUSE,
                    0);
            setActionButtonCompat(pressEv, buttonBit);
            try {
                inject(pressEv);
            } finally {
                pressEv.recycle();
            }
        } else {
            if ((mouseButtonState & buttonBit) == 0) {
                return;
            }
            mouseButtonState &= ~buttonBit;
            MotionEvent relEv = MotionEvent.obtain(
                    mousePressDownTime,
                    now,
                    MotionEvent.ACTION_BUTTON_RELEASE,
                    1,
                    MOUSE_PROPS,
                    MOUSE_COORDS,
                    0,
                    mouseButtonState,
                    1.0f,
                    1.0f,
                    mouseDeviceId,
                    0,
                    InputDevice.SOURCE_MOUSE,
                    0);
            setActionButtonCompat(relEv, buttonBit);
            try {
                inject(relEv);
            } finally {
                relEv.recycle();
            }
            if (mouseButtonState == 0) {
                MotionEvent upEv = MotionEvent.obtain(
                        mousePressDownTime,
                        now,
                        MotionEvent.ACTION_UP,
                        1,
                        MOUSE_PROPS,
                        MOUSE_COORDS,
                        0,
                        0,
                        1.0f,
                        1.0f,
                        mouseDeviceId,
                        0,
                        InputDevice.SOURCE_MOUSE,
                        0);
                try {
                    inject(upEv);
                } finally {
                    upEv.recycle();
                }
            }
        }
    }

    private static void sendMouseScroll(float vscroll, float hscroll, float x, float y) throws Exception {
        lastMouseX = x;
        lastMouseY = y;
        MOUSE_COORDS[0].clear();
        MOUSE_COORDS[0].x = x;
        MOUSE_COORDS[0].y = y;
        MOUSE_COORDS[0].setAxisValue(MotionEvent.AXIS_VSCROLL, vscroll);
        MOUSE_COORDS[0].setAxisValue(MotionEvent.AXIS_HSCROLL, hscroll);
        long now = SystemClock.uptimeMillis();
        MotionEvent ev = MotionEvent.obtain(
                mouseDownTime,
                now,
                MotionEvent.ACTION_SCROLL,
                1,
                MOUSE_PROPS,
                MOUSE_COORDS,
                0,
                mouseButtonState,
                1.0f,
                1.0f,
                mouseDeviceId,
                0,
                InputDevice.SOURCE_MOUSE,
                0);
        try {
            inject(ev);
        } finally {
            ev.recycle();
        }
    }

    private static void sendRawKey(int keyCode, int state, int metaState, int repeat) throws Exception {
        long now = SystemClock.uptimeMillis();
        Integer key = Integer.valueOf(keyCode);
        int action;
        long downTime;
        if (state == 1) {
            Long prev = RAW_DOWN_TIMES.get(key);
            if (prev != null && repeat == 0) {
                return;
            }
            action = KeyEvent.ACTION_DOWN;
            if (prev != null) {
                downTime = prev.longValue();
            } else {
                downTime = now;
                RAW_DOWN_TIMES.put(key, Long.valueOf(downTime));
            }
        } else {
            action = KeyEvent.ACTION_UP;
            Long prev = RAW_DOWN_TIMES.remove(key);
            downTime = prev != null ? prev.longValue() : now;
            repeat = 0;
        }
        KeyEvent ev = new KeyEvent(
                downTime,
                now,
                action,
                keyCode,
                repeat,
                metaState,
                keyboardDeviceId,
                0,
                0,
                InputDevice.SOURCE_KEYBOARD);
        inject(ev);
    }

    private static void sendKey(int keyCode, int state) throws Exception {
        long now = SystemClock.uptimeMillis();
        Integer key = Integer.valueOf(keyCode);
        int action;
        long downTime;
        if (state == 1) {
            if (DOWN_TIMES.containsKey(key)) {
                return;
            }
            action = KeyEvent.ACTION_DOWN;
            downTime = now;
            DOWN_TIMES.put(key, Long.valueOf(downTime));
        } else {
            action = KeyEvent.ACTION_UP;
            Long prev = DOWN_TIMES.remove(key);
            downTime = prev != null ? prev.longValue() : now;
        }

        KeyEvent ev = new KeyEvent(
                downTime,
                now,
                action,
                keyCode,
                0,
                0,
                gamepadDeviceId,
                toScanCode(keyCode),
                0,
                KEY_SOURCE);
        inject(ev);
    }

    private static void dispatchTouchEvent(int action, int count, long now) throws Exception {
        MotionEvent.PointerProperties[] props = PROPS_BY_COUNT[count];
        MotionEvent.PointerCoords[] coords = COORDS_BY_COUNT[count];
        int idx = 0;
        for (int id = 0; id < MAX_POINTERS; id++) {
            if (!PT_ACTIVE[id]) {
                continue;
            }
            MotionEvent.PointerProperties p = PROP_POOL[idx];
            p.id = id;
            p.toolType = MotionEvent.TOOL_TYPE_FINGER;
            props[idx] = p;

            MotionEvent.PointerCoords c = COORD_POOL[idx];
            c.clear();
            c.x = PT_X[id];
            c.y = PT_Y[id];
            c.pressure = 1.0f;
            c.size = 1.0f;
            coords[idx] = c;
            idx++;
        }

        MotionEvent ev = MotionEvent.obtain(
                touchDownTime,
                now,
                action,
                count,
                props,
                coords,
                0,
                0,
                1.0f,
                1.0f,
                TOUCH_DEVICE_ID,
                0,
                InputDevice.SOURCE_TOUCHSCREEN,
                0);
        try {
            inject(ev);
        } finally {
            ev.recycle();
        }
    }

    private static int indexOfPointer(int targetId) {
        int idx = 0;
        for (int id = 0; id < MAX_POINTERS; id++) {
            if (!PT_ACTIVE[id]) {
                continue;
            }
            if (id == targetId) {
                return idx;
            }
            idx++;
        }
        return -1;
    }

    private static void touchDown(int id, float x, float y) throws Exception {
        if (id < 0 || id >= MAX_POINTERS) {
            return;
        }
        if (PT_ACTIVE[id]) {
            touchMove(id, x, y);
            return;
        }
        long now = SystemClock.uptimeMillis();
        PT_ACTIVE[id] = true;
        PT_X[id] = x;
        PT_Y[id] = y;
        activeCount++;

        int action;
        if (activeCount == 1) {
            touchDownTime = now;
            action = MotionEvent.ACTION_DOWN;
        } else {
            int pIdx = indexOfPointer(id);
            action = MotionEvent.ACTION_POINTER_DOWN
                    | (pIdx << MotionEvent.ACTION_POINTER_INDEX_SHIFT);
        }
        dispatchTouchEvent(action, activeCount, now);
    }

    private static void touchMove(int id, float x, float y) throws Exception {
        if (id < 0 || id >= MAX_POINTERS || !PT_ACTIVE[id]) {
            return;
        }
        PT_X[id] = x;
        PT_Y[id] = y;
        long now = SystemClock.uptimeMillis();
        dispatchTouchEvent(MotionEvent.ACTION_MOVE, activeCount, now);
    }

    private static void touchUp(int id) throws Exception {
        if (id < 0 || id >= MAX_POINTERS || !PT_ACTIVE[id]) {
            return;
        }
        long now = SystemClock.uptimeMillis();
        if (activeCount == 1) {
            dispatchTouchEvent(MotionEvent.ACTION_UP, 1, now);
            PT_ACTIVE[id] = false;
            activeCount = 0;
        } else {
            int pIdx = indexOfPointer(id);
            int action = MotionEvent.ACTION_POINTER_UP
                    | (pIdx << MotionEvent.ACTION_POINTER_INDEX_SHIFT);
            dispatchTouchEvent(action, activeCount, now);
            PT_ACTIVE[id] = false;
            activeCount--;
        }
    }

    private static void touchReset() {
        for (int id = 0; id < MAX_POINTERS; id++) {
            if (PT_ACTIVE[id]) {
                try {
                    touchUp(id);
                } catch (Exception ignored) {
                    PT_ACTIVE[id] = false;
                    activeCount = Math.max(0, activeCount - 1);
                }
            }
        }
        activeCount = 0;
    }

    private static void resetAll() {
        try {
            sendAxes(0.0f, 0.0f, 0.0f, 0.0f, 0.0f, 0.0f, 0.0f, 0.0f);
        } catch (Exception ignored) {
        }
        Iterator<Map.Entry<Integer, Long>> it = DOWN_TIMES.entrySet().iterator();
        long now = SystemClock.uptimeMillis();
        while (it.hasNext()) {
            Map.Entry<Integer, Long> entry = it.next();
            it.remove();
            try {
                int kc = entry.getKey().intValue();
                KeyEvent up = new KeyEvent(
                        entry.getValue().longValue(),
                        now,
                        KeyEvent.ACTION_UP,
                        kc,
                        0,
                        0,
                        gamepadDeviceId,
                        toScanCode(kc),
                        0,
                        KEY_SOURCE);
                inject(up);
            } catch (Exception ignored) {
            }
        }
        Iterator<Map.Entry<Integer, Long>> rawIt = RAW_DOWN_TIMES.entrySet().iterator();
        while (rawIt.hasNext()) {
            Map.Entry<Integer, Long> entry = rawIt.next();
            rawIt.remove();
            try {
                int kc = entry.getKey().intValue();
                KeyEvent up = new KeyEvent(
                        entry.getValue().longValue(),
                        now,
                        KeyEvent.ACTION_UP,
                        kc,
                        0,
                        0,
                        keyboardDeviceId,
                        0,
                        0,
                        InputDevice.SOURCE_KEYBOARD);
                inject(up);
            } catch (Exception ignored) {
            }
        }
        int[] btnBits = new int[] {
            MotionEvent.BUTTON_PRIMARY,
            MotionEvent.BUTTON_SECONDARY,
            MotionEvent.BUTTON_TERTIARY
        };
        for (int i = 0; i < btnBits.length; i++) {
            if ((mouseButtonState & btnBits[i]) != 0) {
                try {
                    sendMouseButton(btnBits[i], 0, lastMouseX, lastMouseY);
                } catch (Exception ignored) {
                }
            }
        }
        mouseButtonState = 0;
        touchReset();
        lastCursorX = Integer.MIN_VALUE;
        lastCursorY = Integer.MIN_VALUE;
        sendCursorUdp("H");
    }

    public static void main(String[] args) throws Exception {
        String sourceMode = detectGamepadDevice(args);
        String mouseMode = detectMouseDevice();
        String kbMode = detectKeyboardDevice();

        try {
            cursorAddr = InetAddress.getByName("127.0.0.1");
            cursorSocket = new DatagramSocket();
        } catch (Exception ignored) {
        }

        Class<?> imClass = Class.forName("android.hardware.input.InputManager");
        Method getInstance = imClass.getMethod("getInstance");
        inputManager = getInstance.invoke(null);
        injectMethod = imClass.getMethod("injectInputEvent", InputEvent.class, int.class);
        try {
            setActionButtonMethod = MotionEvent.class.getMethod("setActionButton", int.class);
        } catch (Exception ignored) {
            setActionButtonMethod = null;
        }
        stickDownTime = SystemClock.uptimeMillis();
        mouseDownTime = stickDownTime;
        mousePressDownTime = stickDownTime;

        System.out.println("READY deviceId=" + gamepadDeviceId
                + " source=" + sourceMode
                + " mouseId=" + mouseDeviceId
                + " mouseSource=" + mouseMode
                + " kbId=" + keyboardDeviceId
                + " kbSource=" + kbMode
                + " touch=MULTI10 mouse=NATIVE+OVERLAY mode=ASYNC v=8");
        System.out.flush();

        BufferedReader reader = new BufferedReader(new InputStreamReader(System.in, "UTF-8"));
        String line;
        while ((line = reader.readLine()) != null) {
            line = line.trim();
            if (line.length() == 0) {
                continue;
            }
            String[] parts = line.split("\\s+");
            String op = parts[0];
            try {
                if ("A".equals(op) && parts.length == 9) {
                    float lx = Float.parseFloat(parts[1]);
                    float ly = Float.parseFloat(parts[2]);
                    float rx = Float.parseFloat(parts[3]);
                    float ry = Float.parseFloat(parts[4]);
                    float lt = Float.parseFloat(parts[5]);
                    float rt = Float.parseFloat(parts[6]);
                    float hx = Float.parseFloat(parts[7]);
                    float hy = Float.parseFloat(parts[8]);
                    sendAxes(lx, ly, rx, ry, lt, rt, hx, hy);
                } else if ("MH".equals(op) && parts.length == 3) {
                    float x = Float.parseFloat(parts[1]);
                    float y = Float.parseFloat(parts[2]);
                    sendMouseHover(x, y);
                } else if ("MM".equals(op) && (parts.length == 3 || parts.length == 4)) {
                    float x = Float.parseFloat(parts[1]);
                    float y = Float.parseFloat(parts[2]);
                    boolean showUdp = (parts.length == 4) && "1".equals(parts[3]);
                    sendMouseMove(x, y, showUdp);
                } else if ("MB".equals(op) && parts.length == 5) {
                    int btnBit = Integer.parseInt(parts[1]);
                    int state = Integer.parseInt(parts[2]);
                    float x = Float.parseFloat(parts[3]);
                    float y = Float.parseFloat(parts[4]);
                    if ((state == 0 || state == 1) && btnBit > 0) {
                        sendMouseButton(btnBit, state, x, y);
                    }
                } else if ("MS".equals(op) && parts.length == 5) {
                    float vscroll = Float.parseFloat(parts[1]);
                    float hscroll = Float.parseFloat(parts[2]);
                    float x = Float.parseFloat(parts[3]);
                    float y = Float.parseFloat(parts[4]);
                    sendMouseScroll(vscroll, hscroll, x, y);
                } else if ("RK".equals(op) && (parts.length == 4 || parts.length == 5)) {
                    int keyCode = Integer.parseInt(parts[1]);
                    int state = Integer.parseInt(parts[2]);
                    int metaState = Integer.parseInt(parts[3]);
                    int repeat = (parts.length == 5) ? Integer.parseInt(parts[4]) : 0;
                    if ((state == 0 || state == 1) && keyCode > 0) {
                        sendRawKey(keyCode, state, metaState, repeat);
                    }
                } else if ("MOFF".equals(op)) {
                    lastCursorX = Integer.MIN_VALUE;
                    lastCursorY = Integer.MIN_VALUE;
                    sendCursorUdp("H");
                } else if ("K".equals(op) && parts.length == 3) {
                    int keyCode = Integer.parseInt(parts[1]);
                    int state = Integer.parseInt(parts[2]);
                    if (state == 0 || state == 1) {
                        sendKey(keyCode, state);
                    }
                } else if ("TD".equals(op) && parts.length == 4) {
                    int id = Integer.parseInt(parts[1]);
                    float x = Float.parseFloat(parts[2]);
                    float y = Float.parseFloat(parts[3]);
                    touchDown(id, x, y);
                } else if ("TM".equals(op) && parts.length == 4) {
                    int id = Integer.parseInt(parts[1]);
                    float x = Float.parseFloat(parts[2]);
                    float y = Float.parseFloat(parts[3]);
                    touchMove(id, x, y);
                } else if ("TU".equals(op) && parts.length == 2) {
                    int id = Integer.parseInt(parts[1]);
                    touchUp(id);
                } else if ("TR".equals(op)) {
                    touchReset();
                } else if ("R".equals(op)) {
                    resetAll();
                } else if ("Q".equals(op)) {
                    break;
                }
            } catch (Exception e) {
                System.err.println("ERR line=[" + line + "]: " + e.getMessage());
                System.err.flush();
            }
        }

        resetAll();
        if (cursorSocket != null) {
            cursorSocket.close();
            cursorSocket = null;
        }
        System.out.println("BYE");
        System.out.flush();
    }
}
