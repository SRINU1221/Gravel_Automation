"""
automation.py — Playwright automation for Telangana EPermit Transit Pass generation.

Flow per record:
  1. Login with OTP
  2. Dismiss any popup
  3. E-Trans → Permits → Approved Permits
  4. Click "New" in Transit Passes column
  5. Step 1 — MDL Selection → Get Details
  6. Step 2 — Select Aggregator
  7. Step 3 — Consignee Info (Qty, Stationary No, Sales Value) → Next
  8. Step 4 — Vehicle & Driver Info → Print Transit Pass
  9. Capture PDF from print popup window
"""
from __future__ import annotations

import asyncio
import base64
import time
import traceback
from pathlib import Path
from typing import Callable, Dict, List, Optional

from playwright.async_api import (
    async_playwright,
    Page,
    Browser,
    BrowserContext,
    TimeoutError as PWTimeout,
)

import config


# ─────────────────────────────────────────────────────────────────
#  Custom exceptions
# ─────────────────────────────────────────────────────────────────

class MDLIDNotFoundError(Exception):
    """
    Raised when the MDL ID from the Excel file cannot be found in the
    portal's dynamic dropdown.  This is a hard stop — the whole plant
    automation is aborted so the operator can fix the Excel before
    re-running rather than silently generating passes for the wrong MDL.
    """
    def __init__(self, mdl_id: str, available: list[str] | None = None):
        self.mdl_id   = mdl_id
        self.available = available or []
        avail_str = ", ".join(self.available[:10]) if self.available else "(none)"
        super().__init__(
            f"MDL ID '{mdl_id}' not found in dropdown. "
            f"Available options: {avail_str}"
        )


# ─────────────────────────────────────────────────────────────────
#  Low-level helpers
# ─────────────────────────────────────────────────────────────────

async def try_selectors(page: Page, selectors: list[str], timeout: int = 3000) -> Optional[str]:
    if not selectors:
        return None
    combined = ", ".join(selectors)
    try:
        el = await page.wait_for_selector(combined, timeout=timeout, state="visible")
        if el:
            for sel in selectors:
                try:
                    if await page.locator(sel).first.is_visible():
                        return sel
                except Exception:
                    continue
            return selectors[0]
    except Exception:
        pass
    return None


async def safe_fill(page: Page, selectors: list[str], value: str) -> bool:
    sel = await try_selectors(page, selectors)
    if sel:
        try:
            await page.fill(sel, value)
            return True
        except Exception:
            pass
    return False


async def safe_select(page: Page, selectors: list[str], value: str) -> bool:
    sel = await try_selectors(page, selectors)
    if not sel:
        return False
    # Try exact value, then label, then partial label match
    for method in ["value", "label"]:
        try:
            if method == "value":
                await page.select_option(sel, value=value)
            else:
                await page.select_option(sel, label=value)
            return True
        except Exception:
            continue
    # Partial text match fallback
    try:
        opts = await page.query_selector_all(f"{sel} option")
        for opt in opts:
            text = (await opt.inner_text()).strip()
            if value.lower() in text.lower():
                opt_val = await opt.get_attribute("value")
                await page.select_option(sel, value=opt_val)
                return True
    except Exception:
        pass
    return False


async def safe_click(page: Page, selectors: list[str], timeout: int = 5000) -> bool:
    sel = await try_selectors(page, selectors, timeout=timeout)
    if sel:
        try:
            await page.locator(sel).first.click()
            return True
        except Exception as e:
            try:
                await page.locator(sel).first.evaluate("el => el.click()")
                return True
            except Exception as js_err:
                pass
    return False


async def wait_for_ajax(page: Page, timeout: int = 8000):
    """
    Wait for ASP.NET AJAX PostBack to complete.

    Strategy (fixes race condition on slow connections like Mamidipally):
      1. Poll up to 500 ms waiting for the postback to START
         (isInAsyncPostBack transitions from false → true).
      2. Once started, wait for it to FINISH (endRequest event).
      3. If Sys/PRM is unavailable, fall back to a plain 500 ms sleep.

    This is safe for all plants — on fast connections the postback starts
    within the first 80 ms poll and the behaviour is identical to before.
    """
    try:
        await page.evaluate("""
            (timeoutMs) => {
                return new Promise((resolve, reject) => {
                    if (typeof Sys === 'undefined' ||
                        !Sys.WebForms ||
                        !Sys.WebForms.PageRequestManager) {
                        return resolve();   // no UpdatePanel on this page
                    }

                    const prm = Sys.WebForms.PageRequestManager.getInstance();

                    // ── Helper: attach endRequest listener and wait for finish ──
                    function waitForFinish() {
                        const handler = () => {
                            prm.remove_endRequest(handler);
                            clearTimeout(tid);
                            resolve();
                        };
                        const tid = setTimeout(() => {
                            prm.remove_endRequest(handler);
                            reject(new Error('AJAX PostBack timeout'));
                        }, timeoutMs);
                        prm.add_endRequest(handler);
                    }

                    // ── If a postback is already running, wait for finish ──────
                    if (prm.get_isInAsyncPostBack()) {
                        return waitForFinish();
                    }

                    // ── Not yet started — poll for up to 500ms (10 × 50ms) ────
                    // This handles the race condition where select_option fires
                    // the change event but the AJAX POST hasn't begun yet.
                    let polls = 0;
                    const maxPolls = 10;
                    const pollInterval = setInterval(() => {
                        polls++;
                        if (prm.get_isInAsyncPostBack()) {
                            clearInterval(pollInterval);
                            waitForFinish();
                        } else if (polls >= maxPolls) {
                            // Postback never started in 500ms — nothing to wait for
                            clearInterval(pollInterval);
                            resolve();
                        }
                    }, 50);
                });
            }
        """, timeout)
    except Exception:
        # Fallback if Sys is not defined or JS error occurs
        await page.wait_for_timeout(500)


async def take_screenshot(page: Page, name: str) -> str:
    folder = Path("screenshots")
    folder.mkdir(exist_ok=True)
    ts = int(time.time())
    path = folder / f"{name}_{ts}.png"
    try:
        await page.screenshot(path=str(path), full_page=False)
    except Exception:
        pass
    return str(path)


async def discover_fields(page: Page) -> list[dict]:
    return await page.evaluate("""() => {
        const visible = el => el.offsetParent !== null && el.offsetWidth > 0;
        return Array.from(document.querySelectorAll('input,select,textarea,button,a'))
            .filter(visible)
            .map(el => ({
                tag:   el.tagName,
                id:    el.id || '',
                name:  el.name || '',
                type:  el.type || '',
                text:  (el.innerText||'').trim().substring(0,60),
                value: el.value || '',
                href:  (el.href||'').split('/').slice(-1)[0],
            }));
    }""")


async def dismiss_popup(page: Page, log_fn=None):
    """Close any modal/alert popup that may appear after login."""
    close_sels = [
        "button:has-text('Close')",
        "button:has-text('OK')",
        ".close",
        ".btn-close",
        ".modal-close",
        "[aria-label='Close']",
        "[data-dismiss='modal']",
        ".modal-footer button",
        "span:has-text('×')",
        "button:has-text('×')",
        "a:has-text('×')",
        "span:has-text('x')",
        "button:has-text('x')",
        "a:has-text('x')",
        "span:has-text('X')",
        "button:has-text('X')",
        "a:has-text('X')",
        "div:has-text('X')",
    ]
    for sel in close_sels:
        try:
            el = await page.query_selector(sel)
            if el and await el.is_visible():
                await el.click()
                await page.wait_for_timeout(600)
                if log_fn:
                    log_fn("ℹ️  Dismissed popup.")
                return
        except Exception:
            continue


# ─────────────────────────────────────────────────────────────────
#  PDF capture helper
# ─────────────────────────────────────────────────────────────────


# async def _cdp_print_to_pdf(target_page: Page, pdf_path: Path) -> bool:
#     """
#     Use Chrome DevTools Protocol Page.printToPDF to save the transit pass popup
#     as a clean PDF matching the target output:
#       - Portrait A4
#       - Both Original + Duplicate on ONE page  (scale 0.75 = Chrome auto-fit)
#       - NO browser header / footer (no date, no URL, no page number)
#       - Minimal clean margins (8 mm)
#     """
#     cdp = await target_page.context.new_cdp_session(target_page)
#     try:
#         result = await cdp.send("Page.printToPDF", {
#             "printBackground":      True,
#             "landscape":            False,
#             "paperWidth":           8.27,     # A4 portrait (inches)
#             "paperHeight":          11.69,
#             "marginTop":            0.31,     # ≈ 8 mm
#             "marginBottom":         0.31,
#             "marginLeft":           0.31,
#             "marginRight":          0.31,

#             # Scale 0.75 → Chrome's auto-fit equivalent, fits Original +
#             # Duplicate on one A4 sheet identical to OS print-dialog output.
#             "scale":                0.75,

#             "preferCSSPageSize":    False,

#             # No browser chrome — matches the target screenshot exactly.
#             "displayHeaderFooter":  False,
#         })
#         pdf_bytes = base64.b64decode(result["data"])
#         if not pdf_bytes:
#             raise RuntimeError("CDP returned empty PDF data")
#         pdf_path.parent.mkdir(parents=True, exist_ok=True)
#         pdf_path.write_bytes(pdf_bytes)
#         return True
#     finally:
#         try:
#             await cdp.detach()
#         except Exception:
#             pass

async def _cdp_print_to_pdf(target_page: Page, pdf_path: Path) -> bool:
    """
    CDP Page.printToPDF — works in both headed and headless mode.
    Produces an A4 portrait PDF matching the target format:
      - Original + Duplicate copies both on ONE page (scale 0.75)
      - No browser header/footer (no URL, date, page numbers)
      - Clean 8mm margins
    """
    cdp = await target_page.context.new_cdp_session(target_page)
    try:
        result = await cdp.send("Page.printToPDF", {
            "printBackground":     True,
            "landscape":           False,
            "paperWidth":          8.27,    # A4 inches
            "paperHeight":         11.69,
            "marginTop":           0.31,    # ~8mm
            "marginBottom":        0.31,
            "marginLeft":          0.31,
            "marginRight":         0.31,
            "scale":               0.75,    # fits Original + Duplicate on 1 page
            "preferCSSPageSize":   False,
            "displayHeaderFooter": False,   # no URL / date / page numbers
        })
        pdf_bytes = base64.b64decode(result["data"])
        if not pdf_bytes:
            raise RuntimeError("CDP returned empty PDF")
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(pdf_bytes)
        return True
    finally:
        try:
            await cdp.detach()
        except Exception:
            pass


# async def _clean_popup_for_pdf(target_page: Page) -> None:
#     """
#     Hide portal UI chrome that renders on EVERY page (fixed/sticky positioned
#     elements like the 'Transit Pass Print' header bar and 'My Balance' widget).

#     NOTE: The PRINT button, guidelines text, HELP DESK footer, and page-setup
#     screenshot are on PAGE 2 of the document. They are excluded automatically
#     by pageRanges='1' in _cdp_print_to_pdf — no DOM manipulation needed.
#     """
#     # Part 1: CSS to hide fixed/sticky overlays that appear on every page
#     try:
#         await target_page.add_style_tag(content="""
#             /* Fixed/sticky overlays (Transit Pass Print bar, My Balance widget) */
#             *[style*='position:fixed'],
#             *[style*='position: fixed'],
#             *[style*='position:sticky'],
#             *[style*='position: sticky'] {
#                 display: none !important;
#                 visibility: hidden !important;
#             }
#             /* Page-break suppression so both passes stay on page 1 */
#             * {
#                 page-break-before: avoid !important;
#                 page-break-after:  avoid !important;
#                 page-break-inside: avoid !important;
#                 break-before:      avoid !important;
#                 break-after:       avoid !important;
#                 break-inside:      avoid !important;
#             }
#             @page { margin: 8mm; size: A4 portrait; }
#         """)
#     except Exception:
#         pass

#     # Part 2: JS to hide elements with position:fixed/sticky set via CSS class
#     # (CSS attribute selectors only catch inline style="position:fixed")
#     try:
#         await target_page.evaluate("""
#             () => {
#                 const hideEl = el => {
#                     el.style.setProperty('display',    'none',   'important');
#                     el.style.setProperty('visibility', 'hidden', 'important');
#                 };

#                 // Fixed / sticky elements (nav bar, balance widget)
#                 document.querySelectorAll('*').forEach(el => {
#                     if (el.closest('table')) return;
#                     const pos = window.getComputedStyle(el).position;
#                     if (pos === 'fixed' || pos === 'sticky') hideEl(el);
#                 });

#                 // Exact-text match for known portal UI labels
#                 const UI_LABELS = ['transit pass print', 'my balance'];
#                 document.querySelectorAll('div,span,nav,header,aside,section').forEach(el => {
#                     if (el.closest('table')) return;
#                     const ownTxt = Array.from(el.childNodes)
#                         .filter(n => n.nodeType === 3)
#                         .map(n => n.textContent.trim().toLowerCase())
#                         .join(' ');
#                     if (UI_LABELS.some(kw => ownTxt.includes(kw))) hideEl(el);
#                 });
#             }
#         """)
#     except Exception:
#         pass

# async def _clean_popup_for_pdf(target_page: Page, log_fn=None) -> None:
#     """
#     FINAL FIX:
#     Keep ONLY transit pass tables (Original + Duplicate) and signatures.
#     Remove EVERYTHING else (header, footer, print button, printer guidelines).
#     Iterates through all frames (top-level + nested iframes) to handle nested documents.
#     Runs the cleanup continually every 100ms using setInterval to guarantee late-loaded elements are instantly neutralized.
#     Uses leaf-node unconditional targeting to bypass layout wrapper table protection.
#     """
#     for frame in target_page.frames:
#         try:
#             await frame.evaluate("""
#                 () => {
#                     const runCleanup = () => {
#                         const hideEl = el => {
#                             try {
#                                 if (!el) return;
#                                 el.style.setProperty('display', 'none', 'important');
#                                 el.style.setProperty('visibility', 'hidden', 'important');
#                                 el.style.setProperty('height', '0', 'important');
#                                 el.style.setProperty('padding', '0', 'important');
#                                 el.style.setProperty('margin', '0', 'important');
#                             } catch(e) {}
#                         };

#                         // 1. Find the actual clean transit pass tables (must contain permit text and NO nested target tables)
#                         let tables = [];
#                         try {
#                             tables = Array.from(document.querySelectorAll('table')).filter(t => {
#                                 let txt = "";
#                                 try { txt = (t.textContent || "").toLowerCase(); } catch(e) {}
#                                 const hasPermit = txt.includes('permit no') || txt.includes('consignor') || txt.includes('stationery');
#                                 if (!hasPermit) return false;

#                                 // Check if there is a nested inner table that ALSO contains permit text (indicates this is a layout table)
#                                 const innerTables = Array.from(t.querySelectorAll('table'));
#                                 const hasTargetInnerTable = innerTables.some(sub => {
#                                     let subTxt = "";
#                                     try { subTxt = (sub.textContent || "").toLowerCase(); } catch(e) {}
#                                     return subTxt.includes('permit no') || subTxt.includes('consignor') || subTxt.includes('stationery');
#                                 });
#                                 return !hasTargetInnerTable;
#                             });
#                         } catch(e) {}

#                         // 2. Hide any other tables on the page (layout/junk tables) — protecting signature tables
#                         try {
#                             document.querySelectorAll('table').forEach(t => {
#                                 let tTxt = "";
#                                 try { tTxt = (t.textContent || "").toLowerCase(); } catch(e) {}
#                                 const isSignatureTable = tTxt.includes('signature of') || tTxt.includes('assistant director');
#                                 if (!tables.includes(t) && !isSignatureTable) {
#                                     hideEl(t);
#                                 }
#                             });
#                         } catch(e) {}

#                         // 3. Walk siblings of valid tables and hide them
#                         try {
#                             if (tables.length > 0) {
#                                 const firstTable = tables[0];
#                                 const lastTable = tables[tables.length - 1];

#                                 // Walk up from first table and hide all previous sibling subtrees (header bar, overlays)
#                                 let curr = firstTable;
#                                 coupLoop1: while (curr && curr !== document.body) {
#                                     let prev = curr.previousElementSibling;
#                                     while (prev) {
#                                         const hasValidTable = Array.from(prev.querySelectorAll('table')).some(t => tables.includes(t));
#                                         if (!hasValidTable && prev !== firstTable) {
#                                             hideEl(prev);
#                                         }
#                                         prev = prev.previousElementSibling;
#                                     }
#                                     curr = curr.parentElement;
#                                 }

#                                 // Walk up from last table and hide all following sibling subtrees (PRINT btn, setup guidelines, help desk footer) — protecting signature block
#                                 curr = lastTable;
#                                 coupLoop2: while (curr && curr !== document.body) {
#                                     let next = curr.nextElementSibling;
#                                     while (next) {
#                                         const hasValidTable = Array.from(next.querySelectorAll('table')).some(t => tables.includes(t));
                                        
#                                         // Protect signature block!
#                                         let nextTxt = "";
#                                         try { nextTxt = (next.textContent || "").toLowerCase(); } catch(e) {}
#                                         const isSig = nextTxt.includes('signature of') || nextTxt.includes('assistant director') || nextTxt.includes('signature of mdl');

#                                         if (!hasValidTable && next !== lastTable && !isSig) {
#                                             hideEl(next);
#                                         }
#                                         next = next.nextElementSibling;
#                                     }
#                                     curr = curr.parentElement;
#                                 }
#                             }
#                         } catch(e) {}

#                         // 4. Hide all print button variants based on attributes, classes, and values unconditionally
#                         try {
#                             document.querySelectorAll('input, button, a, img, div, span').forEach(el => {
#                                 let isPrint = false;
                                
#                                 // Check attributes (id, class, name, src, alt, onclick, value) for 'print' keyword
#                                 ['id', 'class', 'name', 'src', 'alt', 'onclick', 'value'].forEach(attr => {
#                                     if (el.hasAttribute(attr)) {
#                                         const val = (el.getAttribute(attr) || "").toLowerCase();
#                                         if (val.includes('print') && !val.includes('fingerprint') && !val.includes('blueprint')) {
#                                             isPrint = true;
#                                         }
#                                     }
#                                 });

#                                 // Check inner text / text content
#                                 let txt = (el.textContent || el.innerText || "").trim().toLowerCase();
#                                 if (txt === 'print' || txt === 'print transit pass' || txt === 'print transit' || txt.includes('print_btn') || txt.includes('btnprint')) {
#                                     isPrint = true;
#                                 }

#                                 if (isPrint) {
#                                     hideEl(el);
#                                 }
#                             });
#                         } catch(e) {}

#                         // 5. Hide specific elements containing junk keywords unconditionally (leaf nodes only)
#                         try {
#                             const JUNK_KEYWORDS = [
#                                 'please follow', 'guidelines for print', 'printer setup',
#                                 'page setup', 'help desk', 'helpdesk', 'itcell-dmg',
#                                 'admg-rr-mines', 'dmgtg-it-mines', '8977522600', '9740135858',
#                                 '8639718177', 'transit pass print', 'my balance'
#                             ];

#                             document.querySelectorAll('*').forEach(el => {
#                                 let tag = "";
#                                 try { tag = el.tagName.toLowerCase(); } catch(e) {}
#                                 if (!tag || ['html', 'body', 'table', 'tbody', 'tr'].includes(tag)) return;

#                                 let txt = "";
#                                 try { txt = (el.textContent || "").toLowerCase(); } catch(e) {}

#                                 if (JUNK_KEYWORDS.some(kw => txt.includes(kw))) {
#                                     // Target deepest containers / leaf nodes containing these words to prevent hiding large container divs
#                                     const children = Array.from(el.children);
#                                     const childMatches = children.some(child => {
#                                         let childTxt = "";
#                                         try { childTxt = (child.textContent || "").toLowerCase(); } catch(e) {}
#                                         return JUNK_KEYWORDS.some(kw => childTxt.includes(kw));
#                                     });
#                                     if (!childMatches) {
#                                         hideEl(el);
#                                     }
#                                 }
#                             });
#                         } catch(e) {}
#                     };

#                     // Run immediately
#                     runCleanup();

#                     // Run continually in background every 100ms to instantly neutralize late-loaded elements
#                     const intervalId = setInterval(runCleanup, 100);

