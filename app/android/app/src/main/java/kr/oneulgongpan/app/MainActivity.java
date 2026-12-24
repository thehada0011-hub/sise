package kr.oneulgongpan.app;

import android.os.Bundle;
import android.webkit.WebView;
import androidx.activity.EdgeToEdge;
import androidx.activity.OnBackPressedCallback;
import com.getcapacitor.BridgeActivity;

public class MainActivity extends BridgeActivity {

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        EdgeToEdge.enable(this);

        // 휴대폰 뒤로 버튼: 앞 화면으로 돌아가고, 첫 화면에서만 앱을 나간다.
        // (Capacitor 기본값은 어느 화면에서든 앱을 닫는다)
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override
            public void handleOnBackPressed() {
                WebView web = getBridge() == null ? null : getBridge().getWebView();
                if (web != null && web.canGoBack() && !isHome(web.getUrl())) {
                    web.goBack();
                    return;
                }
                setEnabled(false);
                getOnBackPressedDispatcher().onBackPressed();
                setEnabled(true); // 앱이 뒤에 살아 있다가 다시 열려도 계속 동작하게
            }
        });
    }

    /** 첫 화면 주소인지: '.../sise/' 또는 '.../sise/#/' (물음표 뒤는 무시). 개인정보처리방침 같은 다른 페이지는 아니다. */
    static boolean isHome(String url) {
        if (url == null) return true;
        int hash = url.indexOf('#');
        String page = hash < 0 ? url : url.substring(0, hash);
        String screen = hash < 0 ? "" : url.substring(hash + 1);
        int query = page.indexOf('?');
        if (query >= 0) page = page.substring(0, query);
        return (page.endsWith("/") || page.endsWith("/index.html")) && (screen.isEmpty() || screen.equals("/"));
    }
}
