from __future__ import annotations

from apps.oa.runtime import collection_budget
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, replace
import html
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import signal
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List
from apps.oa.approvals.source_policy import SourcePolicy
from apps.oa.approvals.sources import downloads as attachments, travel_hotel, travel_invoices
from apps.oa.approvals.sources.travel_evidence import (
    ATTACHMENT_ID_RE as TRIP_ATTACHMENT_ID_RE,
    CandidateObservation,
    attachment_id as _attachment_id_from_url,
    expense_invoice_identity,
    merge_inventory as _merge_attachment_inventory,
    page_pending as _trip_page_pending,
    sso_rejection,
)
from apps.oa.runtime import slots as resource_slots

TRIP_ATTACHMENT_PATH_MARKERS = ("/opera/getFile/", "/opera/share/open/")
TRIP_BASE_API_PATH = "/fcecf/fcc/pcapi/COMM_B2G_LoadBxdBaseInfoDetails"
TRIP_EXPENSE_API_PATH = "/fcecf/fcc/pcapi/COMM_B2G_LoadBxmxList"
TRIP_ATTACHMENT_API_PATHS = {TRIP_BASE_API_PATH, TRIP_EXPENSE_API_PATH}
DEFAULT_TRAVEL_BROWSER_CAPACITY = 2
MAX_TRAVEL_BROWSER_CAPACITY = 8
BROWSER_CLEANUP_SECONDS = 15


def _travel_browser_capacity() -> int:
    raw = str(os.environ.get("OA_TRAVEL_BROWSER_CAPACITY") or "").strip()
    try:
        configured = int(raw or DEFAULT_TRAVEL_BROWSER_CAPACITY)
    except Exception:
        configured = DEFAULT_TRAVEL_BROWSER_CAPACITY
    return min(max(1, configured), MAX_TRAVEL_BROWSER_CAPACITY)


def _browser_slot_timeout(timeout_sec: int) -> float:
    return max(30.0, float(timeout_sec) * 2.0)


def _attachment_name(raw_name: str, url: str) -> str:
    value = html.unescape(str(raw_name or "")).strip()
    if value:
        parsed_value = urllib.parse.urlparse(value)
        if parsed_value.path and ("/" in value or "\\" in value):
            value = urllib.parse.unquote(Path(parsed_value.path).name)
    if not value:
        value = urllib.parse.unquote(Path(urllib.parse.urlparse(url).path).name)
    return attachments.safe_filename(value, "attachment.bin")


class _TripAttachmentDomParser(HTMLParser):
    def __init__(self, *, base_url: str, download_url) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.download_url = download_url
        self.candidates: List[Dict[str, str]] = []

    def _start(self, tag: str, raw_attrs: List[tuple[str, str | None]]) -> None:
        attrs = {str(key or "").lower(): str(value or "") for (key, value) in raw_attrs}
        if tag not in {"a", "img", "object", "embed"}:
            return
        raw_url = str(attrs.get("href") or attrs.get("src") or attrs.get("data") or "")
        url = self.download_url(raw_url, base_url=self.base_url)
        if not url:
            return
        raw_name = str(
            attrs.get("data-file-name")
            or attrs.get("data-name")
            or attrs.get("title")
            or attrs.get("alt")
            or attrs.get("download")
            or ""
        )
        self.candidates.append({"url": url, "name": _attachment_name(raw_name, url)})

    def handle_starttag(self, tag: str, attrs: List[tuple[str, str | None]]) -> None:
        self._start(tag.lower(), attrs)

    def handle_startendtag(self, tag: str, attrs: List[tuple[str, str | None]]) -> None:
        self._start(tag.lower(), attrs)


class _TravelReadDeadline(BaseException):
    pass


