# Temporal rules

The temporal oracles (`packages/agent/src/argus/oracles/temporal.py`) turn what the temporal
observer (`argus/perception/temporal.py`) recorded during a test into findings. They judge how
a page behaved **over time**, which a single snapshot cannot show.

## How the data is collected

- Every browser context Argus opens carries the observer, installed with `add_init_script`. It
  adds no DOM nodes or styles.
- After each test step, the tester waits for the page to settle and then collects what the
  observer recorded since the previous step. These per-step chunks are stored in
  `Evidence.animation_timeline`.
- At the end of a case, if a loader is still running, the tester waits until it either stops or
  passes the stuck threshold (at most about 5 s), then collects once more.
- For each click on a button, link or toggle, the observer checks 400 ms later what happened:
  - the trigger's `aria-expanded` before and after;
  - whether the content it controls was shown or hidden (via `aria-controls`, or the next
    sibling for a button with `aria-expanded`);
  - whether a dialog or menu opened;
  - where focus is now.

## Confidence and reporting

Every temporal finding has confidence **0.5**. Timing and intent are heuristic, so a temporal
finding is reported only after the Red Team **confirms** it
(`argus.agents.red_team.requires_red_team_confirmation`). Findings also pass the evidence gate
like any other: the case must reproduce the symptom.

## Rules

### 1. Stuck loader or animation: `temporal-stuck-loader`

**Fires when:**
- a loader has been running for **5 s or more**. A loader is:
  - a visible `aria-busy="true"` region;
  - a visible `role="progressbar"`;
  - an animation on an element inside one of those;
  - an animation whose id or class names a spinner, loader, progress bar, skeleton or busy state.
- **or** a finite animation has been running for **10 times its declared duration** (and at
  least 1 s).

**Does not fire for:**
- endless decorative animations (a pulsing badge) that are not loaders;
- a loader that stops within 5 s.

A spinner inside a busy region counts as one symptom, so a step gets at most one loader finding.

**WAI-ARIA basis:** `aria-busy` tells assistive technology that a region is being updated
and to wait for the update to finish; it is meant to be set back to `false` when the update is
complete ([WAI-ARIA 1.2, `aria-busy`](https://www.w3.org/TR/wai-aria-1.2/#aria-busy)). A
`progressbar` represents the progress of a task that takes a long time
([`progressbar` role](https://www.w3.org/TR/wai-aria-1.2/#progressbar)). An indicator that never
ends tells every user, sighted or not, that the work never finished. WCAG 2.2.2 (Pause, Stop,
Hide) also covers moving content that runs on indefinitely.

**Planted bug:** TR-01, "Load report" whose spinner never stops.

### 2. Silent update: `temporal-silent-update`

**Fires when:** within 3 s of a user action (click, key press or input), a short visible
message (160 characters or fewer) appears that reports an outcome. Examples are "saved",
"updated", "deleted", "sent", "added to", "error", "failed", "could not" and "try again".

**Does not fire when the message is:**
- inside an `aria-live`, `status`, `alert`, `log`, `dialog` or `alertdialog` region;
- the target of an `aria-describedby` or `aria-errormessage` (inline field errors);
- focused, or contains the focused element.

Long content such as a whole view re-rendering is ignored, as is any text that appears before
the first user action, such as the initial page load.

**WAI-ARIA basis:** content that changes without focus moving to it is only announced if it
is in a live region ([WAI-ARIA 1.2, live regions](https://www.w3.org/TR/wai-aria-1.2/#aria-live);
[`status`](https://www.w3.org/TR/wai-aria-1.2/#status) and
[`alert`](https://www.w3.org/TR/wai-aria-1.2/#alert) roles). This is WCAG 2.2 SC 4.1.3,
Status Messages.

**Planted bug:** TR-02, "Draft saved" written into a plain paragraph.

### 3. Stale `aria-expanded`: `temporal-stale-expanded`

**Fires when:** a click on a control that has `aria-expanded` either:
- shows or hides the content the control governs, **or**
- opens a dialog or menu while `aria-expanded` was `"false"`,

and `aria-expanded` keeps its old value.

**Does not fire when:**
- the control has no `aria-expanded`;
- the controlled content did not change;
- the control was replaced (re-rendered) by the click, because there is no "after" to compare.

**WAI-ARIA basis:** `aria-expanded` indicates whether the grouping element the control owns
or controls is expanded or collapsed
([WAI-ARIA 1.2, `aria-expanded`](https://www.w3.org/TR/wai-aria-1.2/#aria-expanded)). The
[Disclosure](https://www.w3.org/WAI/ARIA/apg/patterns/disclosure/) and
[Menu Button](https://www.w3.org/WAI/ARIA/apg/patterns/menu-button/) patterns require it to
be `true` while the content or menu is shown. A stale value tells screen-reader users the
opposite of what is on screen.

**Planted bug:** TR-03, "Show details" opens its panel but stays `aria-expanded="false"`.

### 4. Focus rules, scoped by widget type

There is **no universal focus rule**. Whether focus should move depends on the widget, so
each rule applies only to its widget type. A click that opens none of these widgets is never
judged on focus. Keeping focus on the trigger is correct for a disclosure and wrong for a
dialog; the tests check exactly that.

#### 4a. Dialogs: `temporal-focus-dialog`

**Fires when:** a click opens a dialog (a visible `role="dialog"`, `role="alertdialog"` or
`<dialog open>` that was not visible before) and focus is not inside it.

**WAI-ARIA basis:** [APG Dialog (Modal) pattern](https://www.w3.org/WAI/ARIA/apg/patterns/dialog-modal/):
when a dialog opens, focus moves to an element inside the dialog.

**Planted bug:** TR-04, "Open settings" shows the dialog but leaves focus on the button.

#### 4b. Menus: `temporal-focus-menu`

**Fires when:** a click opens a menu (a visible `role="menu"` that was not visible before)
and focus is not inside it.

**WAI-ARIA basis:** [APG Menu Button pattern](https://www.w3.org/WAI/ARIA/apg/patterns/menu-button/)
and [Menu pattern](https://www.w3.org/WAI/ARIA/apg/patterns/menubar/): when the menu opens,
focus is placed on an item in the menu, usually the first.

**Planted bug:** TR-05, the "Actions" menu opens but focus stays on the menu button.

#### 4c. Disclosures: `temporal-focus-disclosure`

**Fires when:** a click on a disclosure (a button with `aria-expanded`, no `aria-haspopup`,
which shows or hides inline content and opens no dialog or menu) leaves focus somewhere other
than the button. Typically focus is lost to the page body because the button was re-rendered.

**WAI-ARIA basis:** [APG Disclosure pattern](https://www.w3.org/WAI/ARIA/apg/patterns/disclosure/):
activating the button shows or hides the content, and focus stays on the button so the user
can toggle it again. Losing focus to the page body also fails WCAG 2.4.3 (Focus Order).

**Planted bug:** TR-06, the "How do refunds work?" button is replaced on click, losing focus.

## Test rig

`apps/temporal-rig/oracle_rig.html` has each widget with its planted bug (TR-01 to TR-06)
and its correct version:
- `?bugs=TR-0n` turns on only that bug;
- `?clean` turns all bugs off;
- with no query, every bug is on.

`packages/agent/tests/test_temporal_oracles.py` checks:
- each rule finds its planted bug, and only that rule fires;
- each rule is quiet on the correct widget;
- the whole clean rig gives zero findings;
- the edge cases: the 10x factor, decorative animations, the 5 s boundary, and announced or
  focused messages;
- that there is no universal focus rule.

The security playbook tests also run every oracle, these rules included, on the clean demo
apps and assert zero findings.