#                     // Stop the interval after 15 seconds to free up memory
#                     setTimeout(() => clearInterval(intervalId), 15000);
#                 }
#             """)
#         except Exception as e:
#             if log_fn:
#                 log_fn(f"⚠️  DOM cleanup script failed in frame {frame.url}: {e}")

#         # ✅ Prevent page breaks + clean layout in this frame
#         try:
#             await frame.add_style_tag(content="""
#                 * {
#                     page-break-before: avoid !important;
#                     page-break-after:  avoid !important;
#                     page-break-inside: avoid !important;
#                     break-before:      avoid !important;
#                     break-after:       avoid !important;
#                     break-inside:      avoid !important;
#                 }

#                 @page {
#                     size: A4 portrait;
#                     margin: 8mm;
#                 }

#                 body {
#                     margin: 0 !important;
#                     padding: 0 !important;
#                     background: #ffffff !important;
#                 }
#             """)
#         except Exception:
#             pass
async def _clean_popup_for_pdf(target_page: Page, log_fn=None) -> None:
    """
    FINAL CLEAN VERSION

    Removes:
    - PRINT button
    - "Please follow guidelines"
    - "Transit Pass Print"
    - "My Balance"
    - Helpdesk footer (phones, emails)

    Keeps:
    - Transit pass tables
    - Signature section
    """

    for frame in target_page.frames:
        try:
            await frame.evaluate("""
                () => {

                    const hideEl = (el) => {
                        try {
                            el.style.setProperty('display', 'none', 'important');
                            el.style.setProperty('visibility', 'hidden', 'important');
                            el.style.setProperty('height', '0', 'important');
                            el.style.setProperty('margin', '0', 'important');
                            el.style.setProperty('padding', '0', 'important');
                        } catch(e) {}
                    };

                    // =====================================================
                    // ✅ STEP 1: Identify VALID transit pass tables
                    // =====================================================
                    let validTables = Array.from(document.querySelectorAll('table')).filter(t => {
                        let txt = (t.textContent || "").toLowerCase();
                        return (
                            txt.includes('permit no') ||
                            txt.includes('consignor') ||
                            txt.includes('stationery')
                        );
                    });

                    // =====================================================
                    // ✅ STEP 2: Hide all other tables (except signatures)
                    // =====================================================
                    document.querySelectorAll('table').forEach(t => {
                        let txt = (t.textContent || "").toLowerCase();

                        const isSignature =
                            txt.includes('signature of') ||
                            txt.includes('assistant director');

                        if (!validTables.includes(t) && !isSignature) {
                            hideEl(t);
                        }
                    });

                    // =====================================================
                    // 🔥 STEP 3: REMOVE PRINT BUTTON (ALL TYPES)
                    // =====================================================
                    document.querySelectorAll('input, button, a').forEach(el => {
                        let txt = (el.textContent || el.value || "").toLowerCase();

                        if (
                            txt.includes('print') &&
                            !txt.includes('fingerprint') &&
                            !txt.includes('blueprint')
                        ) {
                            el.remove(); // HARD REMOVE
                        }
                    });

                    // =====================================================
                    // 🔥 STEP 4: REMOVE TEXT BLOCKS (MAIN FIX)
                    // =====================================================
                    document.querySelectorAll('*').forEach(el => {
                        let txt = (el.textContent || "").toLowerCase();

                        const isJunk =
                            txt.includes('please follow the guidelines') ||
                            txt.includes('printer setup') ||
                            txt.includes('transit pass print') ||
                            txt.includes('my balance') ||
                            txt.includes('help desk') ||
                            txt.includes('telangana.gov.in') ||
                            txt.includes('dmgtg-it-mines') ||
                            txt.includes('admg-rr-mines') ||
                            txt.includes('8977522600') ||
                            txt.includes('9740135858') ||
                            txt.includes('8639718177');

                        // ✅ remove only leaf nodes (safe)
                        if (isJunk && el.children.length === 0) {
                            el.remove();
                        }
                    });

                    // =====================================================
                    // 🔥 STEP 5: REMOVE EMPTY CONTAINERS (cleanup)
                    // =====================================================
                    document.querySelectorAll('div, span, p').forEach(el => {
                        if (el.innerText.trim() === "") {
                            el.remove();
                        }
                    });

                }
            """)

        except Exception as e:
            if log_fn:
                log_fn(f"⚠️ Cleanup failed in frame: {e}")

        # =====================================================
        # ✅ FINAL STYLE FIX (important for clean PDF)
        # =====================================================
        try:
            await frame.add_style_tag(content="""
                * {
                    page-break-before: avoid !important;
                    page-break-after:  avoid !important;
                    page-break-inside: avoid !important;
                }

                @page {
                    size: A4 portrait;
                    margin: 8mm;
                }

                body {
                    margin: 0 !important;
                    padding: 0 !important;
                    background: white !important;
                }
            """)
        except Exception:
            pass

# async def capture_pdf_from_print(
#     page: Page,
#     context: BrowserContext,
#     print_btn_selectors: list[str],
#     pdf_path: Path,
#     log_fn,
# ) -> bool:
#     """
#     PDF-save flow (dialog-free)
#     ───────────────────────────
#     1. Click "PRINT TRANSIT PASS" on the main form → transit pass popup opens.
#     2. Wait for the popup page to fully load (networkidle + settle).
#        window.print() is already suppressed via context-level init script,
#        so no OS dialog can appear regardless of what the page JS does.
#     3. Clean the popup (hide PRINT button, guidelines, page-break rules).
#     4. Use CDP Page.printToPDF to save directly to pdf_path — no dialogs.
#     5. Close popup.
    
#     NOTE: We intentionally do NOT click the in-page PRINT button.
#     The page is fully rendered after networkidle; clicking PRINT only
#     triggers window.print() which we suppress anyway, so it adds no value
#     and risks a timing race that could expose the OS dialog.
#     """
#     pdf_path.parent.mkdir(parents=True, exist_ok=True)

#     # ── Step 1: find "PRINT TRANSIT PASS" button on the main form ────────────
#     print_sel = await try_selectors(page, print_btn_selectors, timeout=8000)
#     if not print_sel:
#         log_fn("⚠️  'Print Transit Pass' button not found.")
#         return False

#     log_fn(f"🖨️  'Print Transit Pass' found [{print_sel}] — clicking…")

#     popup: Optional[Page] = None
#     try:
#         # ── Step 2: click → expect popup ─────────────────────────────────────────
#         try:
#             async with context.expect_page(timeout=14_000) as new_page_info:
#                 await page.click(print_sel)
#             popup = await new_page_info.value
#             log_fn("📄 Transit pass popup opened.")
#         except Exception as e:
#             log_fn(f"⚠️  No popup appeared after clicking Print Transit Pass: {e}")
#             # Fallback: try CDP on the current page (e.g. same-tab navigation)
#             log_fn("🔄 Attempting CDP on current page as fallback…")
#             try:
#                 await _cdp_print_to_pdf(page, pdf_path)
#                 log_fn(f"✅ PDF saved (current-page CDP fallback) → {pdf_path}")
#                 return True
#             except Exception as e2:
#                 log_fn(f"❌ Current-page CDP fallback failed: {e2}")
#                 return False

#         # ── Step 3: wait for popup to fully load ─────────────────────────────
#         log_fn("   ⏳ Waiting for transit pass content to load…")
#         try:
#             await popup.wait_for_load_state("networkidle", timeout=12_000)
#         except Exception:
#             try:
#                 await popup.wait_for_load_state("domcontentloaded", timeout=6_000)
#             except Exception:
#                 pass

#         # 🎯 Dynamic load polling: Wait up to 10s for the transit pass table to load inside any frame
#         log_fn("   ⏳ Polling frames for transit pass tables to appear…")
#         table_found = False
#         for polling_idx in range(20):  # 20 * 500ms = 10s
#             for frame in popup.frames:
#                 try:
#                     has_table = await frame.evaluate("""
#                         () => {
#                             const tables = Array.from(document.querySelectorAll('table'));
#                             return tables.some(t => {
#                                 const txt = (t.textContent || "").toLowerCase();
#                                 return txt.includes('permit no') || txt.includes('consignor') || txt.includes('stationery');
#                             });
#                         }
#                     """)
#                     if has_table:
#                         table_found = True
#                         break
#                 except Exception:
#                     pass
#             if table_found:
#                 break
#             await popup.wait_for_timeout(500)

#         if table_found:
#             log_fn("   🎯 Transit pass tables detected in DOM!")
#         else:
#             log_fn("   ⚠️  Transit pass tables not detected, cleaning up layout anyway…")

#         # Extra settle — barcodes, fonts, images
#         await popup.wait_for_timeout(1000)

#         # ── Step 4: belt-and-suspenders print suppression ─────────────────────
#         # The context init script already suppressed window.print() before any
#         # page JS ran. This re-applies it in case the page overwrote it.
#         try:
#             await popup.evaluate(
#                 "window.print = function() { window.__printSuppressed = true; };"
#                 "window.onbeforeprint = null; window.onafterprint = null;"
#             )
#         except Exception:
#             pass

#         # ── Step 5: Clean popup — hide PRINT btn, guidelines, fix page breaks ─
#         log_fn("   🧹 Cleaning popup (isolating transit pass range)…")
#         await _clean_popup_for_pdf(popup, log_fn)
#         await popup.wait_for_timeout(300)
        
#         # Apply cleanup twice to handle any dynamic ASP.NET DOM re-renderings
#         await _clean_popup_for_pdf(popup, log_fn)
#         await popup.wait_for_timeout(300)

#         # ── Step 6: CDP Page.printToPDF → save directly — NO OS dialog ───────
#         log_fn(f"   💾 Saving PDF → {pdf_path.name}")
#         try:
#             await _cdp_print_to_pdf(popup, pdf_path)
#             log_fn(f"✅ PDF saved → {pdf_path}")
#             await popup.close()
#             return True
#         except Exception as cdp_err:
#             log_fn(f"⚠️  CDP PDF save failed: {cdp_err}")

#         # ── Fallback: page.pdf() ──────────────────────────────────────────────
#         try:
#             await popup.pdf(
#                 path=str(pdf_path), format="A4", print_background=True,
#                 margin={"top": "8mm", "bottom": "8mm",
#                         "left": "8mm",  "right": "8mm"},
#             )
#             log_fn(f"✅ PDF saved (page.pdf fallback) → {pdf_path}")
#             await popup.close()
#             return True
#         except Exception as pdf_err:
#             log_fn(f"⚠️  page.pdf() fallback failed: {pdf_err}")

#         # ── Last resort: full-page screenshot ────────────────────────────────
#         try:
#             png = pdf_path.with_suffix(".png")
#             await popup.screenshot(path=str(png), full_page=True)
#             log_fn(f"📸 Saved PNG (all PDF methods failed) → {png}")
#         except Exception as ss_err:
#             log_fn(f"⚠️  Screenshot also failed: {ss_err}")

#         await popup.close()
#         return False

#     except Exception as err:
#         log_fn(f"❌ Unexpected error during PDF capture: {err}")
#         try:
#             await popup.close()
#         except Exception:
#             pass
#         return False

async def _handle_os_print_dialog(pdf_path: Path, log_fn) -> bool:
    """
    After window.print() opens Chrome's print dialog, automate:
      1. Wait for Chrome's print preview to load and click 'Save'.
      2. Detect the OS Save As dialog using standard Win32 class '#32770'.
      3. Paste full path and finalize saving.
    """
    import asyncio, subprocess, time, ctypes

    def _clip(text: str):
        """Put text on Windows clipboard via pyperclip (fast) or PowerShell fallback."""
        try:
            import pyperclip
            pyperclip.copy(text)
        except Exception:
            safe = text.replace("'", "''")
            subprocess.run(
                ["powershell", "-command", f"Set-Clipboard -Value '{safe}'"],
                capture_output=True, timeout=5,
            )

    def get_foreground_window_info():
        """Returns the title, class name, and hwnd of the current active window."""
        try:
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            title_len = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
            title_buff = ctypes.create_unicode_buffer(title_len + 1)
            ctypes.windll.user32.GetWindowTextW(hwnd, title_buff, title_len + 1)
            
            class_buff = ctypes.create_unicode_buffer(256)
            ctypes.windll.user32.GetClassNameW(hwnd, class_buff, 256)
            return title_buff.value, class_buff.value, hwnd
        except Exception:
            return "", "", None

    def find_chrome_print_window():
        """Finds the visible Chrome window handle, prioritizing one with 'print' in its title."""
        hwnd_target = None
        
        def enum_windows_callback(hwnd, lParam):
            nonlocal hwnd_target
            class_name = ctypes.create_unicode_buffer(256)
            ctypes.windll.user32.GetClassNameW(hwnd, class_name, 256)
            
            if class_name.value == "Chrome_WidgetWin_1":
                if ctypes.windll.user32.IsWindowVisible(hwnd):
                    title = ctypes.create_unicode_buffer(512)
                    ctypes.windll.user32.GetWindowTextW(hwnd, title, 512)
                    t_val = title.value.lower()
                    if "print" in t_val:
                        hwnd_target = hwnd
                        return False  # Stop enumeration
                    elif hwnd_target is None:
                        hwnd_target = hwnd
            return True  # Continue enumeration
            
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_int, ctypes.c_int)
        ctypes.windll.user32.EnumWindows(WNDENUMPROC(enum_windows_callback), 0)
        return hwnd_target

    def focus_chrome_window():
        """Forces the Chrome browser window to gain foreground focus, only if a Chrome window is not already active."""
        try:
            # Check current active window info
            title, class_name, active_hwnd = get_foreground_window_info()
            if class_name == "Chrome_WidgetWin_1":
                # Chrome is already in the foreground! Do not steal or shift focus.
                return
                
            hwnd = find_chrome_print_window()
            if hwnd:
                ctypes.windll.user32.BringWindowToTop(hwnd)
                ctypes.windll.user32.ShowWindow(hwnd, 5) # SW_SHOW = 5
                ctypes.windll.user32.SetForegroundWindow(hwnd)
                # Alt tap key sequence to force Windows to allow SetForegroundWindow
                ctypes.windll.user32.keybd_event(0x12, 0, 0, 0) # Alt down
                ctypes.windll.user32.keybd_event(0x12, 0, 0x0002, 0) # Alt up
                ctypes.windll.user32.SetForegroundWindow(hwnd)
        except Exception:
            pass

    def focus_save_dialog(hwnd=None):
        """Forces the '#32770' Save As dialog window to gain foreground focus."""
        try:
            if not hwnd:
                hwnd = ctypes.windll.user32.FindWindowW("#32770", None)
            if hwnd:
                ctypes.windll.user32.BringWindowToTop(hwnd)
                ctypes.windll.user32.ShowWindow(hwnd, 5) # SW_SHOW = 5
                ctypes.windll.user32.SetForegroundWindow(hwnd)
                # Alt tap key sequence
                ctypes.windll.user32.keybd_event(0x12, 0, 0, 0)
                ctypes.windll.user32.keybd_event(0x12, 0, 0x0002, 0)
                ctypes.windll.user32.SetForegroundWindow(hwnd)
        except Exception:
            pass

    # Check if pyautogui is available
    pyautogui_available = False
    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui_available = True
    except ImportError:
        pass

    # ctypes fallback helpers
    VK = {"ENTER": 0x0D, "CTRL": 0x11, "A": 0x41, "V": 0x56}
    UP = 0x0002
    def dn(k): ctypes.windll.user32.keybd_event(k, 0, 0,  0); time.sleep(0.05)
    def up(k): ctypes.windll.user32.keybd_event(k, 0, UP, 0); time.sleep(0.05)
    def key(*ks):
        for k in ks: dn(k)
        for k in reversed(ks): up(k)

    log_fn("   ⏳ Focus Chrome and wait for Save As dialog...")
    focus_chrome_window()
    await asyncio.sleep(0.5)
    
    # ── Wait/Detect Save As Dialog Loop ──────────────────────────────────────
    dialog_opened = False
    save_dialog_hwnd = None
    
    # Check for up to 10 seconds (20 checks of 0.5s)
    for attempt in range(1, 21):
        title, class_name, hwnd = get_foreground_window_info()
        
        # Windows standard dialog class is '#32770'
        # Or title contains 'Save' / 'Save As' / 'Save Print Output As'
        if class_name == "#32770" or "save" in title.lower():
            dialog_opened = True
            save_dialog_hwnd = hwnd
            log_fn(f"   ✓ Save As dialog detected: '{title}' ({class_name})")
            break
            
        # Try to trigger the Print Preview Save button by pressing Enter
        # Press Enter every second (attempts 3, 5, 7, 9, 11, 13, 15, 17, 19) to ensure focus-registration
        if attempt >= 3 and attempt % 2 == 1:
            log_fn(f"   🖨️ Sending Enter to Chrome print window (attempt {attempt})...")
            focus_chrome_window()
            await asyncio.sleep(0.15)
            if pyautogui_available:
                pyautogui.press("enter")
            else:
                key(VK["ENTER"])
                
        await asyncio.sleep(0.5)

    if not dialog_opened:
        log_fn("   ❌ Save As dialog did not open/focus after 10 seconds.")
        return False

    # Force focus the Save As dialog window
    focus_save_dialog(save_dialog_hwnd)
    await asyncio.sleep(0.5)

    # ── Set File Path & Save ────────────────────────────────────────────────
    log_fn("   ✍️ Writing file path to Save As dialog...")
    
    path_written = False
    if save_dialog_hwnd:
        try:
            # Locate the Edit child control inside the Save As dialog recursively
            hwnd_edit = None
            def enum_child_proc(hwnd_child, lParam):
                nonlocal hwnd_edit
                c_name = ctypes.create_unicode_buffer(256)
                ctypes.windll.user32.GetClassNameW(hwnd_child, c_name, 256)
                if c_name.value == "Edit":
                    hwnd_edit = hwnd_child
                    return False  # Stop enumeration
                return True
                
            WNDENUMPROC_CHILD = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_int, ctypes.c_int)
            ctypes.windll.user32.EnumChildWindows(save_dialog_hwnd, WNDENUMPROC_CHILD(enum_child_proc), 0)
            
            if hwnd_edit:
                WM_SETTEXT = 0x000C
                ctypes.windll.user32.SendMessageW(hwnd_edit, WM_SETTEXT, 0, str(pdf_path))
                path_written = True
                log_fn("   ✓ Path set directly via Win32 SendMessage.")
        except Exception as ex:
            log_fn(f"   ⚠️ Direct Win32 path injection failed: {ex}")

    # Fallback to copy-paste if direct injection did not execute successfully
    if not path_written:
        log_fn("   🔄 Falling back to clipboard copy-paste sequence...")
        _clip(str(pdf_path))
        focus_save_dialog(save_dialog_hwnd)
        await asyncio.sleep(0.2)
        if pyautogui_available:
            pyautogui.hotkey("ctrl", "a")
            await asyncio.sleep(0.3)
            pyautogui.hotkey("ctrl", "v")
            await asyncio.sleep(0.4)
        else:
            key(VK["CTRL"], VK["A"])
            await asyncio.sleep(0.3)
            key(VK["CTRL"], VK["V"])
            await asyncio.sleep(0.4)

    # Press Enter to finalize saving the file
    focus_save_dialog(save_dialog_hwnd)
    await asyncio.sleep(0.1)
    if pyautogui_available:
        pyautogui.press("enter")
    else:
        key(VK["ENTER"])

    # ── Wait for dialog to close (confirms file is saved) ───────────────────
    log_fn("   ⏳ Finalizing save operations...")
    for _ in range(12):
        await asyncio.sleep(0.5)
        title, class_name, hwnd = get_foreground_window_info()
        if class_name != "#32770" and "save" not in title.lower():
            # Wait another 0.5s for final disk write to complete
            await asyncio.sleep(0.5)
            # Check if file exists on disk
            if pdf_path.exists():
                log_fn(f"   ✅ Saved successfully → {pdf_path.name}")
                return True
            else:
                log_fn("   ⚠️ Save As dialog closed, but file not found on disk yet...")

    if pdf_path.exists():
        log_fn(f"   ✅ File verified on disk → {pdf_path.name}")
        return True
        
    log_fn("   ❌ File save failed or was canceled.")
    return False


