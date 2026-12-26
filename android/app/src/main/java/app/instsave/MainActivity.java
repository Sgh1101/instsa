package app.instsave;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.os.PowerManager;
import android.provider.Settings;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.JsResult;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import com.chaquo.python.PyObject;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayInputStream;
import java.io.FileNotFoundException;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * 화면은 WebView(앱에 들어 있는 HTML)이고, 화면의 /api/* 요청은 서버 없이 앱 안의 파이썬이 처리합니다.
 * 공유 시트, 클립보드, 갤러리 저장, 인스타그램 로그인처럼 안드로이드가 해야 하는 일은 여기서 합니다.
 */
public class MainActivity extends Activity {
    /** 가상의 주소입니다. 네트워크로 나가지 않고 전부 이 앱이 응답합니다. */
    static final String HOST = "app.local";
    private static final int REQ_LOGIN = 1;
    private static final int REQ_BROWSE = 2;
    private static final int REQ_BATTERY = 3;
    /** 한 번에 쌓을 수 있는 링크 수. 너무 많이 한꺼번에 요청하면 인스타그램이 계정을 제한할 수 있습니다. */
    static final int MAX_BATCH = 30;

    private static final Pattern IG_LINK = Pattern.compile(
            "https?://(?:(?:www\\.|m\\.)?youtube\\.com/(?:watch\\?(?:\\S*&)?v=|shorts/|live/)|youtu\\.be/)[A-Za-z0-9_-]{11}(?:[?&/#][^\\s]*)?"
            + "|https?://(?:www\\.|m\\.)?instagram\\.com/(?:[A-Za-z0-9_.]+/)?(?:p|reels?|tv)/[A-Za-z0-9_-]+/?(?:\\?[^\\s]*)?",
            Pattern.CASE_INSENSITIVE);
    private static final Pattern PROFILE_LINK = Pattern.compile(
            "https?://(?:www\\.|m\\.)?instagram\\.com/[A-Za-z0-9_.]{1,30}/?(?:\\?\\S*)?(?=\\s|$)"
            + "|https?://(?:www\\.|m\\.)?youtube\\.com/(?:@|channel/|c/|user/)\\S+", Pattern.CASE_INSENSITIVE);

    private final ExecutorService pool = Executors.newFixedThreadPool(3);
    private WebView web;
    private PyObject api;
    private boolean pageReady;
    private String pendingLink;
    private String pendingSource;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        api = PyHost.api(this);
        // 첫 조회가 느리지 않도록 무거운 import를 미리 해 둡니다.
        pool.submit(() -> {
            try {
                api.callAttr("warmup");
            } catch (Exception ignored) {
                // 실패해도 첫 조회 때 다시 시도됩니다.
            }
            WatchJobService.schedule(this); // 강제 종료 등으로 예약이 지워졌으면 다시 겁니다
        });

