"""Demo verification script for Capital.com REST API actions and trade lifecycle."""

from __future__ import annotations

import os
import sys
import time
from typing import Any

from app.capital.errors import sanitize_error_message

import requests
from dotenv import load_dotenv

DEMO_BASE_URL = "https://demo-api-capital.backend-capital.com"
CANDIDATE_EPICS = ["EURUSD", "BTCUSD", "ETHUSD", "XAUUSD", "USDJPY", "GBPUSD"]


class CapitalDemoTester:
    def __init__(self, api_key: str, identifier: str, password: str) -> None:
        self.base_url = DEMO_BASE_URL
        self.api_key = api_key
        self.identifier = identifier
        self.password = password
        self.cst: str = ""
        self.security_token: str = ""
        self.session = requests.Session()
        self.session.timeout = 20

    def _headers(self, auth: bool = True) -> dict[str, str]:
        headers = {
            "X-CAP-API-KEY": self.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if auth:
            headers["CST"] = self.cst
            headers["X-SECURITY-TOKEN"] = self.security_token
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        auth: bool = True,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> requests.Response:
        url = f"{self.base_url}{path}"
        time.sleep(0.15)
        resp = self.session.request(
            method,
            url,
            headers=self._headers(auth=auth),
            params=params,
            json=json_body,
            timeout=20,
        )
        if not resp.ok:
            error_code = ""
            try:
                payload = resp.json()
                if isinstance(payload, dict):
                    error_code = str(payload.get("errorCode") or "")
            except ValueError:
                pass
            detail = f"errorCode={error_code}" if error_code else "broker request failed"
            raise RuntimeError(
                sanitize_error_message(f"{method} {path} failed ({resp.status_code}): {detail}")
            )
        return resp

    def login(self) -> dict[str, Any]:
        resp = self._request(
            "POST",
            "/api/v1/session",
            auth=False,
            json_body={
                "identifier": self.identifier,
                "password": self.password,
                "encryptedPassword": False,
            },
        )
        self.cst = resp.headers.get("CST", "")
        self.security_token = resp.headers.get("X-SECURITY-TOKEN", "")
        if not self.cst or not self.security_token:
            raise RuntimeError("Missing CST or X-SECURITY-TOKEN in login response headers.")
        return resp.json()

    def logout(self) -> None:
        if self.cst and self.security_token:
            try:
                self._request("DELETE", "/api/v1/session")
            except Exception:
                pass


def calc_min_distance(rule: dict[str, Any] | None, ref_price: float, scaling_factor: float) -> float:
    if not rule:
        return ref_price * 0.005
    unit = str(rule.get("unit", "")).upper()
    val = float(rule.get("value", 0) or 0)
    if unit == "PERCENTAGE":
        return ref_price * (val / 100.0)
    if unit == "POINTS":
        factor = scaling_factor if scaling_factor > 0 else 1.0
        return val / factor
    return val


def run_checks() -> int:
    load_dotenv()
    api_key = os.getenv("CAPITAL_API_KEY", "").strip()
    identifier = os.getenv("CAPITAL_IDENTIFIER", "").strip()
    password = os.getenv("CAPITAL_API_PASSWORD", "").strip()

    if not api_key or not identifier or not password:
        print("ERROR: CAPITAL_API_KEY, CAPITAL_IDENTIFIER, or CAPITAL_API_PASSWORD is missing in .env")
        return 1

    tester = CapitalDemoTester(api_key, identifier, password)
    opened_deal_id: str | None = None

    try:
        # 1. Server time (no auth)
        t_resp = tester._request("GET", "/api/v1/time", auth=False).json()
        print(f"[PASS] GET /api/v1/time -> {t_resp}")

        # 2. Login to Demo
        login_data = tester.login()
        print(f"[PASS] POST /api/v1/session (Demo) -> accountId={login_data.get('currentAccountId')}")

        # 3. Ping & Session info
        tester._request("GET", "/api/v1/ping")
        sess_info = tester._request("GET", "/api/v1/session").json()
        print(f"[PASS] GET /api/v1/ping & /api/v1/session -> clientId={sess_info.get('clientId')}, currency={sess_info.get('currency')}")

        # 4. Accounts & Preferences
        accounts = tester._request("GET", "/api/v1/accounts").json().get("accounts", [])
        active_acc = next((a for a in accounts if a.get("accountId") == login_data.get("currentAccountId")), accounts[0] if accounts else {})
        bal = active_acc.get("balance", {})
        print(
            f"[PASS] GET /api/v1/accounts -> count={len(accounts)}, active={active_acc.get('accountId')} "
            f"type={active_acc.get('accountType')} balance={bal.get('balance')} {active_acc.get('currency')} "
            f"available={bal.get('available')}"
        )

        prefs = tester._request("GET", "/api/v1/accounts/preferences").json()
        hedging_mode = bool(prefs.get("hedgingMode"))
        print(f"[PASS] GET /api/v1/accounts/preferences -> hedgingMode={hedging_mode}")

        # 5. Find a TRADEABLE market from candidates
        chosen_epic = None
        chosen_details: dict[str, Any] = {}
        for epic in CANDIDATE_EPICS:
            try:
                details = tester._request("GET", f"/api/v1/markets/{epic}").json()
                status = details.get("snapshot", {}).get("marketStatus")
                if status == "TRADEABLE":
                    chosen_epic = epic
                    chosen_details = details
                    break
                print(f"[INFO] {epic} status={status} (skipping)")
            except Exception as exc:
                print(f"[INFO] {epic} lookup failed: {exc}")

        if not chosen_epic:
            print("[FAIL] No TRADEABLE candidate epic found right now.")
            return 1

        snap = chosen_details["snapshot"]
        inst = chosen_details["instrument"]
        rules = chosen_details["dealingRules"]
        bid = float(snap["bid"])
        ask = float(snap["offer"])
        scaling_factor = float(snap.get("scalingFactor") or 1.0)
        decimal_places = int(snap.get("decimalPlacesFactor") or 4)
        min_size = float(rules["minDealSize"]["value"])
        trailing_pref = rules.get("trailingStopsPreference")
        print(
            f"[PASS] GET /api/v1/markets/{chosen_epic} -> TRADEABLE bid={bid} ask={ask} "
            f"spread={round(ask - bid, decimal_places + 1)} minDealSize={min_size} "
            f"trailingStopsPreference={trailing_pref} currency={inst.get('currency')}"
        )

        # 6. Historical prices & Client sentiment
        prices = tester._request(
            "GET", f"/api/v1/prices/{chosen_epic}", params={"resolution": "MINUTE_15", "max": 5}
        ).json()
        candles = prices.get("prices", [])
        print(f"[PASS] GET /api/v1/prices/{chosen_epic} -> candles={len(candles)}, lastCloseBid={candles[-1]['closePrice']['bid'] if candles else None}")

        try:
            sentiment = tester._request("GET", f"/api/v1/clientsentiment/{chosen_epic}").json()
            print(
                f"[PASS] GET /api/v1/clientsentiment/{chosen_epic} -> "
                f"long={sentiment.get('longPositionPercentage')}% short={sentiment.get('shortPositionPercentage')}%"
            )
        except Exception as exc:
            print(f"[WARN] Client sentiment unavailable for {chosen_epic}: {exc}")

        # 7. Existing positions & working orders
        pos_before = tester._request("GET", "/api/v1/positions").json().get("positions", [])
        wo_before = tester._request("GET", "/api/v1/workingorders").json().get("workingOrders", [])
        print(f"[PASS] GET /positions ({len(pos_before)}) & /workingorders ({len(wo_before)})")

        # 8. Open tiny BUY position with valid SL and TP
        min_stop_dist = calc_min_distance(rules.get("minStopOrProfitDistance"), ask, scaling_factor)
        safe_dist = max(min_stop_dist * 2.5, ask * 0.004)
        sl_1 = round(ask - safe_dist, decimal_places)
        tp_1 = round(ask + safe_dist * 1.5, decimal_places)

        open_payload = {
            "epic": chosen_epic,
            "direction": "BUY",
            "size": min_size,
            "stopLevel": sl_1,
            "profitLevel": tp_1,
        }
        open_resp = tester._request("POST", "/api/v1/positions", json_body=open_payload).json()
        deal_ref = open_resp["dealReference"]
        print(f"[PASS] POST /api/v1/positions -> dealReference={deal_ref}, size={min_size}, SL={sl_1}, TP={tp_1}")

        time.sleep(0.5)
        confirm_open = tester._request("GET", f"/api/v1/confirms/{deal_ref}").json()
        deal_status = confirm_open.get("dealStatus")
        affected = confirm_open.get("affectedDeals", [])
        if deal_status != "ACCEPTED" or not affected:
            raise RuntimeError(f"Open order not accepted: {confirm_open}")
        opened_deal_id = affected[0]["dealId"]
        fill_level = confirm_open.get("level")
        print(
            f"[PASS] GET /api/v1/confirms/{deal_ref} -> status={deal_status} dealId={opened_deal_id} "
            f"fillLevel={fill_level} size={confirm_open.get('size')}"
        )

        # 9. Verify position exists via GET /api/v1/positions/{dealId}
        pos_detail = tester._request("GET", f"/api/v1/positions/{opened_deal_id}").json()
        pos_obj = pos_detail.get("position", {})
        if not pos_obj:
            raise RuntimeError("Opened Demo position could not be read back")
        if abs(float(pos_obj.get("stopLevel") or 0) - sl_1) > 10 ** (-decimal_places):
            raise RuntimeError("Broker did not retain the submitted initial stop")
        if abs(float(pos_obj.get("profitLevel") or 0) - tp_1) > 10 ** (-decimal_places):
            raise RuntimeError("Broker did not retain the submitted initial profit level")
        print(
            f"[PASS] GET /api/v1/positions/{opened_deal_id} -> epic={pos_detail.get('market', {}).get('epic')} "
            f"size={pos_obj.get('size')} SL={pos_obj.get('stopLevel')} TP={pos_obj.get('profitLevel')}"
        )

        # 10. Manage position: update SL & TP via PUT /api/v1/positions/{dealId}
        sl_2 = round(sl_1 - safe_dist * 0.25, decimal_places)
        tp_2 = round(tp_1 + safe_dist * 0.25, decimal_places)
        mod_resp = tester._request(
            "PUT",
            f"/api/v1/positions/{opened_deal_id}",
            json_body={"stopLevel": sl_2, "profitLevel": tp_2},
        ).json()
        mod_ref = mod_resp.get("dealReference")
        time.sleep(0.4)
        confirm_mod = tester._request("GET", f"/api/v1/confirms/{mod_ref}").json() if mod_ref else {}
        pos_after_mod = tester._request("GET", f"/api/v1/positions/{opened_deal_id}").json().get("position", {})
        if not mod_ref:
            raise RuntimeError("Broker returned no modification dealReference")
        if str(confirm_mod.get("dealStatus") or "").upper() not in {"ACCEPTED", "AMENDED"}:
            raise RuntimeError(f"Position modification was not accepted: {confirm_mod}")
        if abs(float(pos_after_mod.get("stopLevel") or 0) - sl_2) > 10 ** (-decimal_places):
            raise RuntimeError("Broker did not retain the modified stop")
        if abs(float(pos_after_mod.get("profitLevel") or 0) - tp_2) > 10 ** (-decimal_places):
            raise RuntimeError("Broker did not retain the modified profit level")
        print(
            f"[PASS] PUT /api/v1/positions/{opened_deal_id} -> confirm={confirm_mod.get('dealStatus')} "
            f"newSL={pos_after_mod.get('stopLevel')} newTP={pos_after_mod.get('profitLevel')}"
        )

        # 11. Close position via DELETE /api/v1/positions/{dealId}
        close_resp = tester._request("DELETE", f"/api/v1/positions/{opened_deal_id}").json()
        close_ref = close_resp.get("dealReference")
        if not close_ref:
            raise RuntimeError("Broker returned no close dealReference")
        time.sleep(0.5)
        confirm_close = tester._request("GET", f"/api/v1/confirms/{close_ref}").json()
        if str(confirm_close.get("dealStatus") or "").upper() not in {"ACCEPTED", "CLOSED"}:
            raise RuntimeError(f"Position close was not accepted: {confirm_close}")
        print(
            f"[PASS] DELETE /api/v1/positions/{opened_deal_id} -> dealReference={close_ref} "
            f"status={confirm_close.get('dealStatus')} profit={confirm_close.get('profit')}"
        )
        closed_deal_id = opened_deal_id
        opened_deal_id = None

        # 12. Reconcile positions after close
        pos_after = tester._request("GET", "/api/v1/positions").json().get("positions", [])
        if any((p.get("position") or {}).get("dealId") == closed_deal_id for p in pos_after):
            raise RuntimeError("Closed Demo position still appears in broker positions")
        print(f"[PASS] Reconcile GET /api/v1/positions -> openPositions={len(pos_after)}")

        print("\nALL DEMO ACTIONS AND LIFECYCLE CHECKS PASSED.")
        return 0
    finally:
        if opened_deal_id:
            try:
                print(f"[CLEANUP] Closing leftover test dealId={opened_deal_id}...")
                tester._request("DELETE", f"/api/v1/positions/{opened_deal_id}")
            except Exception as cleanup_exc:
                print(f"[CLEANUP ERROR] Could not close {opened_deal_id}: {cleanup_exc}")
        tester.logout()


if __name__ == "__main__":
    sys.exit(run_checks())