async def capture_pdf_from_print(
    page: Page,
    context: BrowserContext,
    print_btn_selectors: list[str],
    pdf_path: Path,
    log_fn,
    compact: bool = False,
) -> bool:
    """
    Fully automated PDF save using CDP Page.printToPDF — no OS dialogs needed.
      1. Click 'PRINT TRANSIT PASS' → transit pass page opens in a new tab
      2. Clean DOM to show only the PrintContent div
      3. Inject base tag to fix relative logo/image paths
      4. Re-render barcodes using local $Barcode library
      5. Use CDP Page.printToPDF to save directly to pdf_path

    compact=True  → Govt. Royalty mode: aggressive CSS compression + smaller
                    scale so both Original and Duplicate fit on ONE A4 page.
    """
    pdf_path.parent.mkdir(parents=True, exist_ok=True)

    # ── Step 1: Find & click "PRINT TRANSIT PASS" on the form ────────────────
    print_sel = await try_selectors(page, print_btn_selectors, timeout=8000)
    if not print_sel:
        log_fn("⚠️ 'Print Transit Pass' button not found")
        return False

    log_fn("🖨️ Opening Transit Pass page...")
    
    popup = None
    try:
        async with context.expect_page(timeout=25000) as new_page_info:
            submitted = await page.evaluate(f"""
                (sel) => {{
                    const form = document.forms[0];
                    if (!form) return false;
                    const btn = document.querySelector(sel);
                    if (!btn) return false;
                    
                    const origTarget = form.target;
                    form.target = '_blank';
                    
                    // Trigger client side validation if exists
                    if (typeof Page_ClientValidate === 'function') {{
                        if (!Page_ClientValidate()) {{
                            form.target = origTarget || '';
                            return false;
                        }}
                    }}
                    
                    // Create temporary input to carry the submit button's name & value
                    const tempInput = document.createElement('input');
                    tempInput.type = 'hidden';
                    tempInput.name = btn.name || btn.id || 'btnPrintTP';
                    tempInput.value = btn.value || 'Print Transit Pass';
                    tempInput.id = 'temp_print_trigger';
                    form.appendChild(tempInput);
                    
                    // Set __EVENTTARGET if applicable
                    const evTarget = form.elements['__EVENTTARGET'];
                    const origEvTarget = evTarget ? evTarget.value : '';
                    if (evTarget) {{
                        if (btn.name) {{
                            evTarget.value = btn.name;
                        }} else if (btn.id) {{
                            evTarget.value = btn.id.replace(/_/g, '$');
                        }}
                    }}
                    
                    form.submit();
                    
                    // Revert form target and clean up after submission
                    setTimeout(() => {{
                        form.target = origTarget || '';
                        const el = document.getElementById('temp_print_trigger');
                        if (el) el.remove();
                        if (evTarget) evTarget.value = origEvTarget;
                    }}, 1000);
                    
                    return true;
                }}
            """, print_sel)
            
            if not submitted:
                raise RuntimeError("JS evaluation could not submit form (missing form/button or validation failed).")
                
        popup = await new_page_info.value
        log_fn("📄 Transit pass opened in new tab.")
    except Exception as e:
        log_fn(f"❌ Failed to open transit pass in new tab: {e}")
        return False

    # ── Maximize / reposition the popup so it is visible to the user ──────────
    # The form submit with target='_blank' may open a tiny window in the
    # bottom-left corner. We resize and centre it immediately after capture.
    try:
        await popup.bring_to_front()
        await popup.evaluate("""
            () => {
                try {
                    const sw = window.screen.availWidth  || 1280;
                    const sh = window.screen.availHeight || 800;
                    const w  = Math.min(1280, sw);
                    const h  = Math.min(900,  sh);
                    const x  = Math.round((sw - w) / 2);
                    const y  = Math.round((sh - h) / 2);
                    window.resizeTo(w, h);
                    window.moveTo(x, y);
                } catch (e) { /* cross-origin restrictions — ignore */ }
            }
        """)
    except Exception:
        pass  # Non-critical — PDF generation proceeds regardless

    # ── Step 2: Wait for transit pass to fully render ─────────────────────────
    # Smart wait: poll for the PrintContent div or a permit table instead of blind waits
    try:
        await popup.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception:
        pass
    # Poll up to 8s for transit pass content (permit table) to appear
    content_ready = False
    for _ in range(16):  # 16 × 500ms = 8s max
        try:
            found = await popup.evaluate("""
                () => {
                    const div = document.getElementById('PrintContent');
                    if (div && div.textContent.trim().length > 50) return true;
                    const tables = Array.from(document.querySelectorAll('table'));
                    return tables.some(t => (t.textContent || '').toLowerCase().includes('permit no'));
                }
            """)
            if found:
                content_ready = True
                break
        except Exception:
            pass
        await popup.wait_for_timeout(500)
    if not content_ready:
        await popup.wait_for_timeout(1000)  # brief grace if content never detected

    # ── Step 3: Inject DOM cleanup + base tag + barcode rendering + PDF CSS ───
    log_fn("🔧 Preparing transit pass for PDF generation...")
    tp_pdf_css = """
/* Color preservation & white page background */
* {
    -webkit-print-color-adjust: exact !important;
    print-color-adjust: exact !important;
    font-family: 'Times New Roman', Times, serif !important;
}
body { background: white !important; margin: 0; padding: 0; }

/* Header block: ASSISTANT DIRECTOR / TRANSIT PASS / Stationery No */
.tp-header-cell {
    font-family: 'Times New Roman', Times, serif !important;
    font-weight: 700 !important;
    font-size: 14.5px !important;
    line-height: 20px !important;
    color: #000000 !important;
}

/* Barcode & Date/Time of Dispatch row */
.tp-barcode-cell {
    width: 34% !important;
    padding: 2px 6px 3px 6px !important;
    border-bottom: 1px solid #555555 !important;
}
.tp-dispatch-time {
    width: 66% !important;
    font-size: 11.5px !important;
    font-weight: 700 !important;
    padding: 2px 6px 3px 6px !important;
    border-bottom: 1px solid #555555 !important;
    color: #000000 !important;
    text-align: right !important;
}
img#Topbarcode, img#Bottombarcode {
    display: block !important;
    width: 225px !important;
    height: 32px !important;
    max-width: 100% !important;
    margin: 1px 0 !important;
}
#Topbarcode, #Bottombarcode,
[id*="barcode"], [id*="Barcode"],
[class*="barcode"], [class*="Barcode"] {
    overflow: visible !important;
}
#Topbarcode svg, #Bottombarcode svg,
[id*="barcode"] svg, [id*="Barcode"] svg,
[class*="barcode"] svg, [class*="Barcode"] svg {
    display: block !important;
    width: 225px !important;
    height: 34px !important;
    min-height: 34px !important;
}

/* Data table borders, padding, regular labels, bold readable values */
table[style*="border: 1px"] {
    width: 100% !important;
    border: 1px solid #555555 !important;
    border-collapse: collapse !important;
}
.tp-label-cell {
    font-family: 'Times New Roman', Times, serif !important;
    font-weight: 400 !important;
    font-size: 12px !important;
    line-height: 1.2 !important;
    padding: 2px 10px !important;
    height: 20px !important;
    color: #000000 !important;
    border-right: 1px solid #666666 !important;
    border-bottom: 1px solid #666666 !important;
}
.tp-value-cell, .tp-value-cell span {
    font-family: 'Times New Roman', Times, serif !important;
    font-weight: 700 !important;
    font-size: 12px !important;
    line-height: 1.2 !important;
    color: #000000 !important;
}
.tp-value-cell {
    padding: 2px 10px !important;
    height: 20px !important;
    border-right: 1px solid #666666 !important;
    border-bottom: 1px solid #666666 !important;
}

/* Notes / validity lines */
.tp-note-cell {
    font-family: 'Times New Roman', Times, serif !important;
    font-weight: 700 !important;
    font-size: 11.5px !important;
    line-height: 1.3 !important;
    padding: 1px 6px !important;
}
.tp-note-secondary {
    font-weight: 400 !important;
}

/* Signature section labels */
#ContentPlaceHolder1_Div1, #ContentPlaceHolder1_Div2,
td strong, td b,
.signature, [class*="signature"], [class*="sign"] {
    font-family: 'Times New Roman', Times, serif !important;
    font-size: 12px !important;
    font-weight: 700 !important;
    color: #000000 !important;
}

/* Single-page scaling & A4 page size */
#PrintContent { zoom: 0.87 !important; max-height: 100% !important; page-break-inside: avoid !important; }
@page { size: A4 portrait; margin: 0.45in 0.14in 0.14in 0.14in !important; }
"""

    tp_dom_tagger_js = """
() => {
    const root = document.getElementById('PrintContent') || document.body;
    if (!root) return;

    // Ensure border:1px tables without space still match table[style*="border: 1px"]
    root.querySelectorAll('table').forEach(t => {
        const st = (t.getAttribute('style') || '').toLowerCase();
        if (st.includes('border:1px') && !st.includes('border: 1px')) {
            t.style.width = '100%';
            t.style.border = '1px solid #555555';
            t.style.borderCollapse = 'collapse';
        }
    });

    // 1. Tag barcode & dispatch time cells
    root.querySelectorAll('#Topbarcode, #Bottombarcode, [id*="barcode"], [id*="Barcode"]').forEach(bc => {
        const bcTd = bc.closest('td');
        if (!bcTd) return;
        bcTd.classList.add('tp-barcode-cell');
        const tr = bcTd.parentElement;
        if (tr && tr.tagName === 'TR') {
            Array.from(tr.children).forEach(cell => {
                if ((cell.tagName === 'TD' || cell.tagName === 'TH') && cell !== bcTd) {
                    cell.classList.add('tp-dispatch-time');
                }
            });
        }
    });

    // 2. Tag header cells (ASSISTANT DIRECTOR / TRANSIT PASS / Stationery No)
    root.querySelectorAll('td').forEach(td => {
        if (td.querySelector('table')) return;
        if (td.classList.contains('tp-barcode-cell') || td.classList.contains('tp-dispatch-time')) return;
        const txt = (td.textContent || '').trim().toLowerCase();
        if (!txt) return;
        const isNoteOrSigOrLabel = txt.includes('valid') || txt.includes('hours') || txt.includes('note') ||
                                   txt.includes('signature') || txt.includes('lease holder') ||
                                   txt.includes('driver') || txt.includes('dispatch') ||
                                   txt.includes('transit pass no') || txt.includes('transit form no');
        if (isNoteOrSigOrLabel) return;
        const parentTable = td.closest('table');
        const pStyle = parentTable ? (parentTable.getAttribute('style') || '').toLowerCase() : '';
        const inBorderedDataTable = pStyle.includes('border: 1px') || pStyle.includes('border:1px') ||
                                    (parentTable && parentTable.getAttribute('border') === '1');
        const isCenteredOrSpanning = td.colSpan > 1 || (td.getAttribute('align') || '').toLowerCase() === 'center';
        if (inBorderedDataTable && !isCenteredOrSpanning) return;
        if (
            txt.includes('assistant director') ||
            txt.includes('transit pass') ||
            txt.includes('transit form') ||
            txt.includes('stationery') ||
            txt.includes('stationary') ||
            txt === 'original' ||
            txt === 'duplicate'
        ) {
            td.classList.add('tp-header-cell');
        }
    });

    // 3. Tag note / validity lines
    root.querySelectorAll('td').forEach(td => {
        if (td.querySelector('table')) return;
        if (td.classList.contains('tp-header-cell') || td.classList.contains('tp-barcode-cell') || td.classList.contains('tp-dispatch-time')) return;
        const txt = (td.textContent || '').trim().toLowerCase();
        if (!txt) return;
        if (txt.includes('signature') || txt.includes('lease holder')) return;
        const tr = td.parentElement;
        const rowCells = tr ? Array.from(tr.children).filter(c => c.tagName === 'TD' || c.tagName === 'TH') : [];
        const isSingleColOrSpanning = rowCells.length === 1 || td.colSpan >= 2;
        const hasRed = !!td.querySelector('font[color="red"], [style*="color:red"], [style*="color: red"], [style*="#ff0000"]') ||
                       ((td.getAttribute('style') || '').toLowerCase().includes('red'));
        const isNoteText = /^note\\b/.test(txt) || txt.includes('note:') || txt.includes('note :') ||
                           txt.includes('valid for') || txt.includes('is valid') || txt.includes('hours from') ||
                           txt.includes('transit pass is') || txt.includes('duplicate copy') ||
                           (isSingleColOrSpanning && (txt.includes('check post') || txt.includes('checkpost') || txt.includes('vehicle carrying')));
        if (hasRed || isNoteText) {
            td.classList.add('tp-note-cell');
            if (!hasRed && !/^note\\b/.test(txt) && !txt.includes('note:') && !txt.includes('note :')) {
                td.classList.add('tp-note-secondary');
            }
        }
    });

    // 4. Tag data table label & value cells
    root.querySelectorAll('table').forEach(table => {
        if (table.querySelector('table')) return;
        const tTxt = (table.textContent || '').toLowerCase();
        const st = (table.getAttribute('style') || '').toLowerCase();
        const isDataTable = st.includes('border: 1px') || st.includes('border:1px') ||
                            table.getAttribute('border') === '1' ||
                            tTxt.includes('permit no') || tTxt.includes('consignor') ||
                            tTxt.includes('vehicle') || tTxt.includes('mineral');
        if (!isDataTable) return;

        table.querySelectorAll('tr').forEach(tr => {
            if (tr.querySelector('table')) return;
            const cells = Array.from(tr.children).filter(c => c.tagName === 'TD' || c.tagName === 'TH');
            if (cells.length < 2) return;
            if (cells.some(c =>
                c.classList.contains('tp-barcode-cell') ||
                c.classList.contains('tp-dispatch-time') ||
                c.classList.contains('tp-header-cell') ||
                c.classList.contains('tp-note-cell')
            )) return;

            let expectLabel = true;
            cells.forEach(cell => {
                if (cell.classList.contains('tp-label-cell') || cell.classList.contains('tp-value-cell')) return;
                const cTxt = (cell.textContent || '').trim();
                if (cTxt === ':') {
                    cell.classList.add('tp-label-cell');
                    return;
                }
                const hasBoundSpan = !!cell.querySelector('span[id*="lbl_"], span[id*="Lbl"], span[id*="lbl"]');
                if (hasBoundSpan) {
                    cell.classList.add('tp-value-cell');
                    expectLabel = true;
                } else if (cTxt.endsWith(':')) {
                    cell.classList.add('tp-label-cell');
                    expectLabel = false;
                } else if (expectLabel) {
                    cell.classList.add('tp-label-cell');
                    expectLabel = false;
                } else {
                    cell.classList.add('tp-value-cell');
                    expectLabel = true;
                }
            });
        });
    });

    // 5. Push Duplicate section down so it fits cleanly below the middle heading on the Royalty form
    if (!root.querySelector('[data-dup-padded="1"]')) {
        const headerCells = Array.from(root.querySelectorAll('.tp-header-cell, td'));
        let dupAnchor = headerCells.find(td => {
            if (td.querySelector('table')) return false;
            const t = (td.textContent || '').trim().toLowerCase();
            return t.includes('duplicate') && !t.includes('duplicate copy') && !t.includes('note') && !t.includes('retain');
        });
        if (!dupAnchor) {
            const adCells = headerCells.filter(td => {
                if (td.querySelector('table')) return false;
                return (td.textContent || '').toLowerCase().includes('assistant director');
            });
            if (adCells.length >= 2) dupAnchor = adCells[1];
        }
        if (!dupAnchor) {
            const tpCells = headerCells.filter(td => {
                if (td.querySelector('table')) return false;
                const t = (td.textContent || '').toLowerCase();
                return (t.includes('transit pass') || t.includes('transit form')) &&
                       !t.includes('transit pass no') && !t.includes('transit form no');
            });
            if (tpCells.length >= 2) dupAnchor = tpCells[1];
        }
        if (!dupAnchor) {
            dupAnchor = root.querySelector('#Bottombarcode');
        }
        if (dupAnchor) {
            let target = dupAnchor;
            while (
                target.parentElement &&
                target.parentElement !== root &&
                target.parentElement !== document.body &&
                !target.parentElement.querySelector('#Topbarcode')
            ) {
                target = target.parentElement;
            }
            if (target !== root && target !== document.body && !target.querySelector('#Topbarcode')) {
                const dupOffset = '80px';
                if (target.tagName === 'TR') {
                    Array.from(target.children).forEach(c => {
                        c.style.setProperty('padding-top', dupOffset, 'important');
                    });
                } else if (target.tagName === 'TABLE') {
                    target.style.setProperty('margin-top', dupOffset, 'important');
                } else {
                    target.style.setProperty('padding-top', dupOffset, 'important');
                }
                target.setAttribute('data-dup-padded', '1');
            }
        }
    }
}
"""

    for frame in popup.frames:
        try:
            await frame.evaluate("""
                ({ cssText }) => {
                    // Find the print content container robustly
                    let printDiv = document.getElementById("PrintContent") || 
                                   document.getElementById("printContent") || 
                                   document.querySelector("[id*='PrintContent']");
                    
                    if (!printDiv) {
                        // Fallback: search for the table containing permit/transit info and use its parent
                        const tables = Array.from(document.querySelectorAll("table"));
                        const matchTable = tables.find(t => t.textContent && (
                            t.textContent.toLowerCase().includes("assistant director") ||
                            t.textContent.toLowerCase().includes("transit pass") ||
                            t.textContent.toLowerCase().includes("transit form")
                        ));
                        if (matchTable) {
                            printDiv = matchTable.parentElement;
                        }
                    }

                    if (!printDiv) return;
                    const printContent = printDiv.innerHTML;

                    // Replace entire body with only the transit pass content
                    document.body.innerHTML =
                        '<div id="PrintContent" style="color:black;">'
                        + printContent +
                        '</div>';

                    // Inject <base> tag so relative paths (../Images/tslogo.png) resolve
                    // correctly to the live portal URL over HTTPS
                    let base = document.querySelector("base");
                    if (!base) {
                        base = document.createElement("base");
                        document.head.appendChild(base);
                    }
                    // Dynamically set base href to current folder
                    let loc = window.location.href;
                    base.href = loc.substring(0, loc.lastIndexOf('/') + 1);

                    // Inject PDF formatting CSS
                    let style = document.getElementById("tp-pdf-format-style");
                    if (!style) {
                        style = document.createElement("style");
                        style.id = "tp-pdf-format-style";
                        document.head.appendChild(style);
                    }
                    style.textContent = cssText;

                    // Re-render barcodes using the portal's local $Barcode library
                    try {
                        if (typeof $Barcode !== "undefined") {
                            let passNo = "";
                            const passNoEl = document.getElementById("ContentPlaceHolder1_lbl_OPTP_TransitPassNo") ||
                                             document.getElementById("ContentPlaceHolder1_lbl_OPTP_TransitFormNo") ||
                                             document.getElementById("ContentPlaceHolder1_lbl_DPTP_TransitPassNo") ||
                                             document.getElementById("ContentPlaceHolder1_lbl_DPTP_TransitFormNo") ||
                                             document.querySelector("[id*='TransitPassNo'], [id*='TransitFormNo']");
                            if (passNoEl) {
                                passNo = passNoEl.innerText.trim();
                            } else {
                                const cells = Array.from(document.querySelectorAll("td, span"));
                                const match = cells.find(c => c.innerText && /TP\\d+[A-Z]+\\d+/i.test(c.innerText.trim()));
                                if (match) {
                                    passNo = match.innerText.trim();
                                }
                            }
                            if (passNo) {
                                $Barcode("#Topbarcode,#Bottombarcode").JsBarcode(passNo, {
                                    width: 1,
                                    height: 30,
                                    quite: 10,
                                    format: "CODE128",
                                    backgroundColor: "#fff",
                                    lineColor: "#000"
                                });
                            }
                        }
                    } catch (e) {
                        console.error("Barcode rendering error:", e);
                    }
                }
            """, {"cssText": tp_pdf_css})
            await frame.evaluate(tp_dom_tagger_js)
            break  # Only need to run on the main frame
        except Exception as e:
            log_fn(f"   ⚠️ DOM prep failed on frame: {e}")

    # Give browser time to fetch the logo and other assets over HTTPS
    await popup.wait_for_timeout(1000)
    log_fn("   ✓ Page prepared.")

    # ── Guaranteed CSS + DOM class tagging via popup.evaluate() ────────────────
    try:
        await popup.evaluate("""
            ({ cssText }) => {
                let style = document.getElementById('tp-pdf-format-style');
                if (!style) {
                    style = document.createElement('style');
                    style.id = 'tp-pdf-format-style';
                    document.head.appendChild(style);
                }
                style.textContent = cssText;
            }
        """, {"cssText": tp_pdf_css})
        await popup.evaluate(tp_dom_tagger_js)
        log_fn("   ✓ PDF style & formatting applied.")
    except Exception as css_ex:
        log_fn(f"   ⚠️ PDF CSS injection failed: {css_ex}")

    # ── Step 4: Generate PDF via CDP ────────────────────────────────────────────
    log_fn(f"💾 Generating PDF → {pdf_path.name}")
    cdp_params = {
        "printBackground":     True,
        "paperWidth":          8.27,   # A4 portrait width (inches)
        "paperHeight":         11.69,  # A4 portrait height (inches)
        "marginTop":           0,
        "marginBottom":        0,
        "marginLeft":          0,
        "marginRight":         0,
        "preferCSSPageSize":   True,   # Respect page's own @page CSS
        "displayHeaderFooter": False,  # No browser URL / date / page numbers
        "landscape":           False,
        "scale":               1.0,
    }
    try:
        cdp_session = await context.new_cdp_session(popup)
        try:
            result = await cdp_session.send("Page.printToPDF", cdp_params)
            pdf_bytes = base64.b64decode(result["data"])
            pdf_path.write_bytes(pdf_bytes)
            log_fn(f"   ✅ PDF saved successfully → {pdf_path.name} ({len(pdf_bytes):,} bytes)")
            saved = True
        finally:
            try:
                await cdp_session.detach()
            except Exception:
                pass
    except Exception as e:
        log_fn(f"   ❌ CDP PDF generation failed: {e}")
        saved = False

    # ── Step 5: Clean up popup tab and return focus to main page ───────────────
    try:
        await popup.close()
    except Exception:
        pass
    # After closing the popup Chrome may focus a different tab.
    # Explicitly bring the caller's main page back to the front.
    try:
        await page.bring_to_front()
    except Exception:
        pass

    return saved



