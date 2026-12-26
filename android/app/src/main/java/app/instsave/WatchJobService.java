package app.instsave;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.net.ConnectivityManager;
import android.net.NetworkCapabilities;
import android.net.Uri;
import android.os.Build;
import android.os.SystemClock;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Random;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * 자동 저장: 정해 둔 간격(처음에는 6시간)마다 안드로이드가 깨우면, 정해 둔 계정의 새 게시물을 확인해 갤러리에 저장합니다.
 * 무엇을 받을지와 언제 멈출지는 watch.py가 정하고, 여기서는 순서대로 간격을 두고 실행만 합니다.
 *
 * 안드로이드 12부터는 화면이 꺼진 상태에서 포그라운드 서비스(SaveService)를 시작할 수 없어서, 이 작업 안에서 바로 저장합니다.
 * 한 번에 쓸 수 있는 시간이 약 10분이라 다 못 받으면 여기서 끊고, 남은 게시물은 다음 확인 때 이어서 받습니다.
 */
public class WatchJobService extends JobService {
    private static final int JOB_PERIODIC = 1;
    private static final int JOB_NOW = 2;
    private static final long HOUR_MS = 60 * 60 * 1000L;

    private static final long MAX_RUN_MS = 8 * 60 * 1000L;
    private static final int MAX_POSTS = 20;
    // 사람이 넘겨 보는 속도로: 계정 사이 8~20초, 게시물 사이 4~9초
    private static final int ACCOUNT_GAP_MS = 8000;
    private static final int ACCOUNT_JITTER_MS = 12000;
    private static final int POST_GAP_MS = 4000;
    private static final int POST_JITTER_MS = 5000;

    /** 상태가 바뀔 때마다 화면(MainActivity)을 새로 고치는 통로. 화면이 없으면 null. */
    static volatile Runnable onChange;

    private static final AtomicBoolean BUSY = new AtomicBoolean();

    private final Random random = new Random();
    private volatile CountDownLatch stop;

    // ---- 예약 --------------------------------------------------------------------