        web = new WebView(this);
        setContentView(web);
        // 서비스가 저장을 끝내면 화면(JS)에 알려 토스트를 띄웁니다. 화면이 없으면 서비스가 알림으로 알립니다.
        SaveService.listener = new SaveService.Listener() {
            @Override
            public void onResult(int id, boolean ok, String message, String detail) {
                if (!isDestroyed()) {
                    saved(id, ok, message, detail);
                }
            }

            @Override
            public void onBatch(int batch, int done, int total, int saved, int skipped, int failed, boolean stopped,
                                boolean finished, String message) {
                if (!isDestroyed()) {
                    js("window.__batch && window.__batch(" + batch + "," + done + "," + total + "," + saved + "," + skipped + ","
                            + failed + "," + stopped + "," + finished + "," + JSONObject.quote(message) + ")");
                }
            }
        };
        WatchJobService.onChange = () -> {
            if (!isDestroyed()) {
                js("window.__watchChanged && window.__watchChanged()");
            }
        };
        SaveService.onBulk = () -> {
            if (!isDestroyed()) {
                js("window.__bulkChanged && window.__bulkChanged()");
            }
        };
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        web.addJavascriptInterface(new Bridge(), "AndroidBridge");
        web.setWebViewClient(new Client());
        // WebChromeClient가 없으면 화면의 confirm()이 항상 "취소"가 되어 '로그인 해제' 같은 버튼이 동작하지 않습니다.
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onJsConfirm(WebView view, String url, String message, JsResult result) {
                new AlertDialog.Builder(MainActivity.this)
                        .setMessage(message)
                        .setPositiveButton("확인", (d, w) -> result.confirm())
                        .setNegativeButton("취소", (d, w) -> result.cancel())
                        .setOnCancelListener(d -> result.cancel())
                        .show();
                return true;
            }
        });
        web.loadUrl("https://" + HOST + "/");

        handleIntent(getIntent());
    }

    // ---- 화면 요청 처리 ------------------------------------------------------

    private class Client extends WebViewClient {
        @Override
        public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
            Uri u = request.getUrl();
            if (!HOST.equals(u.getHost())) {
                return text(403, "blocked"); // 이 화면은 바깥 주소로 나갈 일이 없습니다
            }
            String path = u.getPath() == null ? "/" : u.getPath();
            if (path.startsWith("/api/")) {
                return apiResponse(request.getMethod(), path, u.getEncodedQuery());
            }
            return asset(path);
        }

        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            return !HOST.equals(request.getUrl().getHost());
        }

        @Override
        public void onPageStarted(WebView view, String url, android.graphics.Bitmap favicon) {
            pageReady = false;
        }

        @Override
        public void onPageFinished(WebView view, String url) {
            pageReady = true;
            String link = pendingLink;
            String source = pendingSource;
            pendingLink = null;
            pendingSource = null;
            if (link != null) {
                deliver(link, source);
            }
        }
    }

    private WebResourceResponse apiResponse(String method, String path, String query) {
        try {
            if (path.startsWith("/api/bulk/")) {
                Gallery.tellPython(this); // 받은 것과 지운 것을 가려낼 수 있게
            }
            List<PyObject> r = api.callAttr("handle", method, path, query == null ? "" : query).asList();
            return response(r.get(0).toInt(), r.get(1).toString(), r.get(2).toJava(byte[].class));
        } catch (Exception e) {
            return text(500, "{\"error\":\"앱 내부 오류가 났어요.\"}");
        }
    }

    private WebResourceResponse asset(String path) {
        if (path.contains("..")) {
            return text(404, "not found");
        }
        String name = path.equals("/") ? "web/static/index.html" : "web" + path;
        try {
            InputStream in = getAssets().open(name);
            return new WebResourceResponse(mimeFor(name), isText(mimeFor(name)) ? "utf-8" : null, 200, "OK", noStore(), in);
        } catch (FileNotFoundException e) {
            return text(404, "not found");
        } catch (IOException e) {
            return text(500, "error");
        }
    }

    private static Map<String, String> noStore() {
        Map<String, String> h = new HashMap<>();
        h.put("Cache-Control", "no-store");
        return h;
    }

    private static WebResourceResponse response(int status, String contentType, byte[] body) {
        String mime = contentType.split(";")[0].trim();
        return new WebResourceResponse(mime, isText(mime) ? "utf-8" : null, status, reason(status), noStore(),
                new ByteArrayInputStream(body));
    }

    private static WebResourceResponse text(int status, String body) {
        return response(status, "text/plain", body.getBytes(StandardCharsets.UTF_8));
    }

    private static boolean isText(String mime) {
        return mime.startsWith("text/") || mime.equals("application/json") || mime.contains("javascript")
                || mime.contains("manifest") || mime.contains("svg");
    }

    private static String mimeFor(String name) {
        if (name.endsWith(".html")) return "text/html";
        if (name.endsWith(".js")) return "text/javascript";
        if (name.endsWith(".css")) return "text/css";
        if (name.endsWith(".svg")) return "image/svg+xml";
        if (name.endsWith(".png")) return "image/png";
        if (name.endsWith(".webmanifest") || name.endsWith(".json")) return "application/manifest+json";
        return "application/octet-stream";
    }

    private static String reason(int status) {
        switch (status) {
            case 200: return "OK";
            case 400: return "Bad Request";
            case 401: return "Unauthorized";
            case 403: return "Forbidden";
            case 404: return "Not Found";
            case 429: return "Too Many Requests";
            case 500: return "Internal Server Error";
            case 502: return "Bad Gateway";
            default: return status >= 500 ? "Server Error" : "Error";
        }
    }

    // ---- 화면 ↔ 앱 --------------------------------------------------------------

    /** 화면(JavaScript)이 부르는 기능. 이 WebView는 앱에 들어 있는 화면만 열기 때문에 노출해도 안전합니다. */
    private class Bridge {
        @JavascriptInterface
        public void save(int id, String url, int index) {
            runOnUiThread(() -> {
                Permissions.askNotificationsOnce(MainActivity.this);
                // 서비스가 저장하므로 앱을 나가도 계속됩니다. 앱이 화면에 있는 지금 시작해야 합니다(안드로이드 12+).
                SaveService.enqueue(MainActivity.this, id, url, index);
            });
        }

        /** 여러 개 받기의 줄을 바꾸고(bulk.py의 action), 받을 것이 있으면 서비스를 움직입니다. 결과는 JSON입니다. */
        @JavascriptInterface
        public String bulk(String kind, String argsJson) {
            if ("start".equals(kind)) {
                Gallery.tellPython(MainActivity.this);
            }
            String result = api.callAttr("bulk_call", "action", kind, argsJson).toString();
            boolean run = false;
            try {
                run = !"status".equals(kind) && "run".equals(new JSONObject(result).getJSONObject("job").getString("state"));
            } catch (JSONException ignored) {
                // 파이썬이 만든 JSON이라 생기지 않습니다
            }
            if (run) {
                runOnUiThread(() -> {
                    Permissions.askNotificationsOnce(MainActivity.this);
                    if (SaveService.appVisible) { // 화면이 꺼진 뒤라면 시작할 수 없습니다. 다음에 앱을 열 때 이어집니다
                        SaveService.startBulk(MainActivity.this);
                    }
                });
            }
            return result;
        }

        /** '저장한 프로필'에서 지우기. 이 계정의 저장 기록(이미 받음 표시 포함)을 지웁니다. 갤러리의 파일은 그대로입니다. */
        @JavascriptInterface
        public void removeProfile(String name) {
            pool.submit(() -> {
                api.callAttr("remove_profile", name);
                js("window.__profilesChanged && window.__profilesChanged()");
            });
        }

        /** 인스타그램 앱(없으면 브라우저)으로 프로필을 엽니다. 거기서 게시물을 공유하면 이 앱으로 들어옵니다. */
        @JavascriptInterface
        public void openProfile(String name) {
            if (name == null || !name.matches("[A-Za-z0-9_.]{1,30}")) {
                return; // 인스타그램 계정 이름 형식만 허용
            }
            runOnUiThread(() -> {
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse("https://www.instagram.com/" + name + "/")));
                } catch (Exception e) {
                    Toast.makeText(MainActivity.this, "프로필을 열 수 있는 앱이 없어요", Toast.LENGTH_SHORT).show();
                }
            });
        }

        /**
         * 앱 안에서 인스타그램 프로필을 열어 직접 넘겨 보며 게시물마다 저장합니다.
         * 앱이 게시물 목록을 대신 불러오지 않습니다(자동 조회 없음) — 사람이 보는 화면에서 사람이 누릅니다.
         */
        @JavascriptInterface
        public void openBrowse(String name) {
            if (name != null && !name.isEmpty() && !name.matches("[A-Za-z0-9_.]{1,30}")) {
                return;
            }
            runOnUiThread(() -> startActivityForResult(
                    new Intent(MainActivity.this, BrowseActivity.class).putExtra("name", name == null ? "" : name), REQ_BROWSE));
        }

        /** 인스타그램·유튜브 주소를 앱 안에서(inside) 또는 그 앱으로 엽니다. */
        @JavascriptInterface
        public void openPage(String url, boolean inside) {
            Uri u = Uri.parse(url == null ? "" : url);
            if (!BrowseActivity.allowed(u)) {
                return;
            }
            runOnUiThread(() -> {
                if (inside) {
                    startActivityForResult(new Intent(MainActivity.this, BrowseActivity.class).putExtra("url", url), REQ_BROWSE);
                    return;
                }
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, u));
                } catch (Exception e) {
                    Toast.makeText(MainActivity.this, "열 수 있는 앱이 없어요", Toast.LENGTH_SHORT).show();
                }
            });
        }

        /** 갤러리에 저장된 파일을 갤러리/사진 앱으로 엽니다. 이 앱이 만든 MediaStore 항목만 열 수 있습니다. */
        @JavascriptInterface
        public void openSaved(String uri, String mime) {
            runOnUiThread(() -> openSavedFile(uri, mime));
        }

        @JavascriptInterface
        public void login() {
            runOnUiThread(() -> startActivityForResult(new Intent(MainActivity.this, LoginActivity.class), REQ_LOGIN));
        }

        @JavascriptInterface
        public void logout() {
            pool.submit(() -> {
                api.callAttr("clear_cookies");
                // 인앱 브라우저의 로그인도 함께 지웁니다(앱에는 로그인 해제인데 브라우저는 로그인된 채로 남지 않게).
                runOnUiThread(() -> {
                    CookieManager.getInstance().removeAllCookies(null);
                    CookieManager.getInstance().flush();
                });
                js("window.__cookieChanged && window.__cookieChanged()");
            });
        }

        /** 진단 정보 등을 클립보드에 복사합니다(웹뷰의 클립보드 API는 앱 안에서 막혀 있을 수 있어 앱이 직접 합니다). */
        @JavascriptInterface
        public void copyText(String text) {
            runOnUiThread(() -> {
                ClipboardManager cm = (ClipboardManager) getSystemService(CLIPBOARD_SERVICE);
                if (cm != null) {
                    cm.setPrimaryClip(ClipData.newPlainText("인스타 저장 진단", text));
                    Toast.makeText(MainActivity.this, "복사했어요", Toast.LENGTH_SHORT).show();
                }
            });
        }

        @JavascriptInterface
        public String clipboardText() {
            return clipboardString();
        }

        /** 자동 저장 설정 바꾸기(watch.py의 action). 인스타그램에 요청하지 않아 바로 끝납니다. 결과는 JSON입니다. */
        @JavascriptInterface
        public String watch(String kind, String argsJson) {
            String result = WatchJobService.call(MainActivity.this, "action", kind, argsJson);
            WatchJobService.schedule(MainActivity.this);
            if ("add".equals(kind)) {
                runOnUiThread(() -> Permissions.askNotificationsOnce(MainActivity.this));
            }
            return result;
        }

        /** 방금 추가한 계정이 정말 있는지 바로 한 번 확인합니다. 끝나면 화면을 새로 고칩니다. */
        @JavascriptInterface
        public void watchVerify(String name) {
            pool.submit(() -> {
                try {
                    WatchJobService.call(MainActivity.this, "check", name);
                } finally {
                    js("window.__watchChanged && window.__watchChanged(" + JSONObject.quote(name) + ")");
                }
            });
        }

        @JavascriptInterface
        public String watchNow() {
            return WatchJobService.checkNow(MainActivity.this);
        }

        /** 배터리 절약에서 빠져 있는가. 아니면 안드로이드가 자동 저장을 하루 넘게 미룰 수 있습니다. */
        @JavascriptInterface
        public boolean batteryFree() {
            return getSystemService(PowerManager.class).isIgnoringBatteryOptimizations(getPackageName());
        }

        @JavascriptInterface
        public void askBattery() {
            runOnUiThread(MainActivity.this::askBatteryExemption);
        }
    }

    /** 안드로이드의 허용 창을 띄웁니다. 결정은 사용자가 그 창에서 합니다. */
    @SuppressLint("BatteryLife") // Play 스토어 정책용 경고. 이 앱은 스토어에 올리지 않습니다
    private void askBatteryExemption() {
        try {
            startActivityForResult(new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                    Uri.parse("package:" + getPackageName())), REQ_BATTERY);
        } catch (Exception e) {
            Toast.makeText(this, "폰의 설정 → 애플리케이션 → 인스타 저장 → 배터리에서 ‘제한 없음’을 골라 주세요", Toast.LENGTH_LONG).show();
        }
    }

    private void openSavedFile(String uriText, String mime) {
        Uri uri = uriText == null ? null : Uri.parse(uriText);
        // 앱이 기록한 MediaStore 주소만 엽니다(화면이 임의의 주소를 열게 하지 않음).
        if (uri == null || !"content".equals(uri.getScheme()) || !"media".equals(uri.getAuthority())) {
            Toast.makeText(this, "열 수 있는 파일 정보가 없어요", Toast.LENGTH_SHORT).show();
            return;
        }
        try (android.os.ParcelFileDescriptor fd = getContentResolver().openFileDescriptor(uri, "r")) {
            if (fd == null) throw new FileNotFoundException();
        } catch (Exception e) {
            Toast.makeText(this, "갤러리에서 지워진 파일이에요", Toast.LENGTH_SHORT).show();
            return;
        }
        try {
            Intent view = new Intent(Intent.ACTION_VIEW);
            view.setDataAndType(uri, mime == null || mime.isEmpty() ? "image/*" : mime);
            view.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
            startActivity(view);
        } catch (Exception e) {
            Toast.makeText(this, "파일을 열 수 있는 앱이 없어요", Toast.LENGTH_SHORT).show();
        }
    }

    private void js(String code) {
        runOnUiThread(() -> web.evaluateJavascript(code, null));
    }

    private void saved(int id, boolean ok, String message, String detail) {
        js("window.__saved && window.__saved(" + id + "," + ok + "," + JSONObject.quote(message) + "," + JSONObject.quote(detail) + ")");
    }

    private void deliver(String link, String source) {
        if (pageReady) {
            js("window.__nativeLink && window.__nativeLink(" + JSONObject.quote(link) + "," + JSONObject.quote(source) + ")");
        } else {
            pendingLink = link;
            pendingSource = source;
        }
    }

    // ---- 클립보드 / 공유 ---------------------------------------------------------

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        // Android 10+는 앱이 화면 앞에 있을 때만 클립보드를 읽을 수 있습니다.
        if (hasFocus) {
            String links = allLinks(clipboardString());
            if (!links.isEmpty()) {
                deliver(links, "clipboard"); // 같은 링크 반복 처리는 화면(JS)이 막습니다
            }
        }
    }

    /** 글 속의 인스타그램 링크를 모두(중복 제거) 줄바꿈으로 이어 돌려줍니다. 없으면 빈 문자열. */
    static String allLinks(String text) {
        Matcher m = IG_LINK.matcher(text == null ? "" : text);
        java.util.LinkedHashSet<String> links = new java.util.LinkedHashSet<>();
        while (m.find()) {
            links.add(m.group());
        }
        return String.join("\n", links);
    }

    private String clipboardString() {
        try {
            ClipboardManager cm = (ClipboardManager) getSystemService(CLIPBOARD_SERVICE);
            if (cm == null || !cm.hasPrimaryClip()) return "";
            ClipData d = cm.getPrimaryClip();
            if (d == null || d.getItemCount() == 0) return "";
            CharSequence t = d.getItemAt(0).coerceToText(this);
            return t == null ? "" : t.toString();
        } catch (Exception e) {
            return "";
        }
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleIntent(intent);
    }

    /** 인스타그램의 공유 → "인스타 저장"으로 들어온 링크. */
    private void handleIntent(Intent intent) {
        if (intent == null || !Intent.ACTION_SEND.equals(intent.getAction())) return;
        String text = intent.getStringExtra(Intent.EXTRA_TEXT);
        if (text == null) return;
        String links = allLinks(text);
        if (!links.isEmpty()) {
            deliver(links, "share");
        } else if (PROFILE_LINK.matcher(text).find()) {
            deliver(text, "profile"); // 프로필을 공유하면 자동 저장할 계정으로 추가하는 창을 엽니다
        } else {
            Toast.makeText(this, "인스타그램이나 유튜브 링크가 아니에요", Toast.LENGTH_SHORT).show();
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == REQ_LOGIN || requestCode == REQ_BROWSE) {
            // 로그인 상태가 바뀌었을 수 있고(둘러보기 중 로그인), 둘러보며 저장한 게시물이 생겼을 수 있습니다.
            js("window.__cookieChanged && window.__cookieChanged()");
            js("window.__profilesChanged && window.__profilesChanged()");
        }
        if (requestCode == REQ_LOGIN && resultCode == RESULT_OK) {
            pool.submit(() -> WatchJobService.checkNow(this)); // 새 로그인으로 자동 저장이 되는지 바로 확인합니다
        }
        if (requestCode == REQ_BATTERY) {
            js("window.__watchChanged && window.__watchChanged()");
        }
    }

    /** 뒤로 가기는 먼저 화면(JS)에 물어봅니다. 열려 있는 창이 있으면 그것만 닫습니다. */
    @Override
    public void onBackPressed() {
        web.evaluateJavascript("!!(window.__back && window.__back())", handled -> {
            if (!"true".equals(handled) && !isDestroyed()) {
                super.onBackPressed();
            }
        });
    }

    @Override
    protected void onStart() {
        super.onStart();
        SaveService.appVisible = true;
        Notifications.clearAuto(this);
    }

    @Override
    protected void onStop() {
        SaveService.appVisible = false;
        super.onStop();
    }

    @Override
    protected void onDestroy() {
        SaveService.listener = null;
        WatchJobService.onChange = null;
        SaveService.onBulk = null;
        pool.shutdown();
        if (web != null) {
            web.destroy();
        }
        super.onDestroy();
    }
}