# ─────────────────────────────────────────────────────────────────
#  Automation Engine
# ─────────────────────────────────────────────────────────────────


class TransitPassAutomation:
    def __init__(
        self,
        log_fn:      Callable[[str], None],
        otp_fn:      Optional[Callable[[], str]] = None,
        progress_fn: Optional[Callable[[int, int], None]] = None,
        headless:    bool = config.HEADLESS,
        mode:        str = "MDL",
        chrome_profile_dir: Optional[str] = None,
        pdf_folder:  Optional[str] = None,
    ):
        self.log        = log_fn
        self.otp_fn     = otp_fn
        self.progress   = progress_fn
        self.headless   = headless
        self.mode       = mode
        self.chrome_profile_dir = chrome_profile_dir or "chrome_profile"
        # Each plant gets its own isolated PDF folder — never share via global config
        self.pdf_save_folder = pdf_folder or config.PDF_SAVE_FOLDER
        self.playwright = None
        self.browser:   Optional[Browser]        = None
        self.context:   Optional[BrowserContext] = None
        self.page:      Optional[Page]           = None
        self._stop      = False
        self.username   = ""
        self.dashboard_url = ""

    def stop(self):
        self._stop = True

    # ── Lifecycle ─────────────────────────────────────────────

    async def start(self):
        self.log("🌐 Starting Playwright…")
        self.playwright = await async_playwright().start()

        # Ensure PDF output folder exists — use instance-level folder (not global config)
        pdf_folder = Path(self.pdf_save_folder).resolve()
        pdf_folder.mkdir(parents=True, exist_ok=True)
        self.log(f"📁 PDF save folder: {pdf_folder}")

        # Pre-configure Chrome's Default Preferences to default to 'Save as PDF'
        # and print Page 1 only with 75% scaling.
        user_data_dir = Path(self.chrome_profile_dir).resolve()
        user_data_dir.mkdir(parents=True, exist_ok=True)
        
        prefs_dir = user_data_dir / "Default"
        prefs_dir.mkdir(parents=True, exist_ok=True)
        prefs_file = prefs_dir / "Preferences"
        
        import json
        prefs = {}
        if prefs_file.exists():
            try:
                prefs = json.loads(prefs_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        
        # Build appState structure for print settings
        app_state = {
            "recentDestinations": [
                {
                    "id": "Save as PDF",
                    "origin": "local",
                    "account": ""
                }
            ],
            "selectedDestinationId": "Save as PDF",
            "version": 2,
            "isHeaderFooterEnabled": False,
            "isCssBackgroundEnabled": True,
            "scalingType": 3,      # Custom scaling
            "scaling": "75",       # 75%
            "pagesType": 2,        # Custom pages
            "pageRange": "1"       # Page 1 only
        }
        
        # Inject into preferences
        prefs["printing"] = prefs.get("printing", {})
        prefs["printing"]["print_preview_sticky_settings"] = {
            "appState": json.dumps(app_state)
        }
        
        try:
            prefs_file.write_text(json.dumps(prefs), encoding="utf-8")
        except Exception as e:
            self.log(f"⚠️ Could not write print preferences: {e}")

        # Launch using persistent context
        self.context = await self.playwright.chromium.launch_persistent_context(
            user_data_dir=str(user_data_dir),
            headless=self.headless,
            slow_mo=0,           # no artificial delay — pure speed
            args=[
                "--start-maximized",          # open full-screen on launch
                "--window-position=0,0",       # anchor to top-left of primary monitor
                "--disable-blink-features=AutomationControlled",
                "--allow-running-insecure-content",
                "--disable-web-security",
                "--ignore-certificate-errors",
            ],
            no_viewport=True,    # let --start-maximized control size; viewport= overrides it
            ignore_https_errors=True,
            accept_downloads=True,
        )

        # Smart handler for native browser dialogs (alert/confirm/print/beforeunload)
        async def handle_dialog(dialog):
            try:
                self.log(f"💬 Dialog appeared: [{dialog.type}] '{dialog.message}'")
                if dialog.type == "beforeunload":
                    await dialog.accept()
                    self.log("   ✓ Accepted beforeunload dialog.")
                else:
                    await dialog.dismiss()
                    self.log("   ✓ Dismissed dialog.")
            except Exception as e:
                self.log(f"⚠️ Dialog handling error: {e}")

        self.context.on("dialog", lambda dlg: asyncio.create_task(handle_dialog(dlg)))

        # Suppress native print dialog and block beforeunload event registration globally
        await self.context.add_init_script("""
            window.print = () => { console.log('window.print() suppressed'); };
            try {
                Object.defineProperty(window, 'onbeforeunload', {
                    get: () => null,
                    set: () => { console.log('onbeforeunload write ignored'); }
                });
                const originalAdd = window.addEventListener;
                window.addEventListener = function(type, listener, options) {
                    if (type === 'beforeunload') {
                        console.log('beforeunload listener registration blocked');
                        return;
                    }
                    return originalAdd.apply(this, arguments);
                };
            } catch (e) {
                console.error('Failed to suppress beforeunload:', e);
            }
        """)

        # Grab the default page created by persistent context
        if self.context.pages:
            self.page = self.context.pages[0]
        else:
            self.page = await self.context.new_page()

        # ── Force-maximize Chrome window via Win32 API ─────────────────────────
        # --start-maximized can be ignored when a Chrome profile already stores a
        # previous window size/position. Win32 ShowWindow(SW_MAXIMIZE) is the
        # guaranteed way to make the window fill the screen on Windows.
        if not self.headless:
            import ctypes, time as _time
            _time.sleep(0.5)   # brief pause so Chrome window finishes creating
            try:
                SW_MAXIMIZE = 3

                def _maximize_chrome():
                    hwnd_list = []

                    def _cb(hwnd, _):
                        cls = ctypes.create_unicode_buffer(256)
                        ctypes.windll.user32.GetClassNameW(hwnd, cls, 256)
                        if cls.value == "Chrome_WidgetWin_1":
                            if ctypes.windll.user32.IsWindowVisible(hwnd):
                                hwnd_list.append(hwnd)
                        return True

                    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_int, ctypes.c_int)
                    ctypes.windll.user32.EnumWindows(WNDENUMPROC(_cb), 0)
                    for hwnd in hwnd_list:
                        ctypes.windll.user32.ShowWindow(hwnd, SW_MAXIMIZE)
                        ctypes.windll.user32.SetForegroundWindow(hwnd)

                _maximize_chrome()
            except Exception as _max_err:
                self.log(f"⚠️ Could not force-maximize Chrome window: {_max_err}")

        self.log("✅ Browser launched with pre-configured print profile!")


    async def close(self):
        # ── Step 1: Graceful close (max 2 seconds) ────────────────
        try:
            await asyncio.wait_for(self.context.close(), timeout=2.0)
        except Exception:
            pass  # timeout or already closed — move on

        # ── Step 2: Force-kill — terminates the Chrome process ────
        # playwright.stop() kills the underlying browser process even
        # if context.close() timed out or partially hung.
        try:
            await self.playwright.stop()
        except Exception:
            pass

        self.log("🔒 Browser closed.")


    # ── Login ─────────────────────────────────────────────────

    async def login(self, username: str, password: str) -> bool:
        self.username = username
        self.password = password
        try:
            self.log(f"🔐 Opening login page: {config.LOGIN_URL}")
            await self.page.goto(config.LOGIN_URL, wait_until="domcontentloaded",
                                 timeout=config.PAGE_LOAD_TIMEOUT)
            await self.page.wait_for_timeout(500)

            # Fill username
            self.log("📝 Looking for username field…")
            try:
                await self.page.wait_for_selector(config.SEL_USERNAME, timeout=config.ELEMENT_TIMEOUT)
                await self.page.fill(config.SEL_USERNAME, username)
            except Exception as e:
                self.log(f"❌ Username field not found: {e}")
                return False

            # Fill password
            self.log("📝 Filling password…")
            await self.page.fill(config.SEL_PASSWORD, password)
            await self.page.wait_for_timeout(100)

            # Click LOGIN
            self.log("🖱️  Clicking LOGIN button…")
            await self.page.click(config.SEL_LOGIN_BTN)
            self.log("⏳ Waiting for site response…")
            await self.page.wait_for_timeout(300)

            ss = await take_screenshot(self.page, "after_login_click")
            self.log(f"📸 Screenshot → {ss}")

            # ── Fast polling loop: detect OTP field OR error message ───────
            # Polls every 300ms for up to 10s — exits immediately when found.
            # This replaces the old fixed 1s + 2.5s + 12s timeout chain.
            _otp_sel_found = None
            _login_error   = None

            for _attempt in range(34):          # 34 × 300ms ≈ 10 seconds max
                await asyncio.sleep(0.3)

                # ① Check for site error message (fast-fail on wrong credentials)
                if "login" in self.page.url.lower():
                    try:
                        _err_txt = await self.page.evaluate("""() => {
                            const sels = [
                                'span[id$="lblMessage"]','span[id$="lblError"]',
                                'label[id$="lblMessage"]','label[id$="lblError"]',
                                'span[id$="lblMsg"]','label[id$="lblMsg"]',
                                '.alert-danger','.alert-warning',
                                '.validation-summary-errors',
                                '[id*="ErrMsg"]','[id*="errMsg"]',
                                'span[style*="color:red"]',
                                'span[style*="color: red"]',
                                'font[color="red"]'
                            ];
                            for (const s of sels) {
                                try {
                                    const el = document.querySelector(s);
                                    if (el && el.offsetHeight > 0) {
                                        const t = el.innerText.trim();
                                        if (t.length > 3) return t;
                                    }
                                } catch(e) {}
                            }
                            return '';
                        }""")
                        if _err_txt:
                            _login_error = _err_txt
                            break
                    except Exception:
                        pass

                # ② Check for OTP input field
                for _otp_s in config.OTP_INPUT_SELECTORS:
                    try:
                        _el = await self.page.query_selector(_otp_s)
                        if _el and await _el.is_visible():
                            _otp_sel_found = _otp_s
                            break
                    except Exception:
                        pass
                if _otp_sel_found:
                    break

            # ── Result of polling ─────────────────────────────────────────
            if _login_error:
                self.log(f"❌ Login failed — site says: {_login_error}")
                return False

            if _otp_sel_found:
                self.log(f"📲 OTP field detected [{_otp_sel_found}]. Check your mobile for OTP…")
                self.log("__OTP_REQUESTED__")
            else:
                # OTP field not found — check if already logged in (rare: no OTP site)
                if await self._is_logged_in():
                    self.log("✅ Logged in (no OTP required).")
                    return True
                # Still on login page with no detectable error → credentials likely wrong
                self.log("❌ Login failed — could not detect OTP field or error. Check credentials.")
                return False   # ← do NOT signal OTP here (was causing 5-min timeout)

            # Wait for OTP from user
            otp = self.otp_fn() if self.otp_fn else None
            if not otp:
                self.log("❌ No OTP provided. Login aborted.")
                return False

            self.log("🔢 Entering OTP…")
            if _otp_sel_found:
                await self.page.fill(_otp_sel_found, otp.strip())
                await self.page.wait_for_timeout(500)

            # Submit OTP
            submitted = await safe_click(self.page, config.OTP_SUBMIT_SELECTORS)
            if not submitted:
                self.log("⚠️  OTP submit button not found — pressing Enter…")
                await self.page.keyboard.press("Enter")

            # Wait for redirect away from login page
            try:
                await self.page.wait_for_url(
                    lambda url: "Login" not in url or "OTP" not in url,
                    timeout=8000,
                )
            except Exception:
                await self.page.wait_for_timeout(1000)
            await take_screenshot(self.page, "after_otp_submit")

            if await self._is_logged_in():
                self.log("✅ Login successful!")
                self.dashboard_url = self.page.url
                self.log(f"   Dashboard URL: {self.dashboard_url}")
                await dismiss_popup(self.page, self.log)
                return True
            else:
                self.log("❌ Login failed — check OTP or credentials.")
                return False

        except Exception as e:
            self.log(f"❌ Login error: {e}")
            await take_screenshot(self.page, "login_error")
            return False


    async def _is_logged_in(self) -> bool:
        try:
            await self.page.wait_for_url(
                lambda url: "Login" not in url and "login" not in url,
                timeout=8000,
            )
            return True
        except Exception:
            url = self.page.url
            return "Login" not in url and "login" not in url

    async def _detect_page_error(self) -> str:
        """Scan the current page for visible validation/error messages.
        Returns the error text if found, empty string otherwise."""
        try:
            err = await self.page.evaluate("""() => {
                const sels = [
                    'span[id$="lblMessage"]','span[id$="lblError"]',
                    'label[id$="lblMessage"]','label[id$="lblError"]',
                    'span[id$="lblMsg"]','label[id$="lblMsg"]',
                    'span[id$="lblValidation"]','label[id$="lblValidation"]',
                    '.alert-danger','.alert-warning',
                    '.validation-summary-errors',
                    '[id*="ErrMsg"]','[id*="errMsg"]','[id*="Err"]',
                    'span[style*="color:red"]','span[style*="color: red"]',
                    'font[color="red"]','td[style*="color:red"]'
                ];
                for (const s of sels) {
                    try {
                        const el = document.querySelector(s);
                        if (el && el.offsetHeight > 0) {
                            const t = el.innerText.trim();
                            if (t.length > 3) return t;
                        }
                    } catch(e) {}
                }
                return '';
            }""")
            return err or ""
        except Exception:
            return ""


    async def _check_and_recover_session(self) -> bool:
        """Checks if session has expired (URL redirect to login page) and re-logs in."""
        current_url = self.page.url.lower()

        # Only trigger if the browser was REDIRECTED to the login page
        # (do NOT check page body text — dashboard pages can contain 'Error' text in hidden elements)
        is_login_page = "login.aspx" in current_url

        # As a secondary check: detect the specific ASP.NET crash page
        # It is identified by having BOTH an error heading AND a 'Click here to Login' link
        is_crash_page = False
        if not is_login_page:
            try:
                is_crash_page = await self.page.evaluate("""
                    () => {
                        const hasLoginLink = !!document.querySelector('a[href*="Login"]');
                        const txt = document.body.textContent || '';
                        const hasErrorHeading = txt.includes('Error Occured') && txt.includes('Click here to Login');
                        return hasLoginLink && hasErrorHeading;
                    }
                """)
            except Exception:
                pass

        if is_login_page or is_crash_page:
            reason = "redirected to Login page" if is_login_page else "ASP.NET error/crash page"
            self.log(f"⚠️  Session issue detected ({reason}) — attempting automatic re-login…")
            if hasattr(self, "username") and hasattr(self, "password") and self.username and self.password:
                ok = await self.login(self.username, self.password)
                if ok:
                    self.log("✅ Automatic re-login succeeded.")
                    return True
                else:
                    raise RuntimeError("❌ Automatic re-login failed. Please restart the app.")
            else:
                raise RuntimeError("❌ Session expired and credentials not available for re-login.")
        return False

    # ── Navigation: E-Trans → Approved Permits ────────────────

    async def _nav_to_approved_permits(self):
        self.log("🗺️  Navigating to Approved Permits page...")

        # Guard: Check session health before starting navigation
        await self._check_and_recover_session()

        current_url = self.page.url

        # ── If already on the Approved Permits grid page (with New button), skip navigation ──
        if "approvedpermit" in current_url.lower() or "approvedpermits" in current_url.lower():
            new_btn = await try_selectors(self.page, config.TP_NEW_BTN, timeout=1000)
            if new_btn:
                self.log("   ✓ Already on Approved Permits grid page — skipping navigation.")
                return
            self.log("   🔄 On form page — will navigate via menu to return to grid.")

        # ── Navigate to dashboard if not already there ──
        if "dashboard" in current_url.lower():
            self.log("   ✓ Already on dashboard page — skipping URL navigation.")
        else:
            self.log("   🏠 Returning to dashboard to cleanly reset page state...")
            home_selectors = [
                "a:has-text('Home')",
                "a[href*='Dashboard']",
                "a[href*='MDLDashboard']",
                "#lnkHome"
            ]
            clicked_home = await safe_click(self.page, home_selectors, timeout=3000)
            if clicked_home:
                try:
                    await self.page.wait_for_url(lambda u: "dashboard" in u.lower(), timeout=5000)
                    self.log("   ✓ Returned to dashboard via Home click.")
                except Exception:
                    self.log("   ⚠️ Home click navigation timed out — trying direct navigation.")
                    clicked_home = False
            
            if not clicked_home:
                home_url = self.dashboard_url or f"{config.BASE_URL}/EPermit/MDL/MDLDashboard.aspx"
                if self.mode == "TP" and not self.dashboard_url:
                    home_url = f"{config.BASE_URL}/EPermit/TP/TPDashboard.aspx"
                self.log(f"   🏠 Navigating directly to dashboard: {home_url}")
                try:
                    await self.page.goto(home_url, wait_until="domcontentloaded", timeout=12000)
                    await self.page.wait_for_timeout(300)
                except Exception as e:
                    self.log(f"   ⚠️ Dashboard navigation failed: {e}")

        # Dismiss any popup/modal that may have loaded after home navigation (e.g. announcements)
        await dismiss_popup(self.page, self.log)
        await self.page.wait_for_timeout(100)

        # Step 1: Click the E-Trans top-menu item
        clicked = await safe_click(self.page, config.NAV_ETRANS_MENU, timeout=8000)
        if not clicked:
            # Fallback: use JavaScript to find and click the nav link by text content
            self.log("   ⚠️  Normal click failed — trying JS force-click on E-Trans nav link…")
            try:
                js_clicked = await self.page.evaluate("""
                    () => {
                        const keywords = ['e-trans', 'etrans', 'e-transmit', 'etransmit', 'transit'];
                        const links = Array.from(document.querySelectorAll('a, li > a, nav a'));
                        for (const link of links) {
                            const txt = (link.textContent || '').trim().toLowerCase();
                            if (keywords.some(kw => txt.includes(kw))) {
                                link.click();
                                return true;
                            }
                        }
                        return false;
                    }
                """)
                if js_clicked:
                    self.log("   ✓ JS force-click on E-Trans menu succeeded.")
                    clicked = True
                    await self.page.wait_for_timeout(1000)
            except Exception as js_err:
                self.log(f"   ⚠️  JS force-click failed: {js_err}")

        if not clicked:
            self.log("   ⚠️  E-Trans menu not found — checking session health…")
            recovered = await self._check_and_recover_session()
            if recovered:
                self.log("   🔄 Session recovered (re-login succeeded) — restarting navigation to Approved Permits...")
                return await self._nav_to_approved_permits()
            else:
                self.log("   ❌ E-Trans menu not found and session recovery was not triggered.")
                await take_screenshot(self.page, "etrans_not_found_error")
                raise RuntimeError("E-Trans menu not found — portal may have changed its layout.")

        await self.page.wait_for_timeout(200)

        # Step 2: Click Permits sub-menu
        await safe_click(self.page, config.NAV_PERMITS_SUBMENU, timeout=5000)
        await self.page.wait_for_timeout(200)

        # Step 3: Click Approved Permits
        await safe_click(self.page, config.NAV_APPROVED_PERMITS, timeout=5000)

        # Wait for the Approved Permits page to load
        try:
            await self.page.wait_for_url(
                lambda url: "approvedpermit" in url.lower() or "approvedpermits" in url.lower(),
                timeout=10000,
            )
        except Exception:
            await self.page.wait_for_timeout(1500)

        final_url = self.page.url
        self.log(f"📍 Current URL: {final_url}")

        # ── Session / permission checks ────────────────────────────────────────
        if "Login.aspx" in final_url or "login.aspx" in final_url:
            raise RuntimeError(
                "❌ Session expired — redirected to Login page. "
                "Please restart and log in again."
            )
        if "ErrorPage.aspx" in final_url:
            raise RuntimeError(
                "❌ Unauthorized Access even via menu — the logged-in account may not "
                "have the required role/permissions for this module."
            )


    # ── Click "New" in Transit Forms column ──────────────────

    async def _click_new_tp(self, min_available_qty: Optional[float] = None):
        if min_available_qty is not None:
            self.log(
                f"🖱️  Checking Approved Permits for Available >= {min_available_qty:.2f} MT…"
            )
        else:
            self.log("🖱️  Clicking 'New' in Transit Forms column…")

        # Guard: if we got redirected to Login, raise early
        current_url = self.page.url
        if "Login.aspx" in current_url or "login.aspx" in current_url:
            raise RuntimeError(
                "❌ Session expired — page redirected to Login before clicking New. "
                "Please restart and log in again."
            )

        # ── Gravel / filtered permit selection: require Available >= min_available_qty ──
        if min_available_qty is not None:
            await self.page.wait_for_timeout(500)
            scan_res = await self.page.evaluate(
                """(minQty) => {
                    // Find the Approved Permits table (has 'available' header and no nested table with 'available')
                    const tables = Array.from(document.querySelectorAll('table'));
                    const targetTable = tables.find(t => {
                        const ths = Array.from(t.querySelectorAll('th'));
                        const hasAvail = ths.some(th => (th.textContent || '').trim().toLowerCase() === 'available');
                        if (!hasAvail) return false;
                        const nested = Array.from(t.querySelectorAll('table'));
                        return !nested.some(nt =>
                            Array.from(nt.querySelectorAll('th')).some(th => (th.textContent || '').trim().toLowerCase() === 'available')
                        );
                    }) || tables.find(t => (t.textContent || '').toLowerCase().includes('available') && (t.textContent || '').toLowerCase().includes('click'));

                    if (!targetTable) {
                        return { ok: false, reason: 'Approved Permits table not found on page', rows: [] };
                    }

                    // Build 2D header grid handling rowspan & colspan accurately
                    const headerRows = Array.from(targetTable.querySelectorAll('tr')).filter(
                        tr => tr.querySelectorAll('th').length > 0
                    );
                    const grid = [];
                    for (let r = 0; r < headerRows.length; r++) {
                        grid[r] = grid[r] || [];
                        let c = 0;
                        const hCells = Array.from(headerRows[r].querySelectorAll('th, td'));
                        for (const cell of hCells) {
                            while (grid[r][c]) c++;
                            const rs = parseInt(cell.getAttribute('rowspan') || '1', 10);
                            const cs = parseInt(cell.getAttribute('colspan') || '1', 10);
                            const txt = (cell.textContent || '').trim().toLowerCase();
                            for (let rr = 0; rr < rs; rr++) {
                                grid[r + rr] = grid[r + rr] || [];
                                for (let cc = 0; cc < cs; cc++) {
                                    grid[r + rr][c + cc] = { txt, topTxt: grid[0]?.[c + cc]?.txt || txt };
                                }
                            }
                            c += cs;
                        }
                    }

                    let availColIdx = -1;
                    let newColIdx   = -1;
                    let permitColIdx = -1;

                    if (grid.length > 0) {
                        const lastRow = grid[grid.length - 1];
                        for (let c = 0; c < lastRow.length; c++) {
                            const cellInfo = lastRow[c];
                            if (!cellInfo) continue;
                            if (cellInfo.txt === 'available' || cellInfo.txt.includes('available')) {
                                availColIdx = c;
                            }
                            if (cellInfo.txt === 'new') {
                                const topTxt = (grid[0]?.[c]?.txt || '');
                                if (topTxt.includes('transit') || newColIdx === -1) {
                                    newColIdx = c;
                                }
                            }
                            if (cellInfo.txt === 'number' && permitColIdx === -1) {
                                permitColIdx = c;
                            }
                        }
                    }

                    // Confirmed layout fallbacks: Available=8, New=13, Permit Number=2
                    if (availColIdx < 0) availColIdx = 8;
                    if (newColIdx < 0)   newColIdx = 13;
                    if (permitColIdx < 0) permitColIdx = 2;

                    const dataRows = Array.from(targetTable.querySelectorAll('tr')).filter(
                        tr => tr.querySelectorAll('th').length === 0 && tr.querySelectorAll('td').length > availColIdx
                    );

                    const scanned = [];
                    let chosenBtn = null;
                    let chosenInfo = null;

                    document.querySelectorAll('[data-gravel-new-target="1"]').forEach(
                        el => el.removeAttribute('data-gravel-new-target')
                    );

                    for (let idx = 0; idx < dataRows.length; idx++) {
                        const tds = Array.from(dataRows[idx].querySelectorAll('td'));
                        const availRaw = (tds[availColIdx]?.innerText || tds[availColIdx]?.textContent || '').trim();
                        const availNum = parseFloat(availRaw.replace(/,/g, ''));
                        const permitNo = (tds[permitColIdx]?.innerText || '').trim();

                        let newBtn = null;
                        if (tds.length > newColIdx) {
                            newBtn = tds[newColIdx].querySelector('a, input[type="button"], input[type="submit"], button');
                        }
                        // Verify button is actually visible, enabled, and non-empty
                        const btnLabel = (newBtn?.innerText || newBtn?.value || newBtn?.alt || newBtn?.title || '').trim();
                        const hasNewBtn = Boolean(
                            newBtn &&
                            !newBtn.disabled &&
                            newBtn.offsetParent !== null &&
                            btnLabel.length > 0
                        );

                        scanned.push({
                            row: idx + 1,
                            permit: permitNo,
                            availableRaw: availRaw,
                            available: isNaN(availNum) ? null : availNum,
                            hasNewBtn,
                        });

                        if (!chosenBtn && !isNaN(availNum) && availNum >= minQty && hasNewBtn) {
                            chosenBtn = newBtn;
                            chosenInfo = scanned[scanned.length - 1];
                        }
                    }

                    if (!chosenBtn) {
                        return {
                            ok: false,
                            reason: `No row found with Available >= ${minQty.toFixed(2)} MT and an active 'New' button`,
                            availColIdx,
                            newColIdx,
                            rows: scanned,
                        };
                    }

                    chosenBtn.setAttribute('data-gravel-new-target', '1');
                    chosenBtn.scrollIntoView({ behavior: 'instant', block: 'center' });
                    return {
                        ok: true,
                        chosen: chosenInfo,
                        availColIdx,
                        newColIdx,
                        rows: scanned,
                    };
                }""",
                min_available_qty,
            )

            for _r in scan_res.get("rows", []):
                _av = f"{_r['available']:.3f}" if _r["available"] is not None else _r.get("availableRaw", "?")
                _btn_txt = "Click..! ready" if _r["hasNewBtn"] else "no New button"
                self.log(f"   Row {_r['row']} [{_r['permit']}]: Available={_av} MT ({_btn_txt})")

            if not scan_res.get("ok"):
                await take_screenshot(self.page, "approved_permits_no_30mt_row")
                raise RuntimeError(
                    f"❌ {scan_res.get('reason', 'No qualifying Approved Permit row found')} "
                    f"(required Available >= {min_available_qty:.2f} MT)."
                )

            _ch = scan_res["chosen"]
            self.log(
                f"   ✓ Selected Row {_ch['row']} [{_ch['permit']}] "
                f"(Available={_ch['available']:.3f} MT >= {min_available_qty:.2f} MT) — clicking 'Click..!'…"
            )
            target_loc = self.page.locator("[data-gravel-new-target='1']").first
            try:
                await target_loc.click(timeout=5000)
            except Exception:
                await target_loc.evaluate("el => el.click()")

            consignee_ddl_appeared = await try_selectors(
                self.page, config.TP_CONSIGNEE_TYPE_DDL + config.MDL_TYPE_DDL, timeout=8000
            )
            if not consignee_ddl_appeared:
                await self.page.wait_for_timeout(500)
            self.log(f"📍 Transit Pass form loaded: {self.page.url}")
            return

        # ── Strategy 1: Smart JS — find the 'New' sub-column under 'Transit Forms' ──
        # This correctly targets Transit Forms > New and ignores Certificates > Click..!
        clicked = False
        try:
            clicked = await self.page.evaluate("""
                () => {
                    const table = document.querySelector('table');
                    if (!table) return false;

                    // Find all header rows (there may be 2 rows: group header + sub-header)
                    const headerRows = Array.from(table.querySelectorAll('thead tr, tr:has(th)'));
                    if (headerRows.length === 0) return false;

                    // Find the column index of 'New' that is under 'Transit Forms'
                    let transitFormsColStart = -1;
                    let transitFormsColSpan  = 1;
                    let newColIndex = -1;

                    // Step A: Find 'Transit Forms' cell in the FIRST header row
                    const groupRow = headerRows[0];
                    const groupCells = Array.from(groupRow.querySelectorAll('th, td'));
                    let colCursor = 0;
                    for (const cell of groupCells) {
                        const txt = (cell.textContent || '').trim().toLowerCase();
                        const span = parseInt(cell.getAttribute('colspan') || '1', 10);
                        if (txt.includes('transit form')) {
                            transitFormsColStart = colCursor;
                            transitFormsColSpan  = span;
                            break;
                        }
                        colCursor += span;
                    }

                    // Step B: If found, look in the SECOND header row for 'New' within that range
                    if (transitFormsColStart >= 0 && headerRows.length > 1) {
                        const subRow = headerRows[1];
                        const subCells = Array.from(subRow.querySelectorAll('th, td'));
                        let subCursor = 0;
                        for (const cell of subCells) {
                            const txt = (cell.textContent || '').trim().toLowerCase();
                            const span = parseInt(cell.getAttribute('colspan') || '1', 10);
                            if (subCursor >= transitFormsColStart &&
                                subCursor < transitFormsColStart + transitFormsColSpan &&
                                txt === 'new') {
                                newColIndex = subCursor;
                                break;
                            }
                            subCursor += span;
                        }
                    }

                    // Step C: Click the link in the first data row at newColIndex
                    if (newColIndex >= 0) {
                        const dataRows = Array.from(table.querySelectorAll('tbody tr, tr:not(:has(th))'));
                        for (const row of dataRows) {
                            const cells = Array.from(row.querySelectorAll('td'));
                            if (cells.length > newColIndex) {
                                const link = cells[newColIndex].querySelector('a, input[type="button"], input[type="submit"]');
                                if (link) {
                                    link.click();
                                    return true;
                                }
                            }
                        }
                    }

                    // Step D: Fallback — find first 'Click..!' link NOT in Certificates column
                    // by checking if the header above it is 'New' (not 'Certificates')
                    const allLinks = Array.from(document.querySelectorAll('a, input[type="button"]'));
                    for (const link of allLinks) {
                        const txt = (link.textContent || link.value || '').trim();
                        if (txt === 'Click..!' || txt === 'Click!') {
                            link.click();
                            return true;
                        }
                    }
                    return false;
                }
            """)
        except Exception as js_err:
            self.log(f"   ⚠️ JS column-aware click failed: {js_err}")

        # ── Strategy 2: Playwright selector fallback ──────────────────────────────
        if not clicked:
            self.log("   Falling back to Playwright selector for 'Click..!' button…")
            clicked = await safe_click(self.page, config.TP_NEW_BTN, timeout=8000)

        if not clicked:
            self.log("⚠️  'New' button not found — logging table elements…")
            fields = await discover_fields(self.page)
            btns = [f for f in fields if f['tag'] in ('A', 'INPUT', 'BUTTON')][:20]
            self.log(f"   Buttons/Links: {btns}")
            raise RuntimeError("'New' Transit Forms button not found — check table column structure")

        self.log("   ✓ Clicked 'Click..!' in Transit Forms → New column")

        # Wait for the Type of Consignee form to appear
        consignee_ddl_appeared = await try_selectors(
            self.page, config.TP_CONSIGNEE_TYPE_DDL + config.MDL_TYPE_DDL, timeout=8000
        )
        if not consignee_ddl_appeared:
            await self.page.wait_for_timeout(500)
        self.log(f"📍 Transit Pass form loaded: {self.page.url}")

    # ── Step 1: MDL Selection ─────────────────────────────────

    async def _step1_mdl(self, record: dict):
        """
        Step 1: TYPE OF CONSIGNEE form (MDL mode)
        Form layout (from portal screenshot):
          [Type Of MDL: MDL ▼]  [MDL: M302024216-RANGAREDDY ▼]  [GET DETAILS]

        Reads mdl_id from Excel (e.g. 'M302024216') and matches it
        against dynamic options like 'M302024216-RANGAREDDY'.
        """
        self.log("📋 Step 1 — TYPE OF CONSIGNEE (MDL mode)…")

        # MDL ID from Excel record
        mdl_id_target = str(record.get("mdl_id", "")).strip()
        if mdl_id_target:
            self.log(f"   Target MDL ID from Excel: '{mdl_id_target}'")
        else:
            self.log("   ℹ️ No MDL ID in Excel — will auto-select first option")

        # ── 1a: Find the 'Type Of MDL' dropdown ──────────────────────────────
        type_ddl_sel = await try_selectors(self.page, config.MDL_TYPE_DDL, timeout=8000)
        if not type_ddl_sel:
            self.log("   ⚠️  'Type Of MDL' dropdown not found — scanning page…")
            fields = await discover_fields(self.page)
            all_ddls = [f for f in fields if f['tag'] == 'SELECT']
            self.log(f"   Dropdowns on page: {[d['id'] for d in all_ddls]}")
            if all_ddls:
                type_ddl_sel = f"select#{all_ddls[0]['id']}" if all_ddls[0]['id'] else "select"
                self.log(f"   Auto-selected first dropdown: [{type_ddl_sel}]")
            else:
                self.log("   ❌ No SELECT elements found — aborting Step 1")
                await take_screenshot(self.page, "step1_no_dropdowns")
                return

        # ── 1b: Select 'MDL' in the Type Of MDL dropdown ─────────────────────
        self.log(f"   Selecting 'MDL' in [{type_ddl_sel}]…")
        selected = False
        for method, kwarg in [("value", {"value": "MDL"}), ("label", {"label": "MDL"})]:
            try:
                await self.page.select_option(type_ddl_sel, **kwarg)
                selected = True
                self.log(f"   ✓ Selected 'MDL' by {method}.")
                break
            except Exception:
                continue

        if not selected:
            try:
                opts = await self.page.query_selector_all(f"{type_ddl_sel} option")
                for opt in opts:
                    txt = (await opt.inner_text()).strip()
                    val = await opt.get_attribute("value")
                    if "mdl" in txt.lower() and val:
                        await self.page.select_option(type_ddl_sel, value=val)
                        selected = True
                        self.log(f"   ✓ Selected '{txt}' by partial match.")
                        break
            except Exception as pe:
                self.log(f"   Partial-match error: {pe}")

        if not selected:
            self.log("   ❌ Could not select MDL type — aborting Step 1.")
            await take_screenshot(self.page, "step1_mdl_type_fail")
            return

        # ── 1c: Explicitly dispatch 'change' event on type dropdown to guarantee
        #        the ASP.NET UpdatePanel postback fires. Playwright's select_option()
        #        does raise the event internally, but some ASP.NET configurations
        #        listen via attachEvent/addEventListener on the element — the explicit
        #        dispatchEvent ensures the postback actually starts on slow portals.
        try:
            await self.page.evaluate(
                """(sel) => {
                    const el = document.querySelector(sel);
                    if (el) {
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                }""",
                type_ddl_sel,
            )
        except Exception:
            pass  # non-critical — postback may already have started

        # ── 1c: Wait for dynamic MDL dropdown to appear (AJAX postback) ──────
        # Use a polling loop (up to 12 s) instead of a single try_selectors call.
        # This is the key fix for Mamidipally — the portal renders the MDL ID
        # dropdown AFTER the UpdatePanel refresh, which can take 5–10 s on a
        # slow connection. The loop verifies both presence AND populated options.
        self.log("   ⏳ Waiting for MDL ID dropdown to populate…")
        mdl_id_sel = None
        mdl_dropdown_ready = False
        for _poll in range(24):   # 24 × 500ms = 12 s max
            await wait_for_ajax(self.page, timeout=10000)
            candidate = await try_selectors(self.page, config.MDL_ID_DDL, timeout=800)
            if candidate:
                # Verify the dropdown has real (non-placeholder) options
                try:
                    option_count = await self.page.evaluate(
                        """(sel) => {
                            const el = document.querySelector(sel);
                            if (!el) return 0;
                            return Array.from(el.options).filter(o =>
                                o.value && o.value !== '0' &&
                                !['--select--', 'select', ''].includes(o.text.trim().toLowerCase())
                            ).length;
                        }""",
                        candidate,
                    )
                    if option_count > 0:
                        mdl_id_sel = candidate
                        mdl_dropdown_ready = True
                        self.log(f"   ✓ MDL ID dropdown ready [{candidate}] — {option_count} option(s)")
                        break
                    else:
                        self.log(f"   ⏳ DDL found but empty (poll {_poll+1}/24) — waiting…")
                except Exception:
                    pass
            else:
                self.log(f"   ⏳ MDL ID DDL not visible yet (poll {_poll+1}/24)…")
            await self.page.wait_for_timeout(500)

        if not mdl_dropdown_ready:
            # Last-chance scan — log what's on the page to help debug
            self.log("   ⚠️  MDL ID dropdown not found after 12 s — scanning page…")
            fields2 = await discover_fields(self.page)
            ddls2 = [f for f in fields2 if f['tag'] == 'SELECT']
            self.log(f"   SELECT elements: {[(d['id'], d['name'], d['value']) for d in ddls2]}")
            await take_screenshot(self.page, "step1_mdl_id_missing")

        # ── 1d: Select from dynamic MDL dropdown by Excel MDL ID ─────────────
        # Option format from portal: 'M302024216-RANGAREDDY'
        ok = False

        if mdl_id_target and mdl_id_sel:
            self.log(f"   Matching '{mdl_id_target}' in [{mdl_id_sel}]…")
            try:
                opts = await self.page.query_selector_all(f"{mdl_id_sel} option")
                for opt in opts:
                    txt = (await opt.inner_text()).strip()   # e.g. 'M302024216-RANGAREDDY'
                    val = (await opt.get_attribute("value") or "").strip()
                    if not txt or not val or val in ("", "0") or txt.lower() in ("--select--", "select"):
                        continue
                    # Match: starts with ID or ID appears anywhere in text/value
                    if (txt.startswith(mdl_id_target) or
                            val.startswith(mdl_id_target) or
                            mdl_id_target.lower() in txt.lower() or
                            mdl_id_target.lower() in val.lower()):
                        await self.page.select_option(mdl_id_sel, value=val)
                        ok = True
                        self.log(f"   ✓ MDL ID matched: '{txt}' (value='{val}')")
                        break
                if not ok:
                    # ── MDL ID provided but not found — collect available options and STOP ──
                    self.log(f"   ❌ MDL ID '{mdl_id_target}' NOT found in dropdown — stopping plant.")
                    await take_screenshot(self.page, "step1_mdl_id_not_found")
                    try:
                        avail_opts = await self.page.query_selector_all(f"{mdl_id_sel} option")
                        avail = [
                            (await o.inner_text()).strip()
                            for o in avail_opts
                            if (await o.get_attribute("value") or "").strip() not in ("", "0")
                            and (await o.inner_text()).strip().lower() not in ("--select--", "select")
                        ]
                    except Exception:
                        avail = []
                    raise MDLIDNotFoundError(mdl_id_target, avail)
            except MDLIDNotFoundError:
                raise   # let it propagate — do NOT swallow
            except Exception as e:
                self.log(f"   MDL ID match error: {e}")

        # Fallback: auto-select first valid option ONLY when no MDL ID was given in Excel
        if not ok and mdl_id_sel:
            if not mdl_id_target:
                self.log("   Auto-selecting first available MDL option (no MDL ID in Excel)…")
                try:
                    opts = await self.page.query_selector_all(f"{mdl_id_sel} option")
                    for opt in opts:
                        txt = (await opt.inner_text()).strip()
                        val = (await opt.get_attribute("value") or "").strip()
                        if txt and val and txt.lower() not in ("--select--", "select") and val not in ("", "0"):
                            await self.page.select_option(mdl_id_sel, value=val)
                            ok = True
                            self.log(f"   ✓ Auto-selected first option: '{txt}' (value='{val}')")
                            break
                    if not ok:
                        self.log("   ⚠️ No valid options in MDL dropdown.")
                except Exception as e3:
                    self.log(f"   Auto-select error: {e3}")

        if not ok and mdl_id_target:
            # mdl_id was given but we still haven't selected — something unexpected happened
            self.log("   ❌ Could not select MDL ID — stopping plant.")
            await take_screenshot(self.page, "step1_mdl_id_select_fail")
            raise MDLIDNotFoundError(mdl_id_target)
        elif not ok:
            self.log("   ❌ Could not select any MDL option — will try GET DETAILS anyway.")
            await take_screenshot(self.page, "step1_mdl_id_select_fail")

        # Brief settle after MDL ID selection before clicking GET DETAILS.
        # ASP.NET may fire a secondary validation postback on DDL change.
        await self.page.wait_for_timeout(300)
        await wait_for_ajax(self.page, timeout=10000)

        # ── 1e: Click GET DETAILS ─────────────────────────────────────────────
        ok = await safe_click(self.page, config.MDL_GET_DETAILS_BTN, timeout=5000)
        self.log(f"   GET DETAILS: {'✓ clicked' if ok else '⚠ not found'}")
        if not ok:
            fields3 = await discover_fields(self.page)
            btns = [f for f in fields3 if f['tag'] in ('INPUT', 'BUTTON')]
            self.log(f"   Buttons visible: {[(b['id'], b.get('value') or b.get('text','')) for b in btns[:12]]}")
            await take_screenshot(self.page, "step1_get_details_fail")

        # Wait for Aggregator dropdown (confirms GET DETAILS response loaded)
        agg_ready = await try_selectors(self.page, config.AGGREGATOR_DDL, timeout=10000)
        if not agg_ready:
            await wait_for_ajax(self.page, timeout=10000)
        self.log("   ✅ Step 1 complete.")




    # ── Step 2: PERMIT INFO — Aggregator ────────────────────────────────

    async def _step2_aggregator(self, aggregator: str):
        self.log(f"📋 Step 2 — Aggregator selection…")

        # ── 2a: Find Aggregator dropdown ─────────────────────────────────────
        # Step 1 already confirmed this dropdown is present — 500ms probe is enough.
        agg_sel = await try_selectors(self.page, config.AGGREGATOR_DDL, timeout=500)

        if not agg_sel:
            self.log("   ⚠️  Aggregators dropdown not found — trying auto-detect…")
            fields = await discover_fields(self.page)
            non_mdl = [d for d in fields if d['tag'] == 'SELECT'
                       and 'TypeOfMDL' not in d['id'] and 'AllMDLs' not in d['id']
                       and 'ConsigneeType' not in d['id']]
            if non_mdl:
                agg_sel = f"select#{non_mdl[0]['id']}" if non_mdl[0]['id'] else None
                self.log(f"   Auto-detected aggregator dropdown: [{agg_sel}]")
            if not agg_sel:
                self.log("   ❌ Cannot find Aggregators dropdown — skipping Step 2.")
                return

        self.log(f"   Aggregator dropdown found: [{agg_sel}]")
        if not aggregator:
            self.log("   ℹ️  No aggregator in Excel — auto-selecting first option.")

        # ── 2b: Select aggregator — exact value → exact label → partial → first ──
        ok = False

        if aggregator:
            # Try exact value and label first (fastest)
            for method, kwarg in [("value", {"value": aggregator}), ("label", {"label": aggregator})]:
                try:
                    await self.page.select_option(agg_sel, **kwarg)
                    ok = True
                    self.log(f"   ✓ Aggregator by {method}: '{aggregator}'")
                    break
                except Exception:
                    continue

            # Partial match if exact fails
            if not ok:
                try:
                    opts = await self.page.query_selector_all(f"{agg_sel} option")
                    for opt in opts:
                        txt = (await opt.inner_text()).strip()
                        val = (await opt.get_attribute("value") or "").strip()
                        if not val or val in ("", "0") or txt.lower() in ("--select--", "select"):
                            continue
                        if (aggregator.lower() in txt.lower() or
                                txt.lower() in aggregator.lower() or
                                aggregator[:6].lower() in txt.lower()):
                            await self.page.select_option(agg_sel, value=val)
                            ok = True
                            self.log(f"   ✓ Aggregator partial match: '{txt}'")
                            break
                except Exception as e:
                    self.log(f"   Partial match error: {e}")

        # Auto-select first valid option if no match
        if not ok:
            try:
                opts = await self.page.query_selector_all(f"{agg_sel} option")
                for opt in opts:
                    txt = (await opt.inner_text()).strip()
                    val = (await opt.get_attribute("value") or "").strip()
                    if txt and val and txt.lower() not in ("--select--", "select") and val not in ("", "0"):
                        await self.page.select_option(agg_sel, value=val)
                        ok = True
                        self.log(f"   ✓ Aggregator auto-selected: '{txt}'")
                        break
                if not ok:
                    self.log("   ⚠️  No valid options in Aggregators dropdown.")
            except Exception as e3:
                self.log(f"   Auto-select error: {e3}")

        if not ok:
            self.log("   ❌ Aggregator selection failed.")

        # Step 2 done — return immediately.
        # Step 3 will wait for the Consignee Info form to appear.
        self.log("   ✅ Step 2 complete.")



    # ── Step 3: CONSIGNEE INFO ────────────────────────────────

    async def _step3_consignee(self, record: dict):
        self.log("📋 Step 3 — CONSIGNEE INFO form…")

        # Wait for Stationary No field to appear (confirms Consignee Info section
        # has rendered after Aggregator selection AJAX postback).
        stat_wait = await try_selectors(self.page, config.STATIONARY_NO_INPUT, timeout=8000)
        if not stat_wait:
            await wait_for_ajax(self.page, timeout=8000)

        # ── 3b: Read values from Excel record
        qty     = str(record.get("dispatch_qty",  "")).strip()
        sales   = str(record.get("sales_value",   "")).strip()
        stat_no = str(record.get("stationary_no", "")).strip()
        self.log(f"   Qty='{qty}' | Sale='{sales}' | StatNo='{stat_no}'")

        # ── 3c: Dispatch Quantity ──────────────────────────────────────────────
        # On the MDL portal, ActualDisptchQty is READ-ONLY — the portal pre-fills
        # it from the permit record after GET DETAILS. Detect and skip gracefully.
        qty_sel = await try_selectors(self.page, config.DISPATCH_QTY_INPUT, timeout=2000)
        if qty_sel:
            is_readonly = await self.page.evaluate(
                """(sel) => {
                    const el = document.querySelector(sel);
                    if (!el) return true;
                    return el.readOnly || el.disabled;
                }""",
                qty_sel,
            )
            if is_readonly:
                pval = await self.page.evaluate(
                    "(sel) => { const el = document.querySelector(sel); return el ? el.value : ''; }",
                    qty_sel,
                )
                self.log(f"   Dispatch Qty: ℹ️ read-only (portal value='{pval}') — skipping fill")
            else:
                ok = await safe_fill(self.page, config.DISPATCH_QTY_INPUT, qty)
                self.log(f"   Dispatch Qty: {'✓' if ok else '⚠ not found'}")
        else:
            self.log("   Dispatch Qty: ℹ️ field not visible (auto-filled by portal)")

        ok = await safe_fill(self.page, config.SALES_VALUE_INPUT, sales)
        self.log(f"   Sale Value: {'✓' if ok else '⚠ not found'}")

        ok = await safe_fill(self.page, config.STATIONARY_NO_INPUT, stat_no)
        self.log(f"   Stationary No: {'✓' if ok else '⚠ not found'}")

        # ── 3f: Click CALCULATE (MDL portal) or NEXT (other portals) ────────
        # The MDL portal uses a CALCULATE button (id=*Calculation) to trigger
        # the AJAX postback that reveals the Vehicle/Driver section.
        # NEXT button selectors are kept as fallback for other portal variants.
        calculate_and_next_btns = [
            "input[id*='MDLRMTP_Calculation']",
            "input[id*='Calculation']",
            "input[value='CALCULATE']",
            "input[value='Calculate']",
            "button:has-text('CALCULATE')",
            "button:has-text('Calculate')",
        ] + list(config.CONSIGNEE_NEXT_BTN)
        ok = await safe_click(self.page, calculate_and_next_btns, timeout=8000)
        self.log(f"   Calculate/Next: {'✓ clicked' if ok else '⚠ not found — pressing Enter'}")
        if not ok:
            await self.page.keyboard.press("Enter")

        # ── Check for validation error (e.g. invalid stationary number) ──────
        _val_err = await self._detect_page_error()
        if _val_err:
            _stat_no = str(record.get("stationary_no", "")).strip()
            self.log(f"__ERROR__❌ Invalid Stationary Number!|Site error for Stat No '{_stat_no}': {_val_err}|Fix the stationary number in your Excel file. Close Chrome and restart automation.")
            self._stop = True
            raise ValueError(f"Stationary number validation: {_val_err}")

        # ── Poll for Vehicle Type dropdown (signals Step 4 form is ready) ────
        # After CALCULATE the portal AJAX-renders the Vehicle/Driver section.
        # Poll up to 15 s (30 × 500 ms) to ensure it's ready before Step 4.
        self.log("   ⏳ Waiting for Vehicle/Driver section to appear…")
        vehicle_appeared = False
        for _vp in range(30):   # 30 × 500ms = 15 s max
            v_sel = await try_selectors(self.page, config.VEHICLE_TYPE_DDL, timeout=800)
            if v_sel:
                vehicle_appeared = True
                self.log(f"   ✓ Vehicle/Driver section ready [{v_sel}]")
                break
            await self.page.wait_for_timeout(500)
        if not vehicle_appeared:
            await take_screenshot(self.page, f"step3_no_vehicle_section_{stat_no}")
            fields_dbg = await discover_fields(self.page)
            self.log(f"   ⚠️  Vehicle/Driver section not found after 15 s — "
                     f"fields: {[f['id'] for f in fields_dbg if f['id']][:20]}")
        self.log("   ✅ Step 3 complete.")


    # ── Step 4: Vehicle & Driver → Print ──────────────────────

    async def _step4_vehicle_driver(self, record: dict, label: str, pdf_path: Path) -> bool:
        self.log("📋 Step 4 — Vehicle & Driver Information…")
        fields = await discover_fields(self.page)
        field_ids = [f['id'] for f in fields if f['id']][:25]
        self.log(f"   Fields: {field_ids}")

        # Vehicle Type = Tipper
        ok = await safe_select(self.page, config.VEHICLE_TYPE_DDL, config.VEHICLE_TYPE_VALUE)
        self.log(f"   Vehicle Type='Tipper': {'✓' if ok else '⚠'}")
        
        # Wait for dynamic fields to update after vehicle type postback
        await wait_for_ajax(self.page, timeout=8000)
        await try_selectors(self.page, config.VEHICLE_NO_INPUT, timeout=4000)

        # Vehicle No
        ok = await safe_fill(self.page, config.VEHICLE_NO_INPUT, record.get("vehicle_no", ""))
        if not ok:
            ok = await safe_select(self.page, config.VEHICLE_NO_INPUT, record.get("vehicle_no", ""))
        self.log(f"   Vehicle No={record.get('vehicle_no')}: {'✓' if ok else '⚠'}")
        
        # Wait for vehicle lookup AJAX postback to complete
        await wait_for_ajax(self.page, timeout=5000)

        # Driver Name
        ok = await safe_fill(self.page, config.DRIVER_NAME_INPUT, record.get("driver", ""))
        self.log(f"   Driver Name={record.get('driver')}: {'✓' if ok else '⚠'}")

        # Driver License
        ok = await safe_fill(self.page, config.DRIVER_LICENSE_INPUT, record.get("license", ""))
        self.log(f"   License={record.get('license')}: {'✓' if ok else '⚠'}")

        # Driver Mobile
        ok = await safe_fill(self.page, config.DRIVER_MOBILE_INPUT, record.get("phone", ""))
        self.log(f"   Mobile={record.get('phone')}: {'✓' if ok else '⚠'}")

        await self.page.wait_for_timeout(200)
        await take_screenshot(self.page, f"before_print_{label.replace(' ', '_')}")

        # Click Print Transit Pass → capture PDF
        pdf_ok = await capture_pdf_from_print(
            self.page, self.context, config.PRINT_TP_BTN, pdf_path, self.log
        )
        return pdf_ok

    # ── Gravel (Consignee) helpers & flow ─────────────────────

    async def _click_and_fill(self, selectors: list[str], value: str, label: str) -> bool:
        """Click a field to focus it (required by ASP.NET), then fill or type."""
        sel = await try_selectors(self.page, selectors, timeout=4000)
        if not sel:
            self.log(f"   {label}: ⚠ field not found")
            return False
        try:
            is_readonly = await self.page.evaluate(
                "(s) => { const el = document.querySelector(s); return !el || el.readOnly || el.disabled; }",
                sel,
            )
            if is_readonly:
                pval = await self.page.evaluate(
                    "(s) => { const el = document.querySelector(s); return el ? el.value : ''; }",
                    sel,
                )
                self.log(f"   {label}: ℹ️ read-only/disabled (portal value='{pval}') — skipping")
                return True

            el = self.page.locator(sel).first
            await el.scroll_into_view_if_needed()
            await el.click()
            await self.page.wait_for_timeout(80)
            await el.click(click_count=3)
            await el.fill(value)
            await self.page.wait_for_timeout(80)
            actual = await el.input_value()
            if actual.strip():
                self.log(f"   {label}: ✓ '{actual}'")
                return True
            await el.click(click_count=3)
            await self.page.keyboard.type(value, delay=25)
            actual2 = await el.input_value()
            self.log(f"   {label}: {'✓' if actual2.strip() else '⚠'} (typed '{actual2}')")
            return bool(actual2.strip())
        except Exception as e:
            self.log(f"   {label}: ⚠ error — {e}")
            return False

    async def _fill_form_field(
        self,
        label_text: str,
        placeholder_text: str,
        value: str,
        css_selectors: list[str] | None = None,
    ) -> bool:
        """Fill a form field by label, placeholder, or CSS selector fallback."""
        if not value:
            self.log(f"   {label_text}: ℹ️ blank in Excel — skipped")
            return False

        for _desc, _loc in [
            ("label", self.page.get_by_label(label_text, exact=True)),
            ("placeholder", self.page.get_by_placeholder(placeholder_text, exact=True)),
        ]:
            try:
                if await _loc.count() > 0:
                    el = _loc.first
                    if await el.is_visible():
                        is_ro = await el.evaluate("e => Boolean(e.readOnly || e.disabled)")
                        if is_ro:
                            pval = await el.input_value()
                            self.log(f"   {label_text}: ℹ️ read-only (portal value='{pval}')")
                            return True
                        await el.scroll_into_view_if_needed()
                        await el.click()
                        await self.page.wait_for_timeout(60)
                        await el.click(click_count=3)
                        await el.fill(value)
                        await self.page.wait_for_timeout(60)
                        actual = await el.input_value()
                        if actual.strip():
                            self.log(f"   {label_text}: ✓ ({_desc} → '{actual}')")
                            return True
                        await el.click(click_count=3)
                        await self.page.keyboard.type(value, delay=20)
                        actual2 = await el.input_value()
                        if actual2.strip():
                            self.log(f"   {label_text}: ✓ (typed → '{actual2}')")
                            return True
            except Exception:
                pass

        if css_selectors:
            return await self._click_and_fill(css_selectors, value, label_text)

        self.log(f"   {label_text}: ⚠ not found")
        return False

    async def _click_next_btn(self, step_name: str = "NEXT") -> bool:
        """Scroll to and click the NEXT button, with JS fallback."""
        try:
            await self.page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await self.page.wait_for_timeout(200)
        except Exception:
            pass

        next_sel = await try_selectors(self.page, config.CONSIGNEE_NEXT_BTN, timeout=4000)
        if next_sel:
            try:
                el = self.page.locator(next_sel).first
                await el.scroll_into_view_if_needed()
                await el.click()
                self.log(f"   {step_name}: ✓ clicked [{next_sel}]")
                return True
            except Exception:
                pass

        try:
            js_clicked = await self.page.evaluate("""() => {
                const candidates = Array.from(
                    document.querySelectorAll("input[type='submit'], input[type='button'], button, a")
                );
                for (const el of candidates) {
                    if (el.offsetParent === null) continue;
                    const val = (el.value || el.innerText || "").trim().toUpperCase();
                    if (val === "NEXT") {
                        el.scrollIntoView({ behavior: 'instant', block: 'center' });
                        el.click();
                        return true;
                    }
                }
                return false;
            }""")
            if js_clicked:
                self.log(f"   {step_name}: ✓ clicked via JS")
                return True
        except Exception:
            pass

        self.log(f"   {step_name}: ⚠ NEXT button not found")
        return False

    async def _click_calculate_btn(self, step_name: str = "CALCULATE") -> bool:
        """Scroll to and click the CALCULATE button, with JS fallback."""
        try:
            await self.page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await self.page.wait_for_timeout(150)
        except Exception:
            pass

        if await safe_click(self.page, config.TP_CALCULATE_BTN, timeout=3500):
            self.log(f"   {step_name}: ✓ clicked")
            return True

        try:
            js_clicked = await self.page.evaluate("""() => {
                const candidates = Array.from(
                    document.querySelectorAll("input[type='submit'], input[type='button'], button, a")
                );
                for (const el of candidates) {
                    if (el.offsetParent === null) continue;
                    const val = (el.value || el.innerText || "").trim().toUpperCase();
                    if (val === "CALCULATE") {
                        el.scrollIntoView({ behavior: 'instant', block: 'center' });
                        el.click();
                        return true;
                    }
                }
                return false;
            }""")
            if js_clicked:
                self.log(f"   {step_name}: ✓ clicked via JS")
                return True
        except Exception:
            pass

        return False

    async def _select_vehicle_type(self, v_type: str) -> tuple[bool, bool]:
        """
        Select Vehicle Type (defaults to Tipper).
        Returns (found_dropdown, selected_ok).
        """
        target = (v_type or config.VEHICLE_TYPE_VALUE or "Tipper").strip()
        ddl_sel = await try_selectors(self.page, config.VEHICLE_TYPE_DDL, timeout=1500)
        if ddl_sel:
            ok = await safe_select(self.page, [ddl_sel], target)
            if ok:
                try:
                    await self.page.evaluate(
                        "(s) => { const el = document.querySelector(s); if (el) el.dispatchEvent(new Event('change', { bubbles: true })); }",
                        ddl_sel,
                    )
                except Exception:
                    pass
                return True, True

        # Fallback: locate any visible <select> containing an option matching target (e.g. 'Tipper')
        # and select it via Playwright's select_option so ASP.NET onchange/AutoPostBack fires reliably.
        try:
            match_info = await self.page.evaluate("""(target) => {
                const t = (target || 'Tipper').trim().toLowerCase();
                document.querySelectorAll('[data-gravel-vtype="1"]').forEach(
                    el => el.removeAttribute('data-gravel-vtype')
                );
                const selects = Array.from(document.querySelectorAll('select'));
                for (const s of selects) {
                    if (s.offsetParent === null || s.disabled) continue;
                    for (const opt of Array.from(s.options)) {
                        const txt = (opt.text || '').trim().toLowerCase();
                        if (txt === t || (t && txt.includes(t))) {
                            s.setAttribute('data-gravel-vtype', '1');
                            return { found: true, value: opt.value, id: s.id || '', text: opt.text.trim() };
                        }
                    }
                }
                return { found: false };
            }""", target)
            if match_info and match_info.get("found"):
                tag_sel = "select[data-gravel-vtype='1']"
                await self.page.select_option(tag_sel, value=match_info["value"])
                try:
                    await self.page.evaluate(
                        "(s) => { const el = document.querySelector(s); if (el) el.dispatchEvent(new Event('change', { bubbles: true })); }",
                        tag_sel,
                    )
                except Exception:
                    pass
                self.log(f"   Vehicle Type fallback selected '{match_info.get('text')}' (id='{match_info.get('id')}')")
                return True, True
        except Exception:
            pass

        return bool(ddl_sel), False

    async def _fill_dispatch_quantity(self, dispatch_qty: str) -> bool:
        """
        Fill Dispatch Quantity. Supports both a single quantity input and the
        split 'Quantity' . 'Decimal Places' layout.
        """
        if not dispatch_qty:
            self.log("   Dispatch Quantity: ℹ️ blank in Excel — skipped")
            return False

        decimal_sel = await try_selectors(self.page, config.DISPATCH_QTY_DECIMAL_INPUT, timeout=800)
        if not decimal_sel:
            return await self._fill_form_field(
                "Dispatch Quantity", "Quantity", dispatch_qty, config.DISPATCH_QTY_INPUT
            )

        if "." in dispatch_qty:
            _int_raw, _dec_raw = dispatch_qty.split(".", 1)
            qty_int = _int_raw.strip() or "0"
            _dec_clean = _dec_raw.strip()
        else:
            qty_int = dispatch_qty
            _dec_clean = ""

        # Check maxlength of decimal input if applicable
        max_len = 2
        try:
            ml_attr = await self.page.locator(decimal_sel).first.get_attribute("maxlength")
            if ml_attr and ml_attr.isdigit() and int(ml_attr) > 0:
                max_len = int(ml_attr)
        except Exception:
            pass

        if not _dec_clean:
            qty_dec = "0" * min(2, max_len)
        elif len(_dec_clean) == 1 and max_len >= 2:
            qty_dec = _dec_clean + "0"
        else:
            qty_dec = _dec_clean[:max_len]

        int_ok = await self._fill_form_field(
            "Dispatch Quantity", "Quantity", qty_int, config.DISPATCH_QTY_INPUT
        )
        if decimal_sel.lstrip().startswith("select"):
            dec_ok = await safe_select(self.page, [decimal_sel], qty_dec)
            if not dec_ok:
                dec_ok = await safe_select(self.page, [decimal_sel], str(int(qty_dec)))
            self.log(f"   Decimal Places='{qty_dec}': {'✓' if dec_ok else '⚠'}")
        else:
            dec_ok = await self._click_and_fill([decimal_sel], qty_dec, "Decimal Places")
        return int_ok and dec_ok

    async def _process_gravel_flow(
        self, record: dict, label: str, pdf_path: Path
    ) -> bool:
        """
        Gravel (Consignee) Transit Pass flow:
          1. Type of Consignee → select 'Consignee' → click GET DETAILS
          2. (Optional, legacy portals only) Permit Info → select Aggregators → click Next
             Otherwise go directly to Consignee Details:
             fill Name, Address, Mobile No, Destination(Village/Town), Distance in K.M,
             Vehicle Type ('Tipper'), Vehicle No, Dispatch Quantity (+ Decimal Places),
             Sale Value, Stationery Number → click CALCULATE (or NEXT)
          3. Driver Info → fill remaining Driver/Vehicle fields → Print/Submit → capture PDF
        """
        self.log("📋 [Gravel] Step 1 — Type of Consignee (Consignee)…")

        # ── 1. Select 'Consignee' in Type of Consignee dropdown ──────────────
        type_ddl_sel = await try_selectors(
            self.page,
            config.MDL_TYPE_DDL + config.TP_CONSIGNEE_TYPE_DDL,
            timeout=8000,
        )
        if not type_ddl_sel:
            raise RuntimeError("❌ Type of Consignee dropdown not found")

        selected = False
        for opt_val in (config.MDL_TYPE_CONSIGNEE, "Consignee", "CONSIGNEE", "consignee"):
            for kwarg in ({"label": opt_val}, {"value": opt_val}):
                try:
                    await self.page.select_option(type_ddl_sel, **kwarg)
                    selected = True
                    self.log(f"   ✓ Selected '{opt_val}' in [{type_ddl_sel}]")
                    break
                except Exception:
                    continue
            if selected:
                break

        if not selected:
            opts = await self.page.query_selector_all(f"{type_ddl_sel} option")
            for opt in opts:
                txt = (await opt.inner_text()).strip()
                val = (await opt.get_attribute("value") or "").strip()
                if "consignee" in txt.lower() and val and val != "0":
                    await self.page.select_option(type_ddl_sel, value=val)
                    selected = True
                    self.log(f"   ✓ Selected '{txt}' (value='{val}') by partial match")
                    break

        if not selected:
            raise RuntimeError("❌ Could not select 'Consignee' in Type of Consignee dropdown")

        try:
            await self.page.evaluate(
                "(sel) => { const el = document.querySelector(sel); if (el) el.dispatchEvent(new Event('change', { bubbles: true })); }",
                type_ddl_sel,
            )
        except Exception:
            pass
        await wait_for_ajax(self.page, timeout=10000)

        consignee_probes = (
            config.CONSIGNEE_NAME_INPUT
            + config.CONSIGNEE_ADDRESS_INPUT
            + config.STATIONARY_NO_INPUT
        )

        # Click GET DETAILS unless Consignee Details / Aggregator section is already visible
        already_loaded = await try_selectors(
            self.page, consignee_probes + config.AGGREGATOR_DDL, timeout=1500
        )
        if not already_loaded:
            get_btn = await try_selectors(self.page, config.MDL_GET_DETAILS_BTN, timeout=4000)
            if get_btn:
                self.log(f"   Clicking GET DETAILS [{get_btn}]…")
                await safe_click(self.page, [get_btn], timeout=4000)
                await wait_for_ajax(self.page, timeout=10000)

        # Poll up to 12s for either Aggregators (legacy) or Consignee Details (direct Step 2)
        self.log("   ⏳ Waiting for Consignee Details / Permit Info to load…")
        agg_ready = None
        consignee_ready = False
        for _ in range(24):
            cand = await try_selectors(self.page, config.AGGREGATOR_DDL, timeout=300)
            if cand:
                opt_cnt = await self.page.evaluate(
                    """(s) => {
                        const el = document.querySelector(s);
                        if (!el) return 0;
                        return Array.from(el.options).filter(o =>
                            o.value && o.value !== '0' &&
                            !['--select--', 'select', ''].includes(o.text.trim().toLowerCase())
                        ).length;
                    }""",
                    cand,
                )
                if opt_cnt > 0:
                    agg_ready = cand
                    break
            if await try_selectors(self.page, consignee_probes, timeout=300):
                consignee_ready = True
                break
            await self.page.wait_for_timeout(400)

        # ── Optional legacy Aggregator step (only if Aggregator dropdown exists) ─
        if agg_ready:
            self.log("📋 [Gravel] Permit Info (Aggregators) detected — selecting…")
            await self._step2_aggregator(record.get("aggregator", ""))
            try:
                await self.page.evaluate(
                    "(sel) => { const el = document.querySelector(sel); if (el) el.dispatchEvent(new Event('change', { bubbles: true })); }",
                    agg_ready,
                )
            except Exception:
                pass
            await wait_for_ajax(self.page, timeout=8000)

            consignee_visible = await try_selectors(self.page, consignee_probes, timeout=1200)
            if not consignee_visible:
                clicked_next = await self._click_next_btn("Permit Info NEXT")
                if not clicked_next:
                    await self.page.keyboard.press("Enter")
                await wait_for_ajax(self.page, timeout=10000)

                for _ in range(24):
                    if await try_selectors(self.page, consignee_probes + config.DISPATCH_QTY_INPUT, timeout=500):
                        break
                    await self.page.wait_for_timeout(500)

            _permit_err = await self._detect_page_error()
            if _permit_err:
                raise RuntimeError(f"Permit Info validation error: {_permit_err}")
        elif consignee_ready:
            self.log("   ✓ CONSIGNEE DETAILS loaded directly after GET DETAILS.")

        # ── 2. Consignee Details form — fill fields from Excel → CALCULATE/NEXT ─
        self.log("📋 [Gravel] Step 2 — CONSIGNEE DETAILS form…")
        await self.page.wait_for_timeout(300)

        consignee_name    = str(record.get("consignee_name", "")).strip()
        consignee_address = str(record.get("consignee_address", "")).strip()
        consignee_mobile  = str(
            record.get("consignee_mobile") or record.get("phone") or record.get("driver_mobile") or ""
        ).strip()
        dispatch_qty      = str(record.get("dispatch_qty", "")).strip()
        dispatch_dest     = str(record.get("dispatch_destination") or consignee_address).strip()
        distance_km       = str(record.get("distance_km", "")).strip()
        sales_value       = str(record.get("sales_value", "")).strip()
        stationary_no     = str(record.get("stationary_no", "")).strip()
        v_type            = str(record.get("vehicle_type", "")).strip() or config.VEHICLE_TYPE_VALUE
        veh_no            = str(record.get("vehicle_no", "")).strip()

        self.log(
            f"   Name='{consignee_name}' | Addr='{consignee_address}' | Mob='{consignee_mobile}' | "
            f"Dest='{dispatch_dest}' | Dist='{distance_km}' | VehType='{v_type}' | VehNo='{veh_no}' | "
            f"Qty='{dispatch_qty}' | Sale='{sales_value}' | StatNo='{stationary_no}'"
        )

        async def _fill_top_consignee_fields():
            await self._fill_form_field(
                "Name", "Consignee Name", consignee_name, config.CONSIGNEE_NAME_INPUT
            )
            await self._fill_form_field(
                "Address", "Consignee Address", consignee_address, config.CONSIGNEE_ADDRESS_INPUT
            )
            await self._fill_form_field(
                "Mobile No", "Consignee Mobile No", consignee_mobile, config.CONSIGNEE_MOBILE_INPUT
            )
            dest_sel = await try_selectors(self.page, config.DISPATCH_DESTINATION_INPUT, timeout=2000)
            if dest_sel and dest_sel.lstrip().startswith("select"):
                ok_dest = await safe_select(self.page, [dest_sel], dispatch_dest)
                self.log(f"   Destination(Village/Town): {'✓' if ok_dest else '⚠'} ('{dispatch_dest}')")
            else:
                await self._fill_form_field(
                    "Destination(Village/Town)", "Destination(Village/Town)", dispatch_dest,
                    config.DISPATCH_DESTINATION_INPUT,
                )
            await self._fill_form_field(
                "Distance In K.M", "Distance In K.M", distance_km, config.DISTANCE_KM_INPUT
            )

        await _fill_top_consignee_fields()

        # If Vehicle Type & Vehicle No are inside CONSIGNEE DETAILS (before CALCULATE), fill them now
        inline_vtype_found, inline_vtype_ok = await self._select_vehicle_type(v_type)
        inline_vehicle_filled = False
        if inline_vtype_found:
            inline_vehicle_filled = True
            self.log(f"   Vehicle Type='{v_type}': {'✓' if inline_vtype_ok else '⚠'}")
            await wait_for_ajax(self.page, timeout=5000)
            await try_selectors(self.page, config.VEHICLE_NO_INPUT, timeout=3000)

            ok_vno = await self._fill_form_field(
                "Vehicle No", "Vehicle No", veh_no, config.VEHICLE_NO_INPUT
            )
            if not ok_vno and veh_no:
                ok_vno = await safe_select(self.page, config.VEHICLE_NO_INPUT, veh_no)
                self.log(f"   Vehicle No='{veh_no}': {'✓' if ok_vno else '⚠'}")
            await wait_for_ajax(self.page, timeout=4000)

            # Guard against ASP.NET AutoPostBack clearing earlier inputs inside the same UpdatePanel
            if consignee_name:
                name_sel = await try_selectors(self.page, config.CONSIGNEE_NAME_INPUT, timeout=800)
                if name_sel:
                    try:
                        cur_name = (await self.page.locator(name_sel).first.input_value()).strip()
                        if not cur_name:
                            self.log("   ℹ️ Re-filling top Consignee fields after Vehicle Type postback…")
                            await _fill_top_consignee_fields()
                    except Exception:
                        pass

        # Dispatch Quantity (supports both single field and split Quantity + Decimal Places)
        qty_ok = await self._fill_dispatch_quantity(dispatch_qty)
        if qty_ok:
            try:
                await self.page.keyboard.press("Tab")
            except Exception:
                pass
            await wait_for_ajax(self.page, timeout=5000)

        await self._fill_form_field(
            "Sale Value", "Sale Value", sales_value, config.SALES_VALUE_INPUT
        )
        await self._fill_form_field(
            "Stationery Number", "Stationery Number", stationary_no, config.STATIONARY_NO_INPUT
        )

        # Click CALCULATE (new CONSIGNEE DETAILS layout) or NEXT (legacy CONSIGNEE INFO layout)
        clicked_action = await self._click_calculate_btn("Consignee Details CALCULATE")
        if not clicked_action:
            clicked_action = await self._click_next_btn("Consignee Info NEXT")
        if not clicked_action:
            await self.page.keyboard.press("Enter")

        await wait_for_ajax(self.page, timeout=10000)
        await self.page.wait_for_timeout(500)

        _val_err = await self._detect_page_error()
        if _val_err:
            if stationary_no and ("station" in _val_err.lower() or "pass" in _val_err.lower()):
                self.log(
                    f"__ERROR__❌ Invalid Stationary Number!|Site error for Stat No '{stationary_no}': {_val_err}|"
                    "Fix the stationary number in your Excel file. Close Chrome and restart automation."
                )
                self._stop = True
                raise ValueError(f"Stationary number validation: {_val_err}")
            raise RuntimeError(f"Consignee Info validation error: {_val_err}")

        # Wait for Driver Info / Print section to appear after CALCULATE / NEXT
        self.log("   ⏳ Waiting for Driver Info / next section to appear…")
        next_probes = (
            config.DRIVER_NAME_INPUT
            + config.DRIVER_LICENSE_INPUT
            + config.PRINT_TP_BTN
            + config.TP_SUBMIT_BTN
        )
        if not inline_vehicle_filled:
            next_probes = config.VEHICLE_TYPE_DDL + next_probes
        driver_ready = False
        for _ in range(30):
            if await try_selectors(self.page, next_probes, timeout=500):
                driver_ready = True
                break
            await self.page.wait_for_timeout(500)
        if not driver_ready:
            await take_screenshot(self.page, f"gravel_no_driver_section_{stationary_no or label}")
            fields_dbg = await discover_fields(self.page)
            self.log(f"   ⚠️ Driver Info section not found — fields: {[f['id'] for f in fields_dbg if f['id']][:20]}")

        # ── 4. Driver Info form — fill remaining fields from Excel → Next/Print → PDF ─
        self.log("📋 [Gravel] Step 4 — Driver Info form…")
        need_vtype = not inline_vehicle_filled
        if not need_vtype:
            # Verify Vehicle Type wasn't reset by CALCULATE postback
            vt_sel = await try_selectors(self.page, config.VEHICLE_TYPE_DDL, timeout=800)
            if vt_sel:
                try:
                    cur_vt = await self.page.evaluate(
                        "(s) => { const el = document.querySelector(s); return el ? (el.options[el.selectedIndex]?.text || '') : ''; }",
                        vt_sel,
                    )
                    if not cur_vt.strip() or "select" in cur_vt.strip().lower():
                        need_vtype = True
                except Exception:
                    pass
        if need_vtype:
            _, ok = await self._select_vehicle_type(v_type)
            self.log(f"   Vehicle Type='{v_type}': {'✓' if ok else '⚠'}")
            await wait_for_ajax(self.page, timeout=8000)
            await try_selectors(self.page, config.VEHICLE_NO_INPUT, timeout=4000)

        vno_sel = await try_selectors(self.page, config.VEHICLE_NO_INPUT, timeout=1500)
        cur_vno = ""
        if vno_sel:
            try:
                cur_vno = (await self.page.locator(vno_sel).first.input_value()).strip()
            except Exception:
                pass
        if not cur_vno and veh_no:
            ok = await safe_fill(self.page, config.VEHICLE_NO_INPUT, veh_no)
            if not ok:
                ok = await safe_select(self.page, config.VEHICLE_NO_INPUT, veh_no)
            self.log(f"   Vehicle No='{veh_no}': {'✓' if ok else '⚠'}")
            await wait_for_ajax(self.page, timeout=5000)

        drv_name = str(record.get("driver", "")).strip()
        ok = await safe_fill(self.page, config.DRIVER_NAME_INPUT, drv_name)
        self.log(f"   Driver Name='{drv_name}': {'✓' if ok else '⚠'}")

        drv_lic = str(record.get("license", "")).strip()
        ok = await safe_fill(self.page, config.DRIVER_LICENSE_INPUT, drv_lic)
        self.log(f"   License='{drv_lic}': {'✓' if ok else '⚠'}")

        drv_mob = str(
            record.get("driver_mobile") or record.get("phone") or record.get("consignee_mobile") or ""
        ).strip()
        ok = await safe_fill(self.page, config.DRIVER_MOBILE_INPUT, drv_mob)
        self.log(f"   Driver Mobile='{drv_mob}': {'✓' if ok else '⚠'}")

        await self.page.wait_for_timeout(200)
        await take_screenshot(self.page, f"gravel_before_print_{label.replace(' ', '_')}")

        # If portal has an intermediate NEXT button before Print Transit Pass, click it
        print_btn_found = await try_selectors(
            self.page, config.PRINT_TP_BTN + config.TP_SUBMIT_BTN, timeout=2500
        )
        if not print_btn_found:
            if await self._click_next_btn("Driver Info NEXT"):
                await wait_for_ajax(self.page, timeout=8000)

        pdf_ok = await capture_pdf_from_print(
            self.page,
            self.context,
            config.PRINT_TP_BTN + config.TP_SUBMIT_BTN,
            pdf_path,
            self.log,
        )
        return pdf_ok

    # ── Step 5: TP (Transit Pass) specific flow ───────────────

    async def _process_tp_flow(
        self, record: dict, label: str, pdf_path: Path,
        govt_royalty: bool = False,
    ) -> bool:
        mode_label = "Govt. Royalty" if govt_royalty else "TP"
        self.log(f"📋 Executing {mode_label} (Transit Pass) Flow...")


        # ── 1. TYPE OF CONSIGNEE: select "MDL" ───────────────────────────────
        consignee_type_sel = await try_selectors(self.page, config.TP_CONSIGNEE_TYPE_DDL, timeout=8000)
        if not consignee_type_sel:
            consignee_type_sel = await try_selectors(self.page, config.MDL_TYPE_DDL, timeout=3000)
        if not consignee_type_sel:
            raise RuntimeError("❌ Type of Consignee dropdown not found")

        self.log(f"   Selecting 'MDL' in Type of Consignee [{consignee_type_sel}]…")
        selected = await safe_select(self.page, [consignee_type_sel], "MDL")
        if not selected:
            raise RuntimeError("❌ Could not select 'MDL' in Type of Consignee dropdown")

        # Wait for dynamic MDL dropdown to appear (AJAX postback)
        await wait_for_ajax(self.page, timeout=5000)

        # ── 2. DYNAMIC MDL DROPDOWN: match by MDL ID from Excel ───────────────
        dynamic_ddl_sel = await try_selectors(self.page, config.TP_DYNAMIC_DDL, timeout=6000)
        if not dynamic_ddl_sel:
            dynamic_ddl_sel = await try_selectors(self.page, config.MDL_ID_DDL, timeout=3000)
        if not dynamic_ddl_sel:
            raise RuntimeError("❌ Dynamic MDL dropdown not found after selecting MDL type")

        # The MDL ID from Excel (e.g. "M222099154") — must match the option text prefix
        mdl_id_target = str(record.get("mdl_id", "")).strip()
        ok = False

        if mdl_id_target:
            self.log(f"   Matching MDL ID '{mdl_id_target}' in dynamic dropdown [{dynamic_ddl_sel}]…")
            try:
                opts = await self.page.query_selector_all(f"{dynamic_ddl_sel} option")
                for opt in opts:
                    txt = (await opt.inner_text()).strip()         # e.g. "M222099154 - P Veera Reddy"
                    val = (await opt.get_attribute("value") or "").strip()
                    if not txt or not val or val in ("", "0") or txt.lower() in ("--select--", "select"):
                        continue
                    # Match if the option text OR value STARTS WITH the MDL ID provided
                    if (txt.startswith(mdl_id_target) or
                            val.startswith(mdl_id_target) or
                            mdl_id_target.lower() in txt.lower() or
                            mdl_id_target.lower() in val.lower()):
                        await self.page.select_option(dynamic_ddl_sel, value=val)
                        ok = True
                        self.log(f"   ✓ MDL ID matched: '{txt}' (value='{val}')")
                        break
            except Exception as e:
                self.log(f"   ⚠️ MDL ID match error: {e}")

        # Fallback / error handling when MDL ID was provided but not matched
        if not ok:
            if mdl_id_target:
                # MDL ID given in Excel but NOT found in dropdown — collect options and STOP
                self.log(f"   ❌ MDL ID '{mdl_id_target}' NOT found in TP dynamic dropdown — stopping plant.")
                await take_screenshot(self.page, "tp_mdl_id_not_found")
                try:
                    avail_opts = await self.page.query_selector_all(f"{dynamic_ddl_sel} option")
                    avail = [
                        (await o.inner_text()).strip()
                        for o in avail_opts
                        if (await o.get_attribute("value") or "").strip() not in ("", "0")
                        and (await o.inner_text()).strip().lower() not in ("--select--", "select")
                    ]
                except Exception:
                    avail = []
                raise MDLIDNotFoundError(mdl_id_target, avail)
            else:
                # No MDL ID in Excel — auto-select first valid option
                self.log("   ℹ️ No MDL ID in record — auto-selecting first valid option")
                try:
                    opts = await self.page.query_selector_all(f"{dynamic_ddl_sel} option")
                    for opt in opts:
                        txt = (await opt.inner_text()).strip()
                        val = (await opt.get_attribute("value") or "").strip()
                        if txt and val and txt.lower() not in ("--select--", "select") and val not in ("", "0"):
                            await self.page.select_option(dynamic_ddl_sel, value=val)
                            ok = True
                            self.log(f"   ✓ First option auto-selected: '{txt}' (value='{val}')")
                            break
                except Exception as e:
                    self.log(f"   ⚠️ Auto-select error: {e}")

        if not ok and not mdl_id_target:
            self.log("   ⚠️ Could not select any MDL option — proceeding anyway")

        # Wait for AJAX after dynamic selection
        await wait_for_ajax(self.page, timeout=4000)

        # ── 3. GET DETAILS ────────────────────────────────────────────────────
        self.log("   Clicking GET DETAILS…")
        ok = await safe_click(self.page, config.MDL_GET_DETAILS_BTN, timeout=5000)
        if not ok:
            raise RuntimeError("❌ GET DETAILS button not found")

        # Wait for Dispatch Qty field to appear (signals consignee form is loaded)
        qty_appeared = await try_selectors(self.page, config.DISPATCH_QTY_INPUT, timeout=8000)
        if not qty_appeared:
            await wait_for_ajax(self.page, timeout=5000)

        # ── 4. CONSIGNEE DETAILS form ─────────────────────────────────────────
        self.log("📋 Filling CONSIGNEE DETAILS form…")

        # Vehicle Type
        v_type = record.get("vehicle_type", "").strip() or config.VEHICLE_TYPE_VALUE
        ok = await safe_select(self.page, config.VEHICLE_TYPE_DDL, v_type)
        self.log(f"   Vehicle Type='{v_type}': {'✓' if ok else '⚠'}")
        await wait_for_ajax(self.page, timeout=3000)

        # Vehicle No
        veh_no = record.get("vehicle_no", "")
        ok = await safe_fill(self.page, config.VEHICLE_NO_INPUT, veh_no)
        if not ok:
            ok = await safe_select(self.page, config.VEHICLE_NO_INPUT, veh_no)
        self.log(f"   Vehicle No='{veh_no}': {'✓' if ok else '⚠'}")
        await wait_for_ajax(self.page, timeout=3000)

        # Dispatch Quantity
        qty = str(record.get("dispatch_qty", "")).strip()
        ok = await safe_fill(self.page, config.DISPATCH_QTY_INPUT, qty)
        self.log(f"   Dispatch Qty='{qty}': {'✓' if ok else '⚠'}")

        # Decimal places control (click adjacent control to confirm qty)
        dec_clicked = False
        try:
            dec_sel = await try_selectors(self.page, config.TP_DECIMAL_PLACES_CONTROL, timeout=1500)
            if dec_sel:
                await self.page.click(dec_sel)
                dec_clicked = True
                self.log(f"   ✓ Decimal control clicked: [{dec_sel}]")
        except Exception:
            pass

        if not dec_clicked:
            try:
                res = await self.page.evaluate("""
                    () => {
                        const qtyInput = document.querySelector("input[id*='Qty'], input[id*='Quantity'], input[id*='DisptchQty']");
                        if (!qtyInput) return "quantity input not found";
                        const candidates = Array.from(document.querySelectorAll('input, button, a, span, label, td'));
                        for (const el of candidates) {
                            const txt = (el.innerText || el.textContent || el.value || "").trim();
                            const id = (el.id || "").toLowerCase();
                            const name = (el.name || "").toLowerCase();
                            if (txt === "0.00" || id.includes("decimal") || name.includes("decimal") || id.includes("decplace")) {
                                if (['INPUT','BUTTON','A','LABEL','SPAN'].includes(el.tagName)) {
                                    el.click(); return "clicked: " + (el.id || el.tagName);
                                }
                            }
                        }
                        return "no decimal control found";
                    }
                """)
                self.log(f"   ✓ JS decimal result: {res}")
            except Exception as js_err:
                self.log(f"   ⚠️ JS decimal failed: {js_err}")

        # Sale Value
        sales = str(record.get("sales_value", "")).strip()
        ok = await safe_fill(self.page, config.SALES_VALUE_INPUT, sales)
        self.log(f"   Sale Value='{sales}': {'✓' if ok else '⚠'}")

        # Stationary Number
        stat_no = str(record.get("stationary_no", "")).strip()
        ok = await safe_fill(self.page, config.STATIONARY_NO_INPUT, stat_no)
        self.log(f"   Stationary No='{stat_no}': {'✓' if ok else '⚠'}")

        # ── CALCULATE ───────────────────────────────────────────────────────
        self.log("   Clicking CALCULATE…")
        calc_sel = await try_selectors(self.page, config.TP_CALCULATE_BTN, timeout=5000)
        if calc_sel:
            await self.page.click(calc_sel)
        else:
            self.log("   ⚠️ CALCULATE button not found — pressing Enter")
            await self.page.keyboard.press("Enter")

        # Wait for AJAX postback triggered by CALCULATE to complete
        await wait_for_ajax(self.page, timeout=8000)

        # ── Check for validation error (e.g. invalid stationary number) ──────
        await self.page.wait_for_timeout(800)
        _val_err = await self._detect_page_error()
        if _val_err:
            _stat_no = str(record.get("stationary_no", "")).strip()
            self.log(f"__ERROR__❌ Invalid Stationary Number!|Site error for Stat No '{_stat_no}': {_val_err}|Fix the stationary number in your Excel file. Close Chrome and restart automation.")
            self._stop = True
            raise ValueError(f"Stationary number validation: {_val_err}")

        # ── 6. DRIVER DETAILS form ────────────────────────────────────────────
        # CALCULATE triggers an ASP.NET postback that renders the Driver section.
        # Explicitly wait up to 10s for the Driver Name field to appear before filling.
        self.log("📋 Waiting for DRIVER DETAILS form to appear…")
        driver_sel = await try_selectors(self.page, config.DRIVER_NAME_INPUT, timeout=10000)
        if not driver_sel:
            # Field still not visible — take screenshot + scan to help debug
            await take_screenshot(self.page, f"driver_form_missing_{label.replace(' ', '_')}")
            fields = await discover_fields(self.page)
            all_inputs = [f for f in fields if f["tag"] in ("INPUT", "SELECT", "TEXTAREA")]
            self.log(f"   ⚠️ Driver Name field not found after CALCULATE. "
                     f"Fields on page: {[f['id'] for f in all_inputs[:20]]}")
            self.log(f"   Current URL: {self.page.url}")
        else:
            self.log("   ✓ Driver DETAILS form is ready.")

        self.log("📋 Filling DRIVER DETAILS form…")

        ok = await safe_fill(self.page, config.DRIVER_NAME_INPUT, record.get("driver", ""))
        self.log(f"   Driver Name={record.get('driver')}: {'✓' if ok else '⚠'}")

        ok = await safe_fill(self.page, config.DRIVER_LICENSE_INPUT, record.get("license", ""))
        self.log(f"   License={record.get('license')}: {'✓' if ok else '⚠'}")

        ok = await safe_fill(self.page, config.DRIVER_MOBILE_INPUT, record.get("phone", ""))
        self.log(f"   Mobile={record.get('phone')}: {'✓' if ok else '⚠'}")

        await take_screenshot(self.page, f"before_submit_{label.replace(' ', '_')}")

        # ── 7. Capture PDF ────────────────────────────────────────────────────
        pdf_ok = await capture_pdf_from_print(
            self.page, self.context,
            config.TP_SUBMIT_BTN + config.PRINT_TP_BTN,
            pdf_path, self.log,
            compact=govt_royalty,   # True → Govt. Royalty compact PDF settings
        )
        return pdf_ok

    # ── Process one record ────────────────────────────────────

    async def process_record(self, record: dict) -> tuple[str, Optional[str]]:
        """
        Generate one Transit Pass. Returns ('success'|'failed'|'skipped', pdf_path|None).
        """
        row    = record.get("_row", "?")
        veh    = record.get("vehicle_no", "?") or "unknown"
        stat   = record.get("stationary_no", "") or ""
        label  = f"Row{row}_{veh}"

        # Build filename using only the Stationary Number.
        # Fallback to TP_<VehicleNo>_<timestamp>.pdf if stationary number is missing.
        def _safe(s: str) -> str:
            return "".join(c if c.isalnum() or c in "-_" else "_" for c in str(s)).strip("_")

        ts         = int(time.time())
        # Use instance-level pdf_save_folder so parallel plants don't overwrite each other
        pdf_folder = Path(self.pdf_save_folder).resolve()
        pdf_folder.mkdir(parents=True, exist_ok=True)
        fname      = f"{_safe(stat)}.pdf" if stat else f"TP_{_safe(veh)}_{ts}.pdf"
        pdf_path   = pdf_folder / fname

        for attempt in range(1, config.MAX_RETRIES + 1):
            if self._stop:
                self.log("⏹️  Stopped by user.")
                return "skipped", None
            try:
                self.log(f"\n🚗 {label} — attempt {attempt}/{config.MAX_RETRIES}")

                # Close any stray tabs left from a previous print-preview
                await self._close_extra_tabs()

                # Dismiss any open popup first
                await dismiss_popup(self.page, self.log)

                # Navigate to Approved Permits
                await self._nav_to_approved_permits()

                # Click New Transit Pass (Gravel requires Available >= 30.00 MT)
                await self._click_new_tp(
                    min_available_qty=30.0 if self.mode == "Gravel" else None
                )

                if self.mode == "TP":
                    pdf_ok = await self._process_tp_flow(record, label, pdf_path)

                elif self.mode == "Govt. Royalty":
                    # Same TP automation steps, but PDF uses compact single-page settings
                    pdf_ok = await self._process_tp_flow(
                        record, label, pdf_path, govt_royalty=True
                    )

                elif self.mode == "Gravel":
                    pdf_ok = await self._process_gravel_flow(record, label, pdf_path)

                else:
                    # MDL flow
                    await self._step1_mdl(record)
                    await self._step2_aggregator(record.get("aggregator", ""))
                    await self._step3_consignee(record)
                    pdf_ok = await self._step4_vehicle_driver(record, label, pdf_path)

                if pdf_ok:
                    return "success", str(pdf_path)
                else:
                    self.log(f"⚠️  {label} — PDF not captured, retrying…")
                    await take_screenshot(self.page, f"warn_{row}_{attempt}")

            except MDLIDNotFoundError:
                # Hard stop — do not retry, propagate up to run_batch immediately
                raise
            except Exception as e:
                self.log(f"❌ {label} — error attempt {attempt}: {e}")
                await take_screenshot(self.page, f"error_{row}_{attempt}")
                if attempt < config.MAX_RETRIES:
                    await asyncio.sleep(3)

        self.log(f"❌ {label} — FAILED after {config.MAX_RETRIES} attempts.")
        return "failed", None

    # ── Tab cleanup ───────────────────────────────────────────

    async def _close_extra_tabs(self):
        """
        Close any tabs that were opened as print-preview windows and were
        not closed properly (e.g. after a failed PDF capture). Keeps only
        self.page (the main portal tab).
        After closing strays, re-syncs self.page to the first surviving page
        and brings it to the front, so the next record always starts on the
        correct portal tab.
        """
        try:
            pages = self.context.pages
            for p in pages:
                if p is not self.page:
                    try:
                        await p.close()
                        self.log("🗂️  Closed a stray tab.")
                    except Exception:
                        pass
        except Exception:
            pass

        # Re-sync self.page — in case the original page object was somehow
        # replaced or the context pages list shifted after closures.
        try:
            remaining = self.context.pages
            if remaining:
                if not self.page or self.page not in remaining:
                    self.page = remaining[0]
                    self.log("🔄 Re-synced main page reference.")
                # Always bring the main page to the foreground
                await self.page.bring_to_front()
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────
#  Public entry point
# ─────────────────────────────────────────────────────────────────

