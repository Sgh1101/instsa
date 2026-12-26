package app.instsave;

import android.app.Notification;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.net.ConnectivityManager;
import android.net.Uri;
import android.os.IBinder;
import android.os.PowerManager;
import android.os.SystemClock;

import org.json.JSONException;
import org.json.JSONObject;

import java.util.Map;
import java.util.Random;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * 저장을 앱 화면과 별개로 돌리는 포그라운드 서비스. 알림에 "저장 중…"이 떠 있는 동안에는
 * 사용자가 앱을 나가거나 화면을 꺼도 안드로이드가 프로세스를 끊지 않습니다.
 *
 * 요청은 한 번에 하나씩 순서대로 처리합니다. 여러 링크를 한꺼번에 저장하는 "묶음"은
 *  - 게시물 사이에 3~6초 간격을 두고(인스타그램 요청 제한을 덜 건드리려고),
 *  - 요청 제한(429)이나 로그인 필요(401)가 나오면 남은 항목을 중단하고(계속하면 계정만 더 막힘),
 *  - 이미 받은 게시물은 인스타그램에 요청하지 않고 건너뛰며,
 *  - 끝나면 알림 한 번으로 요약합니다.
 *
 * "여러 개 받기"는 줄을 파이썬(bulk.py)이 파일에 적어 두고, 여기서는 하나씩 꺼내 받습니다. 하나 받을 때마다
 * 차례를 다시 서기 때문에, 수백 개를 받는 중에도 낱개 저장이 그 사이에 끼어들 수 있습니다.
 */
public class SaveService extends Service {
    /** 화면이 떠 있을 때 결과를 화면(JS)으로 돌려주는 통로. 화면이 없으면 null. */
    interface Listener {
        void onResult(int id, boolean ok, String message, String detail);

        void onBatch(int batch, int done, int total, int saved, int skipped, int failed, boolean stopped,
                     boolean finished, String message);
    }

    static volatile Listener listener;
    /** 인앱 브라우저(BrowseActivity)가 자기가 시작한 저장의 결과를 받는 자리. 메인 화면의 listener와 따로 둡니다. */
    static volatile Listener browseListener;
    /** 여러 개 받기의 상황이 바뀔 때마다 화면에 알리는 통로. 화면이 없으면 null. */
    static volatile Runnable onBulk;
    /** 앱이 화면에 보이는 중인가. 보이면 결과를 화면에 알리므로 완료 알림은 생략합니다. */
    static volatile boolean appVisible;

    /** 묶음 하나의 진행 상황. */
    private static final class Batch {
        final int total;
        int done;
        int saved;
        int skipped;
        int failed;
        boolean stopped;        // 요청 제한/로그인 필요로 중단됨
        boolean lastWasNetwork; // 직전 항목이 인스타그램에 요청했는가(했으면 다음 항목 전에 간격을 둠)
        Uri lastUri;
        String lastMime;
        String firstError;      // 처음 실패한 항목의 원인(요약에 붙여 줌)

        Batch(int total) {
            this.total = total;
        }
    }

    private static final Map<Integer, Batch> BATCHES = new ConcurrentHashMap<>();
    private static final AtomicInteger NEXT_BATCH = new AtomicInteger(1);

    private static final String ACTION_BULK = "bulk";
    private static final String ACTION_BULK_PAUSE = "bulk_pause";
    private static final int FGS_ID = 1;
    private static final long WAKE_LOCK_MS = 10 * 60 * 1000L;
    private static final int GAP_MIN_MS = 3000;
    private static final int GAP_JITTER_MS = 3000;
    private static final int BULK_DONE_ID = 4;
    private static final long BULK_WAKE_MS = 60 * 60 * 1000L;

    private final AtomicInteger pending = new AtomicInteger();
    private final AtomicInteger sessionTotal = new AtomicInteger();
    private final AtomicInteger sessionDone = new AtomicInteger();
    private final Random random = new Random();
    private ScheduledExecutorService worker;
    private PowerManager.WakeLock bulkWake;
    private boolean bulkRunning;    // 여러 개 받기가 도는 중(아래 두 값과 함께 this로 잠금)
    private boolean bulkAsked;      // 도는 중에 줄이 늘었거나 다시 시작을 눌렀음
    private long bulkWaitUntil;     // 다음 것을 받을 시각(worker에서만 씀)
    private volatile JSONObject bulkStatus;
    private NotificationManager nm;