@contextmanager
def _wall_clock_timeout(timeout_sec: int):
    if threading.current_thread() is not threading.main_thread() or not hasattr(
        signal, "SIGALRM"
    ):
        yield
        return
    previous_handler = signal.getsignal(signal.SIGALRM)

    def _raise_timeout(_signum, _frame):
        raise _TravelReadDeadline("商旅页面读取超时")

    signal.signal(signal.SIGALRM, _raise_timeout)
    signal.setitimer(signal.ITIMER_REAL, max(1, int(timeout_sec)))
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)


def _read_stable_body_text(page: Any, *, timeout_sec: int) -> str:
    deadline = time.monotonic() + max(1, timeout_sec)
    text = ""
    while True:
        text = page.locator("body").inner_text(
            timeout=max(1000, min(timeout_sec * 1000, 3000))
        )
        if text and (not _trip_page_pending(text)):
            return text
        if time.monotonic() >= deadline:
            return text
        page.wait_for_timeout(500)


def _activate_attachment_tab(root: Any, *, timeout_sec: float) -> bool:
    for lookup in (
        lambda: root.get_by_role("tab", name="附件信息", exact=True),
        lambda: root.get_by_text("附件信息", exact=True),
    ):
        try:
            locator = lookup()
            count = locator.count()
        except Exception:
            continue
        for index in range(count):
            try:
                target = locator.nth(index)
                if not target.is_visible():
                    continue
                target.click(timeout=max(1000, min(int(timeout_sec * 1000), 5000)))
                return True
            except Exception:
                continue
    return False


def _browser_roots(page: Any) -> List[Any]:
    roots = [page]
    try:
        frames = list(getattr(page, "frames", []) or [])
        main_frame = getattr(page, "main_frame", None)
    except Exception:
        return roots
    seen = {id(page)}
    for frame in frames:
        if frame is main_frame or id(frame) in seen:
            continue
        seen.add(id(frame))
        roots.append(frame)
    return roots


