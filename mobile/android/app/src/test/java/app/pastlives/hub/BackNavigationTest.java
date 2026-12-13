package app.pastlives.hub;

import static org.junit.Assert.assertEquals;

import org.junit.Test;

public class BackNavigationTest {

    @Test
    public void goesBackWhenTheWebViewHasHistory() {
        assertEquals(BackNavigation.Action.GO_BACK, BackNavigation.decide(true));
    }

    @Test
    public void leavesTheAppOnTheFirstPage() {
        assertEquals(BackNavigation.Action.LEAVE_APP, BackNavigation.decide(false));
    }
}