async def run_batch(
    records:     List[Dict],
    username:    str,
    password:    str,
    log_fn:      Callable[[str], None],
    otp_fn:      Optional[Callable[[], str]],
    progress_fn: Optional[Callable[[int, int], None]] = None,
    headless:    bool = False,
    pdf_folder:  Optional[str] = None,
    mode:        str = "MDL",
    chrome_profile_dir: Optional[str] = None,
    stop_event = None,   # threading.Event — when set, stops immediately & closes browser
    delay:       float = None,  # per-plant delay between records (overrides config.DELAY_BETWEEN_RECORDS)
) -> List[Dict]:
    """
    Login then generate one Transit Pass per record.
    Returns records list with '_status' and '_pdf' fields added.

    pdf_folder: override the default PDF save folder (config.PDF_SAVE_FOLDER).
    """
    # Pass pdf_folder directly into the engine as an instance variable.
    # NEVER mutate config.PDF_SAVE_FOLDER — it's a global shared across all threads,
    # so setting it here would corrupt the PDF path for any other plant running in parallel.
    engine = TransitPassAutomation(
        log_fn=log_fn,
        otp_fn=otp_fn,
        progress_fn=progress_fn,
        headless=headless,
        mode=mode,
        chrome_profile_dir=chrome_profile_dir,
        pdf_folder=pdf_folder,
    )
    try:
        await engine.start()

        # ── Stop-event watcher — closes browser immediately when triggered ──
        _watcher_task = None
        if stop_event is not None:
            async def _stop_watcher():
                while not engine._stop:
                    if stop_event.is_set():
                        engine._stop = True
                        log_fn("⏹️ Stop triggered — closing browser now…")
                        try:
                            await engine.close()
                        except Exception:
                            pass
                        return
                    await asyncio.sleep(0.5)
            _watcher_task = asyncio.create_task(_stop_watcher())

        # Login
        ok = await engine.login(username, password)
        if not ok:
            log_fn("__ERROR__❌ Login Failed!|Wrong username or password, or the EPermit site is unavailable.|Close the Chrome browser and try again with correct credentials.")
            log_fn("❌ Login failed. All records marked as failed.")
            for r in records:
                r["_status"] = "❌ Login Failed"
                r["_pdf"]    = ""
            return records

        total = len(records)
        log_fn(f"📋 Processing {total} record(s) — PDFs → {Path(config.PDF_SAVE_FOLDER).resolve()}")

        for i, record in enumerate(records):
            if engine._stop:
                log_fn("⏹️  Automation stopped by user.")
                # Emit skipped signals for all remaining records (current + rest)
                # so the live Pending counter reaches zero and counts stay accurate.
                for _sk_rec in records[i:]:
                    log_fn("__RECORD_DONE__skipped")
                break

            log_fn(f"\n{'─'*55}")
            log_fn(f"🔄 Record {i+1}/{total}: Vehicle={record.get('vehicle_no','?')}  "
                   f"Stat={record.get('stationary_no','?')}")
            log_fn(f"{'─'*55}")

            result, pdf_path = await engine.process_record(record)

            record["_status"] = (
                "✅ Success" if result == "success" else
                "⏭️ Skipped" if result == "skipped" else
                "❌ Failed"
            )
            record["_pdf"] = pdf_path or ""

            if pdf_path:
                log_fn(f"__PDF__{pdf_path}")   # signal app.py to add download button

            # ── Live stat update signal ──────────────────────────────────────
            # app.py drains this to update the Total/Success/Failed/Pending
            # boxes in real-time after every record, without waiting for the
            # final __RESULTS__ dump at the end of the batch.
            log_fn(f"__RECORD_DONE__{result}")
            # Emit progress immediately after RECORD_DONE so both signals
            # reach the UI queue together — keeps progress bar in sync.
            if progress_fn:
                progress_fn(i + 1, total)

            # ── Stop on failure ──────────────────────────────────────────────
            if result == "failed" and config.STOP_ON_FAILURE:
                log_fn("🛑 STOP_ON_FAILURE is ON — stopping automation after this failure.")
                log_fn(f"   Remaining {total - (i + 1)} record(s) will be marked as skipped.")
                # Mark all remaining records as skipped and emit progress for each
                for j, remaining_record in enumerate(records[i + 1:], start=i + 1):
                    remaining_record["_status"] = "⏭️ Skipped (stopped on failure)"
                    remaining_record["_pdf"]    = ""
                    log_fn(f"__RECORD_DONE__skipped")
                    if progress_fn:
                        progress_fn(j + 1, total)
                break

            # Brief pause between records (not after the last one)
            if i < total - 1 and not engine._stop:
                _delay = delay if delay is not None else config.DELAY_BETWEEN_RECORDS
                log_fn(f"⏱️  Waiting {_delay}s before next record…")
                await asyncio.sleep(_delay)

        s = sum(1 for r in records if "✅" in r.get("_status", ""))
        f = sum(1 for r in records if "❌" in r.get("_status", ""))
        log_fn(f"\n{'═'*55}")
        log_fn(f"🎉 Batch complete!  ✅ {s} succeeded  ❌ {f} failed  (total {total})")
        log_fn(f"📁 PDFs saved to: {Path(config.PDF_SAVE_FOLDER).resolve()}")
        log_fn(f"{'═'*55}")

    except MDLIDNotFoundError as mdl_err:
        # ── MDL ID mismatch — clear, actionable popup, stop entire plant ──
        # Emit a failed signal for the record that triggered this error so the
        # live count in the UI accounts for it.
        log_fn("__RECORD_DONE__failed")
        mdl_id   = mdl_err.mdl_id
        avail    = mdl_err.available
        avail_str = ", ".join(avail[:8]) if avail else "(no options loaded)"
        log_fn(
            f"__ERROR__"
            f"🔴 MDL ID Not Found in Dropdown!"
            f"|"
            f"Excel MDL ID: '{mdl_id}' does not match any option in the portal dropdown.\n"
            f"Available options in portal: {avail_str}"
            f"|"
            f"Fix the MDL ID in your Excel file to exactly match one of the portal options "
            f"(e.g. '{avail[0].split()[0]}'), then re-upload and restart this plant."
            if avail else
            f"__ERROR__"
            f"🔴 MDL ID Not Found in Dropdown!"
            f"|"
            f"Excel MDL ID: '{mdl_id}' does not match any option in the portal dropdown. "
            f"The dropdown may still be loading or the MDL ID may be invalid."
            f"|"
            f"Check that the MDL ID in your Excel is correct, then re-upload and restart this plant."
        )
        log_fn(f"🛑 Plant stopped — MDL ID '{mdl_id}' not found. Fix Excel and restart.")
    except Exception as e:
        _short = str(e)[:300]
        log_fn(f"__ERROR__💥 Automation Error!|{_short}|Close the Chrome browser and try again. If the problem persists, check your credentials and internet connection.")
        log_fn(f"💥 Fatal error: {e}\n{traceback.format_exc()}")
    finally:
        # Cancel the stop-event watcher if it's still running
        if _watcher_task is not None and not _watcher_task.done():
            _watcher_task.cancel()
        await engine.close()


    return records