class _CandidateCapture:
    def __init__(self, policy):
        self.policy = policy
        self.resources = []
        self.inventory = []
        self.hotel_orders = []
        self.expenses = None
        self.report = None
        self.attachment_list_sources = set()
        self.expense_identity = None
        self.expense_identity_conflict = False
        self.diagnostics = []

    def observe(self, response):
        self._capture_attachment_response(response)
        self._capture_hotel_order_response(response)

    def bound_expenses(self, marker):
        if self.expenses is None or self.expense_identity_conflict:
            return (), False
        rows = self.expenses
        if self.report is not None:
            report_marker, batch = self.report
            if report_marker != marker:
                return (), False
            if batch:
                row_ids = {row.get("id") for row in rows if isinstance(row.get("id"), str) and row["id"]}
                verified = len(row_ids) == len(rows) and all(
                    row.get("bxpch") == batch and row.get("bxdh") in (None, "", marker) for row in rows
                )
                return (tuple(rows), True) if verified else ((), False)
        return (tuple(rows), False) if marker and all(row.get("bxdh") == marker for row in rows) else ((), False)

    def _trip_attachment_url(self, raw_url: str, *, base_url: str) -> str:
        value = str(raw_url or "").strip()
        if not value or value.startswith(("#", "javascript:", "data:", "blob:")):
            return ""
        url = urllib.parse.urljoin(base_url, html.unescape(value))
        parsed = urllib.parse.urlparse(url)
        trip_host = urllib.parse.urlparse(self.policy.travel_origin).hostname or ""
        if parsed.scheme != "https" or parsed.hostname != trip_host:
            return ""
        if not any(
            (
                marker.lower() in parsed.path.lower()
                for marker in TRIP_ATTACHMENT_PATH_MARKERS
            )
        ):
            return ""
        if not TRIP_ATTACHMENT_ID_RE.search(parsed.path):
            return ""
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, parsed.query, "")
        )

    def _attachment_resources_from_dom(
        self, markup: str, *, base_url: str
    ) -> List[Dict[str, Any]]:
        parser = _TripAttachmentDomParser(
            base_url=base_url, download_url=self._trip_attachment_url
        )
        try:
            parser.feed(str(markup or ""))
        except Exception:
            return []
        resources: List[Dict[str, Any]] = []
        seen_urls: set[str] = set()
        for candidate in parser.candidates:
            url = str(candidate.get("url") or "")
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            resources.append(
                {
                    "id": _attachment_id_from_url(url),
                    "name": str(candidate.get("name") or "attachment.bin"),
                    "downloadUrl": url,
                    "allowExtraDownloadHost": True,
                    "source": "travel_platform",
                }
            )
        return resources

    def _attachment_resources_from_api_payload(
        self, payload: Any
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        inventory = []
        resources: List[Dict[str, Any]] = []
        seen_urls: set[str] = set()
        attachment_list_seen = False

        def add_attachment(item: Any, path: str, owner: str) -> None:
            if not isinstance(item, dict):
                inventory.append(
                    {
                        "stage": "attachment_inventory",
                        "reason": "record_invalid",
                        "source_path": path,
                    }
                )
                return
            raw_path = html.unescape(str(item.get("fjdz") or "")).strip()
            url = self._trip_attachment_url(
                raw_path, base_url=f"{self.policy.travel_origin}/"
            )
            if not url:
                relative_path = raw_path.lstrip("/")
                if relative_path.partition("/")[0].isdigit():
                    url = self._trip_attachment_url(
                        f"/fcfile/fcc/opera/getFile/{relative_path}",
                        base_url=f"{self.policy.travel_origin}/",
                    )
            placeholder = (
                all((key in item for key in ("fjdz", "fjmc", "fjlx")))
                and all(
                    (
                        item.get(key) in (None, "")
                        for key in ("fjdz", "fjmc", "fjlx", "wbfjdz", "fjwb")
                    )
                )
                and (item.get("fjdx") in (None, "", 0, "0"))
            )
            record = {
                "stage": "attachment_inventory",
                "source_path": path,
                "reason": "downloadable"
                if url
                else "empty_placeholder"
                if placeholder
                else "resource_address_invalid"
                if raw_path
                else "resource_address_missing",
            }
            for key, value in (
                ("attachment_ref", item.get("id")),
                ("owner_ref", owner),
            ):
                if isinstance(value, str) and re.fullmatch(
                    "[A-Za-z0-9_-]{1,80}", value
                ):
                    record[key] = value
            if url:
                record["file_ref"] = _attachment_id_from_url(url)
            inventory.append(record)
            if not url or url in seen_urls:
                return
            seen_urls.add(url)
            resources.append(
                {
                    "id": _attachment_id_from_url(url),
                    "name": _attachment_name(str(item.get("fjmc") or ""), url),
                    "downloadUrl": url,
                    "allowExtraDownloadHost": True,
                    "source": "travel_platform",
                }
            )

        def walk(value: Any, path: str = "payload", owner: str = "main") -> None:
            nonlocal attachment_list_seen
            if isinstance(value, dict):
                owner = str(value.get("id") or owner)
                for key, child in value.items():
                    if not re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,63}", str(key)):
                        continue
                    child_path = path + "." + str(key)
                    if str(key).lower() == "fjlist":
                        if isinstance(child, list):
                            attachment_list_seen = True
                            for index, item in enumerate(child):
                                add_attachment(item, f"{child_path}[{index}]", owner)
                        else:
                            inventory.append(
                                {
                                    "stage": "attachment_inventory",
                                    "reason": "list_invalid",
                                    "source_path": child_path,
                                }
                            )
                    else:
                        walk(child, child_path, owner)
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    walk(child, f"{path}[{index}]", owner)

        walk(payload)
        return resources, inventory, attachment_list_seen

    def _capture_attachment_response(self, response: Any) -> None:
        (resources, diagnostics, inventory) = (
            self.resources,
            self.diagnostics,
            self.inventory,
        )
        parsed = urllib.parse.urlparse(str(getattr(response, "url", "") or ""))
        trip_host = urllib.parse.urlparse(self.policy.travel_origin).hostname or ""
        if parsed.hostname != trip_host or parsed.path not in TRIP_ATTACHMENT_API_PATHS:
            return
        self.attachment_list_sources.discard(parsed.path)
        if parsed.path == TRIP_BASE_API_PATH:
            self.report = None
        try:
            payload = response.json()
            if (
                not isinstance(payload, dict)
                or payload.get("success") is not True
                or (not isinstance(payload.get("result"), (dict, list)))
                or (not 200 <= getattr(response, "status", 200) < 300)
            ):
                inventory.append(
                    {"stage": "attachment_inventory", "reason": "response_invalid"}
                )
                return
            discovered, observed, attachment_list_seen = self._attachment_resources_from_api_payload(
                payload
            )
            if attachment_list_seen:
                self.attachment_list_sources.add(parsed.path)
            if parsed.path == TRIP_BASE_API_PATH and isinstance(payload["result"], dict):
                main = payload["result"].get("bxdzb")
                if isinstance(main, dict):
                    self.report = (main.get("bxdh"), main.get("bxpch"))
            _merge_attachment_inventory(inventory, observed)
        except Exception as error:
            inventory.append(
                {"stage": "attachment_inventory", "reason": "response_invalid"}
            )
            diagnostics.append(
                {
                    "stage": "attachment_api",
                    "reason": "attachment_response_invalid",
                    "http_status": getattr(response, "status", 200),
                    "exception_type": type(error).__name__,
                }
            )
            return
        seen_urls = {str(item.get("downloadUrl") or "") for item in resources}
        for item in discovered:
            url = str(item.get("downloadUrl") or "")
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            resources.append(item)

    def _capture_hotel_order_response(self, response: Any) -> None:
        (orders, diagnostics) = (self.hotel_orders, self.diagnostics)
        parsed = urllib.parse.urlparse(str(getattr(response, "url", "") or ""))
        trip_host = urllib.parse.urlparse(self.policy.travel_origin).hostname or ""
        if parsed.hostname != trip_host or parsed.path != TRIP_EXPENSE_API_PATH:
            return
        self.expenses = None
        try:
            payload = response.json()
            discovered = travel_hotel.orders_from_expenses(payload)
            result = payload.get("result") if isinstance(payload, dict) else None
            rows = result.get("bxmxList") if isinstance(result, dict) else result
            if getattr(response, "status", 200) == 200 and payload.get("success") is True and isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
                self.expenses = rows
                identity = expense_invoice_identity(rows)
                self.expense_identity_conflict |= self.expense_identity is not None and self.expense_identity != identity
                self.expense_identity = identity
            if isinstance(payload, dict) and payload.get("success") is False:
                diagnostics.append(
                    {
                        "stage": "expense_api",
                        "reason": "expense_api_failed",
                        "http_status": getattr(response, "status", 200),
                        "api_success": False,
                    }
                )
        except Exception as error:
            diagnostics.append(
                {
                    "stage": "expense_api",
                    "reason": "expense_response_invalid",
                    "http_status": getattr(response, "status", 200),
                    "exception_type": type(error).__name__,
                }
            )
            return
        for item in discovered:
            if item not in orders:
                orders.append(item)