    /** 낱개 저장. 앱이 화면에 있을 때 불러야 합니다(안드로이드 12+는 백그라운드에서 포그라운드 서비스를 시작할 수 없음). */
    static void enqueue(Context context, int id, String url, int index) {
        send(context, id, url, index, 0, false);
    }

    /** 묶음 저장을 등록하고 번호를 돌려줍니다. 이어서 항목마다 enqueueInBatch를 부르세요. */
    static int registerBatch(int total) {
        int batch = NEXT_BATCH.getAndIncrement();
        BATCHES.put(batch, new Batch(total));
        return batch;
    }

    static void enqueueInBatch(Context context, int batch, String url, boolean skipSaved) {
        send(context, 0, url, 0, batch, skipSaved);
    }

    private static void send(Context context, int id, String url, int index, int batch, boolean skipSaved) {
        Intent i = new Intent(context, SaveService.class)
                .putExtra("id", id)
                .putExtra("url", url)
                .putExtra("index", index)
                .putExtra("batch", batch)
                .putExtra("skipSaved", skipSaved);
        context.startForegroundService(i);
    }

    /** 여러 개 받기를 시작하거나 이어 갑니다. 이미 도는 중이면 늘어난 줄까지 계속 받습니다. */
    static void startBulk(Context context) {
        context.startForegroundService(new Intent(context, SaveService.class).setAction(ACTION_BULK));
    }

