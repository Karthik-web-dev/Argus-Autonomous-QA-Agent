# Deterministic edge-case playbook

The playbook is a catalog of small deterministic checks. Each check lives in a
single module under `packages/agent/src/argus/spec/checks/`; a module exports a
`CHECK` with its ID, category, applicability condition, case builder, and
expected behavior. The shared factory in `checks/common.py` keeps case IDs and
Pydantic construction consistent. Add one check by adding one module and one
entry to this document.

`generate(spec, elements)` evaluates each check against the current Explorer
element catalog, emits one case per matching visible control, and sorts checks
by module name and catalog order. With no catalog argument it loads the checked-in
Conduit catalog for offline runs. The generated cases use only semantic
locators from that catalog and validate as shared `TestCase` contracts.

## Forms

| ID | Check | Condition and expected behavior |
| --- | --- | --- |
| `form-empty-required` | Empty required field | Text input exists; required input is rejected with a clear message. |
| `form-max-length` | Maximum text length | Text input exists; excessive input is rejected without corruption. |
| `form-max-length-1024` | 1024-character text length | Text input exists; long input follows the documented field limit. |
| `form-max-length-10000` | 10000-character text length | Text input exists; long input is handled without a crash or corruption. |
| `form-unicode` | Unicode input | A one-line text field in a form that creates or saves something; `Qa7 Zoë 李 😊` is saved and must come back exactly (`assert_text_preserved`). The ASCII marker `Qa7` showing without the rest means the text was mangled; no marker at all means the field is not shown, so the case is inconclusive. |
| `form-rtl-text` | Right-to-left text | Same as `form-unicode` with `Qa7 مرحبا بالعالم`: Arabic text must not be reversed, clipped or stripped when saved. |
| `form-negative-zero` | Negative and zero values | Text input exists; numeric boundary rules are respected. |
| `form-negative-number` | Negative number in a non-negative field | A number field with `min >= 0`; `-42` is submitted for real and must be refused, or saved with a visible error (`assert_input_rejected`). |
| `form-zero-number` | Zero numeric value | Text input exists; zero is handled at the lower boundary. |
| `form-decimal-integer` | Decimal in an integer field | A whole-number field (`step` 1); `1.5` is submitted and must be refused, or saved with a visible error (`assert_input_rejected`). |
| `form-whitespace-only` | Whitespace-only input | A required field; only spaces are submitted and must be refused, not saved as if filled in (`assert_input_rejected`). |
| `form-xss-payload` | XSS-shaped input | Text input exists; markup is treated as data. |
| `form-sql-payload` | SQL-shaped input | Text input exists; SQL-shaped text is treated as ordinary input. |
| `form-double-submit` | Double submission | A submit control exists; it receives one rapid double-click to check for duplicate mutations. |
| `form-empty-action` | Action on an empty state | A save or submit control exists and the page shows an empty basket or list; the action should be disabled or refused. Whether it must be is the app's own rule, so findings go to the Red Team. |
| `form-back-mid-flow` | Back during a form flow | A text input is filled, then the user goes Back (or, with no earlier page, opens another page of the app and comes Back); the value must still be there. Password and `autocomplete=off` fields are skipped. |
| `form-refresh-mid-flow` | Refresh during a form flow | The form is filled. If the page says a draft was saved, a refresh must bring it back (`assert_draft_kept`). Then submit and reload: the submission must not be sent again. |
| `form-keyboard-submit` | Keyboard-only form submission | The form is filled with values its fields accept, Tab is pressed to the submit button, then Enter. Any request (a search's GET counts) means it submitted. |
| `form-mobile-viewport` | Mobile viewport form layout | At 375×667 a text input is filled; it must stay on screen with no sideways overflow, and its form's submit button must be on screen and not clipped or covered. |
| `form-throttled-network` | Throttled network submission | The form is filled validly, every write's response is held back 3 s, and submit is clicked once: each write must be sent once, and the button must work again afterwards (`assert_slow_submit`). |
| `form-offline-toggle` | Offline toggle during request | The form is filled validly, the browser goes offline and submit is clicked: the page must not claim success ("saved", "created"…) for a write that never reached the server (`assert_offline_feedback`). |
| `form-invalid-email` | Invalid email address | An email field; `not-an-email` is submitted and must be refused, or saved with a visible error (`assert_input_rejected`). |
| `form-numeric-boundary` | Numeric boundary values | Text input exists; bounds are enforced without overflow. |
| `form-duplicate-submit` | Rapid duplicate submit | A form with a submit button; pressing Enter twice while the first request is unanswered sends it once (`assert_single_submit`). |
| `form-preserve-valid-input` | Preserve input after validation error | An email field with other text fields in its form: the others are filled, the email gets `argus@localhost` (passes the browser, usually refused by the server). If the form is refused with an error, the valid fields must keep their values (`assert_inputs_kept`). |
| `form-password-masking` | Password field privacy | Text input exists; password remains masked in rendered text. |
| `form-validation-order` | Multiple field validation | A form with two or more required fields is submitted empty. If the form marks fields itself (`aria-invalid`), every empty required field must be marked, and no valid one (`assert_all_errors_shown`). Forms using the browser's own messages are inconclusive. |
| `form-optional-fields` | Omitted optional fields | An optional text field in a form that requires something else: everything else is filled, it is left empty, and the form is submitted. A refusal is a failure only if filling the field in then lets it through (`assert_optional_submits`). |

## Lists and navigation

| ID | Check | Condition and expected behavior |
| --- | --- | --- |
| `data-repeat-add` | Add the same item twice | An "Add …" button (not "Add comment" and the like) is clicked twice, so quantities pass one and the invariant oracle's `line-item-sum` rule can check that totals count quantity. |
| `list-pagination-boundary` | Pagination boundaries | Button, link, or option exists; first/last page controls are correct. |
| `list-sort-stability` | Sort stability | A sortable table header (tied rows must keep their order through a direction cycle), or a "Sort" select: each option is applied three times across reloads and must give the same order every time (`assert_sort_repeatable`). |
| `list-zero-result-filter` | Zero-result filter | A text filter is submitted with an unlikely match and the empty-state message is asserted. |
| `list-malformed-filter` | Malformed filter | Malformed filter text is submitted and new browser errors are rejected. |
| `list-long-item-name` | Long item names | A text field whose saved value shows in a list: a long name is saved, then its row must not make the page scroll sideways and every control in the row must be on screen and not covered (`assert_long_name_layout`). |
| `data-list-detail-agree` | List vs detail | A row's View/Details link: opening it lets the invariant oracle's cross-view rule compare the list's copy of the item with the detail's (numbers and status). |
| `page-duplicate-ids` | Unique ids | Page-level: no element id is used twice, since labels and ARIA references reach only the first (`assert_unique_ids`). |
| `page-dead-control` | Controls respond to a click | One button of each kind outside a form; a click must have an effect. Reported by the `dead-control` rule (`assert_control_responds`). |
| `page-missing-route` | Missing pages explain themselves | Page-level: opens addresses that do not exist next to the app's own pages. Reported by the `blank-error-page` rule (`assert_missing_page_explained`). |
| `list-broken-links` | Broken links | Action control exists; links lead to intended in-app destinations. |
| `list-broken-images` | Broken images | Action control exists; missing images have a useful fallback. |
| `list-console-errors` | List console errors | Action control exists; interaction has no uncaught console errors. |
| `list-accessible-names` | Accessible list action names | Interactive controls are checked for missing accessible names. |
| `list-no-duplicate-pages` | Duplicate entries across pages | A Next control exists: the list's items before and after clicking it must not overlap (`assert_pages_distinct`). |
| `list-empty-state` | Empty list state | Submits an unlikely filter query, then requires a recognizable empty-state message. |
| `list-filter-resets-page` | Filter resets pagination | A search field and a Next control: go two pages in, search for a word from page 1's first item; the match must be shown (`assert_filter_resets_page`). |
| `list-sort-direction` | Sort direction toggle | A "Sort" select: each option naming a direction (newest/oldest, A–Z, low to high…) must put the rows in that order, read from dates, #numbers, prices or text (`assert_sort_order`). |
| `list-whitespace-filter` | Whitespace-only filter | Action control exists; whitespace is normalized. |
| `list-keyboard-navigation` | Keyboard list navigation | A button or link; it takes keyboard focus, and Enter has an effect if a click does (`assert_keyboard_operable`). |
| `list-page-after-last` | Page beyond final result | A Next control exists: the page is reopened with `?page=999`; it must show items or say there is nothing there, not a blank list (`assert_page_beyond_last`). |
| `list-stale-row-action` | Action on stale list item | A row action repeated down the list (Archive, Delete…): a second tab does it to the first row, then this tab, still showing that row, does it too; succeeding again with no warning fails (`assert_stale_row_action`). |
| `list-stable-item-identity` | Stable identity after sorting | A sort control; each row keeps its own links and buttons after sorting (`assert_row_identity`). |
| `list-refresh` | Refresh list state | Page-level: two reloads show the same items in the same order. Inconclusive if the items themselves changed (`assert_refresh_consistent`). |
| `list-large-page` | Large result page | A list request seen with a page-size parameter (limit, per_page, …) is re-sent asking for 500: it must not return 5xx or take over 8 s (`assert_large_page`). |

## Claims with a threshold

`spec-threshold-message` (`packages/agent/src/argus/spec/playbook.py`) is the one check built from the description instead of the element catalog. For each sentence that promises a quoted message once an amount passes a threshold (for example "a 'Free shipping unlocked!' banner once it is over $50"), it clicks an add button until the total shown on the page (the largest amount labelled total or subtotal) is over the threshold, then requires the message. If the total never passes the threshold, for example because another bug makes it ignore quantity, the case is inconclusive, not failed. Model-written journeys often stop below the threshold, so without this check such a claim was not really tested.

## Cross-cutting security checks

| ID | Check | Condition and expected behavior |
| --- | --- | --- |
| `security-logged-out-protected` | Logged-out protected route | Opens `/account` once in a fresh context and requires a redirect or explicit sign-in/denial feedback. An error status (e.g. 404) counts as nothing exposed. |
| `security-protected-link` | Logged-out private link | A link named like "My account", "Settings", "Profile", "Admin", "Billing" or "Orders" exists; following it while logged out must ask to sign in or refuse, never show private data. |
| `security-idor` | Cross-account object access | Runs once per page. For each same-origin `GET /api/<collection>` the page made, lists it with the page's cookies, then asks for the first few `/api/<collection>/<id>` with **no** session. A 2xx answer carrying an owner-like field (`owner`, `email`, `user`, `customer`, `requester`, `account`, ...) fails. Inconclusive when the page uses no collection API or no detail route answers. |
| `security-reflected-xss` | Reflected XSS input | Text input exists; reflected markup cannot execute. |
| `security-reflected-xss-url` | Reflected XSS in query parameters | Runs once per page: opens it with an URL-encoded markup payload in `q`, `search`, `query` and `s`; the page must not render it as executable markup. |
| `security-stored-xss` | Stored XSS input | A free-text field in a form with a submit-like button exists; the other fields are filled with plausible data, the form is submitted, the page reloaded, and the saved markup must not execute (a clean rejection is fine). |
| `security-session-expiry` | Session ends on sign-out | A password field exists. Signs in (sibling fields filled), finds a page or API (protected links first, then `/account`, `/profile`, `/me`, `/api/me`, ...) whose signed-in body differs from the anonymous one, clicks Sign out / Log out, and re-requests it with the **old** session cookie. The same signed-in content fails. Inconclusive with no session cookie, no such page, or no sign-out control. |
| `security-open-redirect` | Untrusted redirect target | Runs once per page. Opens `/login`, `/signin`, `/sign-in`, `/logout` and `/auth/login` with `next`, `redirect`, `return_to`, `returnUrl`, `continue`, `url` (and similar) set to `https://example.invalid/...`. A server or script redirect to that host fails; routes the app does not have are skipped (inconclusive if it has none). The navigation guard blocks the off-site hop, so nothing leaves the test. |
| `security-csrf-state-change` | Cross-site state change | A button named like Favorite, Like, Bookmark, Follow, Save or Add exists. Clicks it, then replays the first same-origin POST/PUT/PATCH/DELETE it sent with `Origin: https://example.invalid` and `Sec-Fetch-Site: cross-site`. Any answer below 400 fails. Inconclusive if the click sends no state-changing request. |
| `security-sql-injection` | SQL-shaped input reaching the server | A free-text field exists; an SQL-shaped string is submitted (submit button, else Enter). A server error on that request is reported by the HTTP oracle; a clean rejection is fine. |

Every case from these checks is emitted with `source=playbook` and `category=security`. Expected-behaviour text avoids HTTP status codes on purpose, because the HTTP oracle treats codes written in an expectation as expected. Checks that may be refused legitimately say "rejected", which lets a 4xx pass while a 5xx is still reported.

Environment setup actions (viewport, offline state, and Chromium 3G throttling)
are represented directly in the shared `Step` contract and handled by the
browser runner. The checks describe intended outcomes; dedicated outcome
oracles remain the responsibility of the oracle layer.

## Passive security rules

`HeadersOracle` (`packages/agent/src/argus/oracles/headers.py`) runs on every test case and sends no extra requests. Each rule reports at most one finding per origin, and only for the target host and its subdomains.

| Rule | Reports |
|---|---|
| `security-missing-headers` | An HTML page sent with neither `Content-Security-Policy` nor `X-Content-Type-Options`, or with nothing that limits framing (`X-Frame-Options`, or CSP `frame-ancestors`). |
| `security-cookie-flags` | A session cookie (judged by its name; CSRF and analytics cookies are skipped) set without `HttpOnly`, `SameSite` or, on https, `Secure`. |
| `security-mixed-content` | An https page that asks for an `http://` resource, including images the browser upgrades to https by itself. |

Network evidence keeps only those headers, and each cookie's name and flags. Cookie values are not written to it.

## Page reaction rules

`ReactionOracle` (`packages/agent/src/argus/oracles/reaction.py`) also runs on every test case.

| Rule | Reports |
|---|---|
| `dead-control` | A click on an enabled button or link after which, for 1 s, no request was sent and the page, its address, field values, scroll position and keyboard focus did not change. Confidence is 0.5, so it is reported only if the Red Team confirms it. |
| `blank-error-page` | A page that answered 4xx or 5xx and shows no text or described picture. Also a 200 page the app itself led to that shows nothing at all. Pages get 2.5 s to render first. |

`dead-control` skips controls marked `aria-disabled`, the current page or tab, downloads, new-tab, mail and phone links, links to a section of the same page, copy/print/share buttons, web components, and pages with canvas or media. A plain `href="#"` counts only if clicking it changes nothing.

## Performance rules

`PerformanceOracle` (`packages/agent/src/argus/oracles/performance.py`) runs on every test case. Findings are P3.

| Rule | Reports | Setting |
|---|---|---|
| `perf-slow-response` | An API call the server takes 3 s or more to start answering, or a page that shows nothing for that long after it is opened. Time Argus holds a request back is not counted, and tests that throttle the network are skipped. | `ARGUS_SLOW_RESPONSE_MS` |
| `perf-redundant-requests` | The same successful GET sent 3 or more times within 0.7 s of one action or page load. Polling, retries after an error and reloads after a write are not counted. | `ARGUS_REDUNDANT_REQUESTS` |