    /** 설정에 맞게 주기 작업을 걸거나 지웁니다. 설정을 바꿀 때와 앱을 열 때 부릅니다. */
    static void schedule(Context context) {
        try {
            JobScheduler scheduler = context.getSystemService(JobScheduler.class);
            JSONObject plan = new JSONObject(call(context, "plan"));
            if (!plan.getBoolean("active")) {
                scheduler.cancel(JOB_PERIODIC);
                return;
            }
            boolean wifi = plan.getBoolean("wifi");
            long period = plan.getInt("hours") * HOUR_MS;
            JobInfo current = scheduler.getPendingJob(JOB_PERIODIC);
            if (current != null && current.getIntervalMillis() == period && current.getRequiredNetwork() != null
                    && current.getRequiredNetwork().hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED) == wifi) {
                return; // 다시 걸면 간격을 처음부터 세므로, 바뀐 것이 없으면 그대로 둡니다
            }
            // 간격의 마지막 1/3 안에서 안드로이드가 폰이 깨어 있을 때를 골라 실행합니다.
            scheduler.schedule(job(context, JOB_PERIODIC, wifi).setPeriodic(period, period / 3).setPersisted(true).build());
        } catch (Exception e) {
            PyHost.api(context).callAttr("log_error", "자동 저장", "", "확인을 예약하지 못했어요", e.toString());
        }
    }

    /** '지금 확인'. 시작했으면 빈 문자열을, 지금 할 수 없으면 그 이유를 돌려줍니다. */
    static String checkNow(Context context) {
        try {
            JSONObject wait = new JSONObject(call(context, "wait_reason"));
            if (!wait.getString("reason").isEmpty()) {
                return wait.getString("reason");
            }
            boolean wifi = wait.getBoolean("wifi");
            ConnectivityManager network = context.getSystemService(ConnectivityManager.class);
            if (network.getActiveNetwork() == null) {
                return "인터넷에 연결되어 있지 않아요.";
            }
            if (wifi && network.isActiveNetworkMetered()) {
                return "지금은 와이파이가 아니에요. 와이파이에 연결하거나 ‘와이파이에서만 받기’를 꺼 주세요.";
            }
            JobScheduler scheduler = context.getSystemService(JobScheduler.class);
            JobInfo.Builder job = job(context, JOB_NOW, wifi);
            if (Build.VERSION.SDK_INT >= 31) {
                if (scheduler.schedule(job.setExpedited(true).build()) == JobScheduler.RESULT_SUCCESS) {
                    return "";
                }
                job.setExpedited(false); // 급한 작업의 하루 몫을 다 썼으면 보통 작업으로
            }
            if (scheduler.schedule(job.build()) == JobScheduler.RESULT_SUCCESS) {
                return "";
            }
        } catch (Exception e) {
            PyHost.api(context).callAttr("log_error", "자동 저장", "", "지금 확인을 시작하지 못했어요", e.toString());
        }
        return "확인을 시작하지 못했어요. 잠시 뒤에 다시 눌러 주세요.";
    }

    private static JobInfo.Builder job(Context context, int id, boolean wifi) {
        return new JobInfo.Builder(id, new ComponentName(context, WatchJobService.class))
                .setRequiredNetworkType(wifi ? JobInfo.NETWORK_TYPE_UNMETERED : JobInfo.NETWORK_TYPE_ANY);
    }

    /** watch.py의 함수를 부릅니다. 결과는 JSON 문자열입니다. */
    static String call(Context context, String name, Object... args) {
        Object[] all = new Object[args.length + 1];
        all[0] = name;
        System.arraycopy(args, 0, all, 1, args.length);
        return PyHost.api(context).callAttr("watch_call", all).toString();
    }

    // ---- 실행 --------------------------------------------------------------------

    @Override
    public boolean onStartJob(JobParameters params) {
        if (!BUSY.compareAndSet(false, true)) {
            return false; // 이미 확인하는 중(주기 확인과 '지금 확인'이 겹침)
        }
        CountDownLatch stop = new CountDownLatch(1);
        this.stop = stop;
        new Thread(() -> {
            try {
                run(getApplicationContext(), stop);
            } finally {
                BUSY.set(false);
                changed();
                jobFinished(params, false);
            }
        }, "watch").start();
        return true;
    }

    /** 안드로이드가 중단을 요청함(와이파이 끊김, 시간 초과 등). 받던 게시물까지만 마치고 끝냅니다. 남은 것은 기록되어 있습니다. */
    @Override
    public boolean onStopJob(JobParameters params) {
        CountDownLatch stop = this.stop;
        if (stop != null) {
            stop.countDown();
        }
        return false;
    }

    private void run(Context context, CountDownLatch stop) {
        Map<String, Integer> saved = new LinkedHashMap<>(); // 계정 → 이번에 저장한 게시물 수
        Map<String, Integer> gaveUp = new LinkedHashMap<>(); // 계정 → 여러 번 실패해 포기한 게시물 수
        Uri lastUri = null;
        String lastMime = null;
        String stopped = "";
        try {
            long deadline = SystemClock.elapsedRealtime() + MAX_RUN_MS;
            int posts = 0;
            JSONArray names = new JSONArray(call(context, "begin"));
            changed();
            boolean instagramStopped = false; // 인스타그램이 막혀도 유튜브 채널은 계속 확인합니다
            accounts:
            for (int i = 0; i < names.length(); i++) {
                String name = names.getString(i);
                boolean channel = name.startsWith("yt:");
                if (instagramStopped && !channel) {
                    continue;
                }
                if (i > 0 && rest(stop, ACCOUNT_GAP_MS, ACCOUNT_JITTER_MS)) {
                    break;
                }
                JSONObject found = new JSONObject(call(context, "check", name));
                changed();
                if (found.optBoolean("stop")) {
                    instagramStopped = true;
                    continue;
                }
                JSONArray codes = found.getJSONArray("posts");
                for (int k = 0; k < codes.length(); k++) {
                    if (++posts > MAX_POSTS || SystemClock.elapsedRealtime() > deadline || rest(stop, POST_GAP_MS, POST_JITTER_MS)) {
                        break accounts;
                    }
                    String code = codes.getString(k);
                    JSONObject target = new JSONObject(call(context, "target", name, code));
                    if (target.length() == 0) {
                        break; // 받는 사이에 계정을 끄거나 뺐음
                    }
                    Saver.Result r = Saver.save(context, target.getString("url"), 0, true,
                            new Saver.Target(target.getString("folder"), target.getString("album"), !target.getBoolean("photos"),
                                    channel ? target.getInt("height") : 0));
                    JSONObject next = new JSONObject(call(context, "saved", name, code, r.ok, r.status));
                    if (r.ok && !r.skipped) {
                        saved.merge(name, 1, Integer::sum);
                        lastUri = r.lastUri;
                        lastMime = r.lastMime;
                    }
                    if (next.optBoolean("gave_up")) {
                        gaveUp.merge(name, 1, Integer::sum);
                    }
                    changed();
                    if (next.optBoolean("stop")) {
                        instagramStopped = true;
                        break;
                    }
                    if (next.optBoolean("skip")) {
                        break;
                    }
                }
            }
        } catch (Exception e) {
            PyHost.api(context).callAttr("log_error", "자동 저장", "", "확인하다가 오류가 났어요", e.toString());
        } finally {
            try {
                stopped = new JSONObject(call(context, "end")).optString("reason");
            } catch (JSONException ignored) {
                // end()는 항상 올바른 JSON을 돌려줍니다
            }
        }
        if (!SaveService.appVisible) { // 앱을 보고 있으면 화면에 바로 나타나므로 알리지 않습니다
            report(context, saved, gaveUp, lastUri, lastMime, stopped);
        }
    }

    /** 다음 요청까지 쉽니다. 쉬는 동안 중단 요청이 오면 바로 true. */
    private boolean rest(CountDownLatch stop, int min, int jitter) {
        try {
            return stop.await(min + random.nextInt(jitter), TimeUnit.MILLISECONDS);
        } catch (InterruptedException e) {
            return true;
        }
    }

    private static void changed() {
        Runnable r = onChange;
        if (r != null) {
            r.run();
        }
    }

    /** 확인 한 번에 알림은 많아야 두 개: 결과 요약 하나, 멈췄으면 그 이유 하나. 새 게시물이 없으면 알리지 않습니다. */
    private static void report(Context context, Map<String, Integer> saved, Map<String, Integer> gaveUp, Uri lastUri,
                               String lastMime, String stopped) {
        int total = sum(saved);
        if (total > 0 || !gaveUp.isEmpty()) {
            String title = total > 0 ? "새 게시물 " + total + "개를 저장했어요" : "새 게시물을 받지 못했어요";
            String message = perAccount(saved);
            if (!gaveUp.isEmpty()) {
                message += (message.isEmpty() ? "" : "\n") + "여러 번 시도해도 받지 못함: " + perAccount(gaveUp);
            }
            // 하나면 그 파일을, 여러 개면 '최근 저장'이 있는 앱을 엽니다.
            Notifications.show(context, Notifications.CH_AUTO, Notifications.ID_AUTO, title, message, total > 0,
                    total == 1 ? lastUri : null, lastMime);
        }
        if (!stopped.isEmpty()) {
            Notifications.show(context, Notifications.CH_AUTO_STOPPED, Notifications.ID_AUTO_STOPPED, "자동 저장을 멈췄어요",
                    stopped + " 앱에서 확인해 주세요.", false, null, null);
        }
    }

    private static int sum(Map<String, Integer> counts) {
        int n = 0;
        for (int v : counts.values()) {
            n += v;
        }
        return n;
    }

    private static String perAccount(Map<String, Integer> counts) {
        StringBuilder sb = new StringBuilder();
        for (Map.Entry<String, Integer> e : counts.entrySet()) {
            sb.append(sb.length() > 0 ? ", " : "").append('@')
                    .append(e.getKey().substring(Math.max(e.getKey().lastIndexOf(':'), e.getKey().lastIndexOf('/')) + 1)).append(' ').append(e.getValue()).append("개");
        }
        return sb.toString();
    }
}