class _CandidateSession:
    def __init__(
        self,
        context,
        policy,
        url,
        *,
        deadline,
        budget,
        headless,
        expected_resource_count,
        expected_marker="",
        include_travel_order_invoices=False,
    ):
        (self.context, self.policy, self.url) = (context, policy, url)
        (self.deadline, self.budget) = (deadline, budget)
        (self.headless, self.expected_resource_count) = (
            headless,
            expected_resource_count,
        )
        self.page = context.new_page()
        self.capture = _CandidateCapture(policy)
        self.page.on("response", self.capture.observe)
        self.stage = "navigation"
        self.hotel_details = []
        self.expected_marker = expected_marker
        self.include_travel_order_invoices = include_travel_order_invoices

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        with collection_budget.phase("travel_page_cleanup", BROWSER_CLEANUP_SECONDS):
            self.page.close()

    def read(self):
        try:
            response = self.page.goto(
                self.url,
                wait_until="domcontentloaded",
                timeout=max(1000, int(self.budget * 1000)),
            )
            status = getattr(response, "status", 200)
            if status >= 400:
                return CandidateObservation.failure(
                    "navigation",
                    "login_required" if status in {401, 403} else "page_http_failed",
                    headless=self.headless,
                    http_status=status,
                )
            self.page.wait_for_timeout(200)
            rejection = sso_rejection(self.page.url, self.policy.travel_origin)
            if rejection:
                return CandidateObservation.failure("session", rejection, headless=self.headless)
            self.stage = "page"
            initial_text = _read_stable_body_text(
                self.page, timeout_sec=max(1, int(self.deadline - time.monotonic()))
            )
            self._read_hotel_details()
            self.stage = "attachment_scan"
            snapshot = self._read_attachment_snapshot(
                timeout_sec=max(0.5, self.deadline - time.monotonic())
            )
            return self._observation(initial_text, snapshot)
        except Exception as error:
            from playwright.sync_api import TimeoutError as BrowserTimeout

            failed = CandidateObservation.failure(
                self.stage, "browser_deadline" if isinstance(error, BrowserTimeout)
                else f"{self.stage}_failed", headless=self.headless, error=error,
            )
            return replace(failed, diagnostics=(*failed.diagnostics, *self.hotel_diagnostics()))

    def _read_hotel_details(self):
        self.stage = "hotel_detail"
        browser = self._hotel_browser()
        for index, detail in enumerate(travel_hotel.read_details(
            self.context.request, self.capture.hotel_orders,
            origin=self.policy.travel_origin,
            timeout_sec=max(0.5, self.deadline - time.monotonic()),
        )):
            self.hotel_details.append(detail)
            collection_budget.record_read({
                "scope": "hotel_order", "status": detail["read_status"],
                "diagnostics": [travel_hotel.detail_diagnostic(detail, index, browser)],
            })

    def _hotel_browser(self):
        return "headless" if self.headless else "visible"

    def hotel_diagnostics(self):
        return tuple(travel_hotel.detail_diagnostic(detail, index, self._hotel_browser())
                     for index, detail in enumerate(self.hotel_details))

    def _observation(self, initial_text, snapshot):
        expense_rows, report_batch_bound = self.capture.bound_expenses(self.expected_marker)
        invoices = []
        if self.include_travel_order_invoices:
            expenses = ([{**row, "bxdh": self.expected_marker} for row in expense_rows]
                        if report_batch_bound else self.capture.expenses)
            if self.capture.expense_identity_conflict:
                expenses = None
            invoices = travel_invoices.read_invoices(
                self.context.request, expenses,
                marker=self.expected_marker,
                origin=self.policy.travel_origin,
                timeout_sec=max(0.1, self.deadline - time.monotonic()),
            )
        text = str(snapshot.get("text") or initial_text)
        if initial_text and initial_text not in text:
            text = f"{initial_text}\n{text}".strip()
        observed = list(snapshot.get("resources") or [])
        resources = observed if snapshot.get("resource_scan_stable") else []
        invoice_resources = [invoice["resource"] for record in invoices for invoice in record["invoices"] if "resource" in invoice]
        if resources or invoice_resources:
            try:
                cookie = self._ephemeral_trip_cookie_header(
                    self.context.cookies([self.policy.travel_origin])
                )
            except Exception:
                cookie = ""
            if cookie:
                for resource in resources + invoice_resources:
                    resource["_ephemeral_cookie_header"] = cookie
        status = "resources_found" if resources else "read_failed"
        if (
            not resources
            and snapshot.get("attachment_tab_activated")
            and snapshot.get("empty_scan_stable")
        ):
            status = "empty"
        elif (
            not resources
            and (not snapshot.get("attachment_tab_activated"))
            and (not observed)
        ):
            status = "tab_unavailable"
        mode = "headless" if self.headless else "visible"
        return CandidateObservation(
            text,
            tuple(resources),
            status,
            tuple(self.capture.inventory),
            tuple(self.hotel_details),
            mode,
            tuple(({**item, "browser": mode} for item in self.capture.diagnostics)),
            order_invoices=tuple(invoices),
            expense_rows=expense_rows,
            native_inventory_verified=report_batch_bound and bool(self.capture.attachment_list_sources),
        )

    def _ephemeral_trip_cookie_header(self, cookies: List[Dict[str, Any]]) -> str:
        trip_host = urllib.parse.urlparse(self.policy.travel_origin).hostname or ""
        values: List[str] = []
        for cookie in cookies:
            if not isinstance(cookie, dict):
                continue
            domain = str(cookie.get("domain") or "").strip().lower().lstrip(".")
            if not domain or not (
                trip_host == domain or trip_host.endswith(f".{domain}")
            ):
                continue
            name = str(cookie.get("name") or "").strip()
            value = str(cookie.get("value") or "")
            if name:
                values.append(f"{name}={value}")
        return "; ".join(values)

    def _browser_snapshot(self, page: Any, *, fallback_url: str) -> Dict[str, Any]:
        texts: List[str] = []
        resources: List[Dict[str, Any]] = []
        seen_texts: set[str] = set()
        seen_urls: set[str] = set()
        content_scan_failed = False
        for root in _browser_roots(page):
            try:
                text = str(root.locator("body").inner_text(timeout=1000) or "").strip()
            except Exception:
                text = ""
            if text and text not in seen_texts:
                seen_texts.add(text)
                texts.append(text)
            try:
                markup = root.content()
            except Exception:
                content_scan_failed = True
                continue
            base_url = str(
                getattr(root, "url", "") or getattr(page, "url", "") or fallback_url
            )
            for resource in self.capture._attachment_resources_from_dom(
                markup, base_url=base_url
            ):
                url = str(resource.get("downloadUrl") or "")
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                resources.append(resource)
        return {
            "text": "\n".join(texts),
            "resources": resources,
            "content_scan_failed": content_scan_failed,
        }

    def _read_attachment_snapshot(self, *, timeout_sec: float) -> Dict[str, Any]:
        (page, url) = (self.page, self.url)
        expected_resource_count = self.expected_resource_count
        response_resources = self.capture.resources
        snapshot: Dict[str, Any] = {"text": "", "resources": []}
        previous: tuple[tuple[str, str], ...] | None = None
        stable_rounds = 0
        stable_empty_rounds = 0
        activated_roots: set[int] = set()
        deadline = time.monotonic() + max(0.5, float(timeout_sec))
        while True:
            for root in _browser_roots(page):
                root_id = id(root)
                if root_id not in activated_roots and _activate_attachment_tab(
                    root, timeout_sec=timeout_sec
                ):
                    activated_roots.add(root_id)
            snapshot = self._browser_snapshot(page, fallback_url=url)
            seen_urls = {
                str(item.get("downloadUrl") or "")
                for item in snapshot.get("resources", [])
            }
            for item in response_resources or []:
                item_url = str(item.get("downloadUrl") or "")
                if not item_url or item_url in seen_urls:
                    continue
                seen_urls.add(item_url)
                snapshot.setdefault("resources", []).append(item)
            fingerprint = tuple(
                sorted(
                    (
                        (str(item.get("id") or ""), str(item.get("downloadUrl") or ""))
                        for item in snapshot.get("resources", [])
                    )
                )
            )
            if snapshot.get("content_scan_failed"):
                previous = None
                stable_rounds = 0
            elif fingerprint == previous:
                stable_rounds += 1
            else:
                previous = fingerprint
                stable_rounds = 1
            if fingerprint:
                stable_empty_rounds = 0
                count_complete = (
                    expected_resource_count is None
                    or len(fingerprint) >= expected_resource_count
                )
                if stable_rounds >= 3 and count_complete:
                    snapshot["resource_scan_stable"] = True
                    break
            else:
                stable_empty_rounds = (
                    stable_empty_rounds + 1
                    if not snapshot.get("content_scan_failed")
                    else 0
                )
                if (
                    stable_empty_rounds >= 3
                    and activated_roots
                    and (expected_resource_count == 0 or (self.capture.attachment_list_sources
                         and self.capture.bound_expenses(self.expected_marker)[1]))
                ):
                    break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            page.wait_for_timeout(max(1, min(500, int(remaining * 1000))))
        snapshot.setdefault("resource_scan_stable", False)
        snapshot["attachment_tab_activated"] = bool(activated_roots)
        snapshot["empty_scan_stable"] = stable_empty_rounds >= 3
        return snapshot


