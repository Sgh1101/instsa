package app.instsave;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.net.Uri;

import java.util.Arrays;

/** 알림 종류(채널)와 결과 알림. 직접 저장(SaveService)과 자동 저장(WatchJobService)이 같이 씁니다. */
final class Notifications {
    static final String CH_PROGRESS = "saving";
    static final String CH_DONE = "done";
    /** 자동 저장은 자는 동안에도 끝나므로 소리 없이 알리고, 사용자가 할 일이 생겼을 때만 소리를 냅니다. */
    static final String CH_AUTO = "auto";
    static final String CH_AUTO_STOPPED = "auto_stopped";

    /** 자동 저장 알림은 번호가 하나씩이라, 새 알림이 쌓이지 않고 앞의 것을 대신합니다. */
    static final int ID_AUTO = 2;
    static final int ID_AUTO_STOPPED = 3;

    private Notifications() {}

    static NotificationManager manager(Context context) {
        NotificationManager nm = context.getSystemService(NotificationManager.class);
        nm.createNotificationChannels(Arrays.asList(
                new NotificationChannel(CH_PROGRESS, "저장 중", NotificationManager.IMPORTANCE_LOW),
                new NotificationChannel(CH_DONE, "저장 완료", NotificationManager.IMPORTANCE_DEFAULT),
                new NotificationChannel(CH_AUTO, "자동 저장", NotificationManager.IMPORTANCE_LOW),
                new NotificationChannel(CH_AUTO_STOPPED, "자동 저장 멈춤", NotificationManager.IMPORTANCE_DEFAULT)));
        return nm;
    }

    /** 결과 알림. uri가 있으면 누를 때 그 사진/영상을, 없으면 앱을 엽니다. */
    static void show(Context context, String channel, int id, String title, String message, boolean ok, Uri uri, String mime) {
        PendingIntent target = openApp(context);
        if (ok && uri != null && mime != null) {
            Intent view = new Intent(Intent.ACTION_VIEW)
                    .setDataAndType(uri, mime)
                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
            target = PendingIntent.getActivity(context, id, view, PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        }
        Notification n = new Notification.Builder(context, channel)
                .setSmallIcon(ok ? android.R.drawable.stat_sys_download_done : android.R.drawable.stat_notify_error)
                .setContentTitle(title)
                .setContentText(message)
                .setStyle(new Notification.BigTextStyle().bigText(message))
                .setAutoCancel(true)
                .setContentIntent(target)
                .build();
        manager(context).notify(id, n);
    }

    static PendingIntent openApp(Context context) {
        Intent open = new Intent(context, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_NEW_TASK);
        return PendingIntent.getActivity(context, 0, open, PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
    }

    /** 앱을 열면 같은 내용이 화면에 보이므로 자동 저장 알림을 치웁니다. */
    static void clearAuto(Context context) {
        NotificationManager nm = context.getSystemService(NotificationManager.class);
        nm.cancel(ID_AUTO);
        nm.cancel(ID_AUTO_STOPPED);
    }
}
