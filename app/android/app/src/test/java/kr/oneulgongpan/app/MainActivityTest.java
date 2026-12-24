package kr.oneulgongpan.app;

import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

public class MainActivityTest {

    private static final String SITE = "https://thehada0011-hub.github.io/sise/";

    @Test
    public void 첫화면에서는_앱을_나간다() {
        assertTrue(MainActivity.isHome(SITE));
        assertTrue(MainActivity.isHome(SITE + "#/"));
        assertTrue(MainActivity.isHome(SITE + "index.html?x=1#/"));
    }

    @Test
    public void 다른화면에서는_앞으로_돌아간다() {
        assertFalse(MainActivity.isHome(SITE + "#/item/%EC%83%81%EC%B6%94?v=a"));
        assertFalse(MainActivity.isHome(SITE + "#/search"));
        assertFalse(MainActivity.isHome(SITE + "#/region"));
        assertFalse(MainActivity.isHome(SITE + "privacy.html"));
    }
}