    @Override
    public void onCreate() {
        super.onCreate();
        worker = Executors.newSingleThreadScheduledExecutor();
        nm = Notifications.manager(this);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent == null) {
            // 시스템이 서비스를 다시 만든 경우: 할 일이 없으니 포그라운드 약속(5초 안에 startForeground)만 지키고 끝냅니다.
            startForeground(FGS_ID, progressNotification(), ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
            stopForeground(STOP_FOREGROUND_REMOVE);
            stopSelf();
            return START_NOT_STICKY;
        }
        if (ACTION_BULK_PAUSE.equals(intent.getAction())) { // 알림의 '멈추기'. 받던 것까지는 마저 받습니다
            startForeground(FGS_ID, progressNotification(), ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
            pending.incrementAndGet();
            new Thread(() -> {
                try {
                    bulk("action", "pause", "{}");
                    tellScreen();
                } finally {
                    leave();
                }
            }).start();
            return START_NOT_STICKY;
        }
        if (ACTION_BULK.equals(intent.getAction())) {
            startForeground(FGS_ID, progressNotification(), ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
            synchronized (this) {
                bulkAsked = true;
                if (!bulkRunning) {
                    bulkRunning = true;
                    pending.incrementAndGet();
                    worker.submit(this::bulkStep);
                }
            }
            return START_NOT_STICKY;
        }
        final int id = intent.getIntExtra("id", 0);
        final String url = intent.getStringExtra("url");
        final int index = intent.getIntExtra("index", 0);
        final int batch = intent.getIntExtra("batch", 0);
        final boolean skipSaved = intent.getBooleanExtra("skipSaved", false);

        pending.incrementAndGet();
        sessionTotal.incrementAndGet();
        // 서비스를 시작한 뒤 5초 안에 불러야 합니다. 안드로이드 14+는 유형(dataSync) 지정이 필수입니다.
        startForeground(FGS_ID, progressNotification(), ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
        worker.submit(() -> run(id, url, index, batch, skipSaved));
        return START_NOT_STICKY;
    }

    private void run(int id, String url, int index, int batch, boolean skipSaved) {
        PowerManager.WakeLock wakeLock = getSystemService(PowerManager.class)
                .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "instasave:save");
        wakeLock.acquire(WAKE_LOCK_MS); // 화면이 꺼져도 CPU가 잠들지 않게(시간 제한 있음)
        Saver.Result r;
        try {
            r = execute(url, index, batch, skipSaved);
        } catch (Throwable t) {
            r = Saver.Result.failed("저장하지 못했어요: " + t.getMessage(), 0, t.toString());
        } finally {
            if (wakeLock.isHeld()) {
                wakeLock.release();
            }
        }

        if (batch != 0) {
            finishBatchItem(batch, r);
        } else {
            Listener l = listener;
            if (l != null) {
                l.onResult(id, r.ok, r.message, r.detail);
            }
            if (!appVisible) {
                Notifications.show(this, Notifications.CH_DONE, 100 + id, r.ok ? "저장 완료" : "저장 실패", r.message, r.ok,
                        r.lastUri, r.lastMime);
            }
        }

        sessionDone.incrementAndGet();
        leave();
    }

    /** 할 일이 하나 끝났습니다. 남은 것이 없으면 서비스를 닫습니다. */
    private void leave() {
        if (pending.decrementAndGet() == 0) {
            stopForeground(STOP_FOREGROUND_REMOVE);
            sessionTotal.set(0);
            sessionDone.set(0);
            stopSelf();
        } else {
            nm.notify(FGS_ID, progressNotification());
        }
    }

    // ---- 여러 개 받기 --------------------------------------------------------------

    /** 줄에서 하나를 꺼내 받고, 쉬었다가 다시 차례를 섭니다. */
    private void bulkStep() {
        if (bulkWake == null) {
            bulkWake = getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "instasave:bulk");
            bulkWake.setReferenceCounted(false);
        }
        bulkWake.acquire(BULK_WAKE_MS); // 쉬는 동안에도 잠들지 않게. 하나 받을 때마다 시간을 새로 잡습니다
        long left = bulkWaitUntil - SystemClock.elapsedRealtime();
        if (left > 0 && "run".equals(bulk("status").optString("state"))) { // 쉬는 중에 멈추면 바로 알아채게 나눠서 쉽니다
            worker.schedule(this::bulkStep, Math.min(left, 2000), TimeUnit.MILLISECONDS);
            return;
        }
        synchronized (this) {
            bulkAsked = false;
        }
        boolean more = false;
        long wait = 0;
        try {
            JSONObject item = bulk("next_item", network());
            if (item.length() > 0) {
                bulkChanged();
                Saver.Target target = new Saver.Target(item.getString("folder"), item.getString("album"),
                        !item.getBoolean("photos"), item.getInt("height"));
                Saver.Result r = Saver.save(this, item.getString("url"), 0, !item.getBoolean("again"), target);
                JSONObject next = bulk("finished", item.getString("code"), r.ok, r.skipped, r.message, r.status);
                more = next.getBoolean("more");
                wait = next.getLong("wait");
            }
        } catch (Throwable t) { // 여기까지 온 오류는 되풀이될 수 있어 멈추고 알립니다
            more = false;
            try {
                bulk("action", "pause", new JSONObject().put("why", "예상치 못한 오류가 났어요: " + t.getMessage()).toString());
            } catch (Throwable ignored) {
                // 기록도 못 하면 다음에 앱을 열 때 이어집니다
            }
        }
        synchronized (this) {
            more |= bulkAsked;
            bulkRunning = more;
        }
        bulkChanged();
        if (more) {
            bulkWaitUntil = SystemClock.elapsedRealtime() + wait;
            worker.submit(this::bulkStep);
            return;
        }
        bulkWake.release();
        JSONObject s = bulkStatus;
        if (s != null && !appVisible) {
            boolean done = "done".equals(s.optString("state"));
            String why = s.optString("why");
            if (done || !why.isEmpty()) { // 직접 멈춘 것이면 알리지 않습니다
                Notifications.show(this, Notifications.CH_DONE, BULK_DONE_ID, done ? "다 받았어요" : "받기를 멈췄어요",
                        done ? s.optString("text") : why + " " + s.optInt("left") + "개가 남았어요.", done, null, null);
            }
        }
        bulkStatus = null;
        leave();
    }

    private JSONObject bulk(String name, Object... args) {
        Object[] all = new Object[args.length + 1];
        all[0] = name;
        System.arraycopy(args, 0, all, 1, args.length);
        try {
            return new JSONObject(PyHost.api(this).callAttr("bulk_call", all).toString());
        } catch (JSONException e) {
            throw new IllegalStateException(e);
        }
    }

    private void bulkChanged() {
        bulkStatus = bulk("status");
        nm.notify(FGS_ID, progressNotification());
        tellScreen();
    }

    private static void tellScreen() {
        Runnable r = onBulk;
        if (r != null) {
            r.run();
        }
    }

    private String network() {
        ConnectivityManager cm = getSystemService(ConnectivityManager.class);
        return cm.getActiveNetwork() == null ? "none" : cm.isActiveNetworkMetered() ? "metered" : "free";
    }

    private Saver.Result execute(String url, int index, int batch, boolean skipSaved) throws InterruptedException {
        Batch b = batch != 0 ? BATCHES.get(batch) : null;
        if (b == null) {
            return Saver.save(this, url, index, false);
        }
        boolean stopped;
        boolean needGap;
        synchronized (b) {
            stopped = b.stopped;
            needGap = b.lastWasNetwork;
        }
        if (stopped) {
            return Saver.Result.cancelled();
        }
        if (needGap) {
            Thread.sleep(GAP_MIN_MS + random.nextInt(GAP_JITTER_MS));
        }
        return Saver.save(this, url, index, skipSaved);
    }

    private void finishBatchItem(int batch, Saver.Result r) {
        Batch b = BATCHES.get(batch);
        if (b == null) {
            return;
        }
        boolean finished;
        int done;
        int saved;
        int skipped;
        int failed;
        boolean stopped;
        synchronized (b) {
            b.done++;
            if (r.skipped) {
                b.skipped++;
                b.lastWasNetwork = false; // 인스타그램에 요청하지 않았으니 간격이 필요 없음
            } else if (r.ok) {
                b.saved++;
                b.lastWasNetwork = true;
                b.lastUri = r.lastUri;
                b.lastMime = r.lastMime;
            } else if (r.cancelled) {
                b.failed++;
            } else {
                b.failed++;
                b.lastWasNetwork = true;
                if (b.firstError == null) {
                    b.firstError = r.message;
                }
                if (r.shouldStopBatch()) {
                    b.stopped = true; // 계속하면 계정만 더 막히므로 남은 항목은 실행하지 않음
                }
            }
            finished = b.done >= b.total;
            done = b.done;
            saved = b.saved;
            skipped = b.skipped;
            failed = b.failed;
            stopped = b.stopped;
        }
        String message = summary(saved, skipped, failed, stopped, b.firstError);
        Listener l = listener;
        if (l != null) {
            l.onBatch(batch, done, b.total, saved, skipped, failed, stopped, finished, message);
        }
        Listener bl = browseListener;
        if (bl != null) {
            bl.onBatch(batch, done, b.total, saved, skipped, failed, stopped, finished, message);
        }
        if (finished) {
            BATCHES.remove(batch);
            if (!appVisible) {
                Notifications.show(this, Notifications.CH_DONE, 5000 + batch, stopped ? "저장을 멈췄어요" : "저장 완료", message,
                        saved > 0, b.lastUri, b.lastMime);
            }
        }
    }

    private static String summary(int saved, int skipped, int failed, boolean stopped, String firstError) {
        StringBuilder sb = new StringBuilder();
        sb.append(saved).append("개 저장");
        if (skipped > 0) sb.append(", ").append(skipped).append("개는 이미 받아서 건너뜀");
        if (failed > 0) sb.append(", ").append(failed).append("개 실패");
        if (failed > 0 && firstError != null) sb.append(" (원인: ").append(firstError).append(")");
        if (stopped) {
            sb.append(". 요청이 제한되었거나 로그인이 필요해서 남은 항목은 멈췄어요. 잠시 뒤 다시 시도해 주세요.");
        }
        return sb.toString();
    }

    private Notification progressNotification() {
        JSONObject s = bulkStatus;
        if (s != null) {
            PendingIntent pause = PendingIntent.getService(this, 1, new Intent(this, SaveService.class).setAction(ACTION_BULK_PAUSE),
                    PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
            return new Notification.Builder(this, Notifications.CH_PROGRESS)
                    .setSmallIcon(android.R.drawable.stat_sys_download)
                    .setContentTitle("여러 개 받는 중 (" + s.optInt("done") + "/" + s.optInt("total") + ")")
                    .setContentText(s.optString("text"))
                    .setProgress(s.optInt("total"), s.optInt("done"), false)
                    .setOngoing(true)
                    .setOnlyAlertOnce(true)
                    .setContentIntent(Notifications.openApp(this))
                    .addAction(new Notification.Action.Builder(null, "멈추기", pause).build())
                    .build();
        }
        int total = Math.max(sessionTotal.get(), 1);
        String text = total > 1 ? "저장 중이에요… (" + sessionDone.get() + "/" + total + ")" : "저장 중이에요…";
        return new Notification.Builder(this, Notifications.CH_PROGRESS)
                .setSmallIcon(android.R.drawable.stat_sys_download)
                .setContentTitle("인스타 저장")
                .setContentText(text)
                .setProgress(total, Math.min(sessionDone.get(), total), total <= 1)
                .setOngoing(true)
                .setContentIntent(Notifications.openApp(this))
                .build();
    }

    @Override
    public void onDestroy() {
        worker.shutdown();
        if (bulkWake != null && bulkWake.isHeld()) {
            bulkWake.release();
        }
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