def _persistent_read_value(value):
    if isinstance(value, dict):
        return {key: _persistent_read_value(item) for key, item in value.items()
                if not key.startswith('_ephemeral_')}
    if isinstance(value, (tuple, list)):
        return [_persistent_read_value(item) for item in value]
    return value


class _BrowserAttempt:
    def __init__(
        self,
        policy,
        urls,
        *,
        timeout_sec,
        storage_state,
        headless,
        expected_marker,
        expected_resource_count,
        include_travel_order_invoices=False,
    ):
        (self.policy, self.urls) = (policy, urls)
        (self.timeout_sec, self.storage_state, self.headless) = (
            timeout_sec,
            storage_state,
            headless,
        )
        (self.expected_marker, self.expected_resource_count) = (
            expected_marker,
            expected_resource_count,
        )
        self.results = []
        self.include_travel_order_invoices = include_travel_order_invoices

    def read(self):
        try:
            from playwright.sync_api import sync_playwright
        except Exception as error:
            return [
                CandidateObservation.failure(
                    "browser",
                    "browser_unavailable",
                    headless=self.headless,
                    error=error,
                )
            ]
        try:
            stack = ExitStack()
            browser = None
            read_status = "interrupted"
            try:
                with collection_budget.phase("travel_browser", max(1, self.timeout_sec)):
                    self.deadline = time.monotonic() + max(1, self.timeout_sec)
                    playwright = stack.enter_context(sync_playwright())
                    launch = {
                        "headless": self.headless,
                        "timeout": max(1, int((self.deadline - time.monotonic()) * 1000)),
                    }
                    if Path(str(self.policy.browser.chrome_binary)).exists():
                        launch["executable_path"] = str(
                            self.policy.browser.chrome_binary
                        )
                    browser = playwright.chromium.launch(**launch)
                    context = browser.new_context(storage_state=self.storage_state)
                    self._read_candidates(context)
            except Exception as error:
                self.results.append(CandidateObservation.failure(
                    "browser", "browser_deadline" if isinstance(error, _TravelReadDeadline) else "browser_failed",
                    headless=self.headless, error=error))
                read_status = "failed"
            else:
                read_status = "complete" if any(item.assess(
                    expected_marker=self.expected_marker,
                    expected_resource_count=self.expected_resource_count).attempt_complete
                    for item in self.results) else "incomplete"
            finally:
                try:
                    self._checkpoint(read_status)
                finally:
                    with collection_budget.phase("travel_browser_cleanup", BROWSER_CLEANUP_SECONDS):
                        try:
                            if browser is not None:
                                browser.close()
                        finally:
                            stack.close()
        except (_TravelReadDeadline, Exception) as error:
            self.results.append(
                CandidateObservation.failure(
                    "browser",
                    "browser_deadline"
                    if isinstance(error, _TravelReadDeadline)
                    else "browser_failed",
                    headless=self.headless,
                    error=error,
                )
            )
        return self.results

    def _checkpoint(self, status, *, scope="attempt"):
        observations = []
        for item in self.results:
            assessment = item.assess(expected_marker=self.expected_marker,
                expected_resource_count=self.expected_resource_count)
            record = asdict(item if assessment.attempt_complete else replace(item, hotel_details=()))
            record['download_resource_count'] = len(record.pop('download_targets'))
            observations.append(_persistent_read_value(record))
        collection_budget.record_read({"status": status, "scope": scope, "observations": observations})

    def _read_candidates(self, context):
        deadline = self.deadline
        for index, url in enumerate(self.urls):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.results.append(
                    CandidateObservation.failure(
                        "browser", "browser_deadline", headless=self.headless
                    )
                )
                break
            budget = max(1.0, remaining / max(1, len(self.urls) - index))
            with _CandidateSession(
                context,
                self.policy,
                url,
                deadline=min(deadline, time.monotonic() + budget),
                budget=budget,
                headless=self.headless,
                expected_resource_count=self.expected_resource_count,
                expected_marker=self.expected_marker,
                include_travel_order_invoices=self.include_travel_order_invoices,
            ) as candidate:
                try:
                    observation = candidate.read()
                except _TravelReadDeadline as error:
                    failed = CandidateObservation.failure(
                        "browser", "browser_deadline", headless=self.headless, error=error,
                    )
                    self.results.append(replace(failed,
                        diagnostics=(*failed.diagnostics, *candidate.hotel_diagnostics())))
                    self._checkpoint("interrupted", scope="candidate")
                    break
                self.results.append(observation)
                assessment = observation.assess(expected_marker=self.expected_marker,
                    expected_resource_count=self.expected_resource_count)
                self._checkpoint("complete" if assessment.attempt_complete else "incomplete", scope="candidate")
                if any(item.get("reason", "").startswith("travel_sso_")
                       for item in observation.diagnostics) or assessment.attempt_complete:
                    break


