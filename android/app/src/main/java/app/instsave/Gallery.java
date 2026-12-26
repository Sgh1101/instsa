package app.instsave;

import android.content.Context;
import android.database.Cursor;
import android.provider.MediaStore;

/** 이 앱이 갤러리에 넣은 파일의 목록. 어떤 글을 이미 받았는지 알아보는 데 씁니다. */
final class Gallery {
    private Gallery() {}

    /**
     * '번호 탭 파일 이름' 줄들. 저장소 권한이 없으면 안드로이드는 이 앱이 만든 파일만 보여 줍니다.
     * 다른 폴더로 옮긴 파일은 들어 있고, 지웠거나 휴지통에 넣은 파일은 빠집니다. 읽지 못하면 null.
     */
    static String rows(Context context) {
        String[] columns = {MediaStore.MediaColumns._ID, MediaStore.MediaColumns.DISPLAY_NAME};
        try (Cursor c = context.getContentResolver().query(
                MediaStore.Files.getContentUri(MediaStore.VOLUME_EXTERNAL), columns, null, null, null)) {
            if (c == null) {
                return null;
            }
            StringBuilder rows = new StringBuilder();
            while (c.moveToNext()) {
                rows.append(c.getLong(0)).append('\t').append(c.getString(1)).append('\n');
            }
            return rows.toString();
        } catch (RuntimeException e) {
            return null;
        }
    }

    /** 지금 갤러리에 있는 파일을 파이썬(bulk.py)에 알려 줍니다. */
    static void tellPython(Context context) {
        String rows = rows(context);
        if (rows != null) {
            PyHost.api(context).callAttr("bulk_call", "set_gallery", rows);
        }
    }
}