class BrowserAdapter:
    def __init__(self, policy: SourcePolicy, *, include_travel_order_invoices=False):
        self.policy = policy
        self.include_travel_order_invoices = include_travel_order_invoices

    def read_attempt(
        self,
        urls,
        *,
        timeout_sec,
        storage_state,
        headless,
        expected_marker,
        expected_resource_count,
    ):
        name = "travel-browser" if headless else "visible-browser"
        capacity = _travel_browser_capacity() if headless else 1
        try:
            with resource_slots.acquire(
                name, capacity=capacity, timeout_sec=_browser_slot_timeout(timeout_sec)
            ):
                return _BrowserAttempt(
                    self.policy,
                    urls,
                    timeout_sec=timeout_sec,
                    storage_state=storage_state,
                    headless=headless,
                    expected_marker=expected_marker,
                    expected_resource_count=expected_resource_count,
                    include_travel_order_invoices=self.include_travel_order_invoices,
                ).read()
        except resource_slots.ResourceSlotTimeout as error:
            return [
                CandidateObservation.failure(
                    "browser", "browser_slot_timeout", headless=headless, error=error
                )
            ]

    def _cdp_endpoint(self) -> str:
        return self.policy.browser.cdp_endpoint

    def _cdp_available(self) -> bool:
        try:
            with urllib.request.urlopen(
                f"{self._cdp_endpoint()}/json/version", timeout=2
            ) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _wait_for_cdp(self, timeout_sec: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() <= deadline:
            if self._cdp_available():
                return True
            time.sleep(0.25)
        return self._cdp_available()

    def ensure_available(self) -> bool:
        if self._cdp_available():
            return True
        return self._wait_for_cdp()
