"""Post daily TAO earnings to a Discord webhook.

This script:
- Fetches TAO income for one or more coldkeys from the Taostats accounting API
- Fetches alpha staked balances with subnet information
- Aggregates earnings over a lookback window (in days)
- Posts a summary message to a Discord webhook

It is designed to run from GitHub Actions on a schedule.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional

try:
    from dotenv import load_dotenv
except ImportError:
    # Define a dummy load_dotenv if it's not installed (e.g., in a cloud environment)
    def load_dotenv(*args, **kwargs):
        pass

load_dotenv()

import requests

# --- Environment configuration ---

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
TAOSTATS_API_KEY = os.environ.get("TAOSTATS_API_KEY", "").strip()
TAOSTATS_BASE_URL = os.environ.get("TAOSTATS_BASE_URL", "https://api.taostats.io/api").strip()
MINER_ADDRESSES = os.environ.get("MINER_ADDRESSES", "").strip()
LOOKBACK_DAYS = int(os.environ.get("TAO_LOOKBACK_DAYS", "10"))
TAO_NETWORK = os.environ.get("TAO_NETWORK", "finney").strip()

# --- Data Structures ---

@dataclass
class EarningsData:
    """Structure for daily TAO earnings data."""

    date: date
    coldkey: str
    daily_income: float
    daily_income_usd: float

@dataclass
class AlphaBalance:
    """Structure for Alpha token stake balance."""

    coldkey: str
    hotkey_name: str
    netuid: int
    balance_as_tao: float

# --- Core Logic ---

class TaostatsReporter:
    """Handles fetching data and posting the report."""

    def __init__(self, api_key: str, base_url: str, miner_addresses: str, lookback_days: int) -> None:
        """Initialize the reporter with configuration."""
        if not api_key:
            raise ValueError("TAOSTATS_API_KEY is not set.")
        if not miner_addresses:
            raise ValueError("MINER_ADDRESSES is not set.")

        self.api_key = api_key
        self.base_url = base_url
        # Supports multiple coldkeys, though the logic below only handles the first one simply for now.
        self.coldkeys = [addr.strip() for addr in miner_addresses.split(",") if addr.strip()]
        self.lookback_days = lookback_days

        # API Key parts for the Authorization header
        self.auth_token = f"{self.api_key}"

    def _get(self, endpoint: str, params: Optional[dict] = None) -> dict:
        """Make an authenticated GET request to the Taostats API."""
        url = urllib.parse.urljoin(self.base_url + "/", endpoint)
        
        # Add coldkey to params if it's missing and we have one
        if self.coldkeys and 'coldkey' not in params:
            params['coldkey'] = self.coldkeys[0]

        # Manually construct URL with query parameters
        if params:
            query_string = urllib.parse.urlencode(params)
            url = f"{url}?{query_string}"

        headers = {
            "Authorization": self.auth_token,
            "accept": "application/json"
        }

        print(f"Requesting URL: {url.replace(self.auth_token, '***REDACTED***')}")

        try:
            response = requests.get(url, headers=headers, timeout=15)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.HTTPError as exc:
            print(f"HTTP Error: {exc.response.status_code} - {exc.response.text}")
            raise RuntimeError(f"Taostats API HTTP error ({exc.response.status_code}) for {endpoint}") from exc
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(f"Network error during API call to {endpoint}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Failed to decode JSON response from {endpoint}: {exc.msg}") from exc

    def fetch_earnings(self) -> List[EarningsData]:
        """Fetch daily TAO earnings for the last N days.
        
        Uses the confirmed /accounting/tax/v1 endpoint.
        """
        end_date = date.today()
        # The API is exclusive of the end date, so we query up to today, 
        # and start from N days ago to cover N days.
        start_date = end_date - timedelta(days=self.lookback_days)

        params = {
            "token": "TAO",
            "date_start": start_date.strftime("%Y-%m-%d"),
            "date_end": end_date.strftime("%Y-%m-%d"),
            "coldkey": self.coldkeys[0] if self.coldkeys else None,
        }

        # Use the confirmed endpoint: /accounting/tax/v1
        data = self._get("accounting/tax/v1", params).get("data", [])

        earnings_list: List[EarningsData] = []
        for item in data:
            if item.get("date") and item.get("daily_income") is not None:
                try:
                    # Daily income can be '0' (string) or a float string
                    daily_income = float(item["daily_income"])
                    daily_income_usd = float(item.get("daily_income_usd", 0.0))
                    
                    earnings_list.append(
                        EarningsData(
                            date=datetime.strptime(item["date"], "%Y-%m-%d").date(),
                            coldkey=item["coldkey"],
                            daily_income=daily_income,
                            daily_income_usd=daily_income_usd,
                        )
                    )
                except (ValueError, TypeError) as exc:
                    print(f"Skipping malformed earnings data entry: {item} - {exc}")
                    continue

        # Sort by date
        earnings_list.sort(key=lambda x: x.date)
        
        return earnings_list

    def fetch_alpha_rewards(self) -> List[AlphaBalance]:
        """Fetch latest alpha stake balances for all subnets.
        
        Uses the confirmed /dtao/stake_balance/latest/v1 endpoint.
        """
        params = {
            "coldkey": self.coldkeys[0] if self.coldkeys else None,
        }

        # Use the confirmed endpoint: /dtao/stake_balance/latest/v1
        data = self._get("dtao/stake_balance/latest/v1", params).get("data", [])

        balances_list: List[AlphaBalance] = []
        for item in data:
            try:
                # The balance is in the subnet token, balance_as_tao is the TAO equivalent (as int string)
                # The balance_as_tao field appears to be in raw planck, so we divide by 10^9 to get TAO.
                balance_as_tao = float(item.get("balance_as_tao", 0)) / 10**9 
                
                # We are only interested in entries with a meaningful balance
                if balance_as_tao > 0.0:
                    balances_list.append(
                        AlphaBalance(
                            coldkey=item["coldkey"]["ss58"],
                            hotkey_name=item["hotkey_name"],
                            netuid=item["netuid"],
                            balance_as_tao=balance_as_tao,
                        )
                    )
            except (ValueError, TypeError, KeyError) as exc:
                print(f"Skipping malformed alpha balance entry: {item} - {exc}")
                continue
                
        # Sort by netuid
        balances_list.sort(key=lambda x: x.netuid)

        return balances_list

    def fetch_earned_tao(self, miner_addresses: str, lookback_days: int) -> float:
        """
        Placeholder method. This was likely intended for a different, now removed, endpoint.
        It is retained to keep the `run` method functional.
        """
        print(f"Warning: fetch_earned_tao is a placeholder and returns 0.0.")
        return 0.0


    def build_message(self, earnings: List[EarningsData], alpha_balances: List[AlphaBalance]) -> str:
        """Construct the Discord message content."""
        if not earnings:
            earnings_summary = "No TAO earnings data found for the last 10 days."
            total_tao = 0.0
            total_usd = 0.0
        else:
            total_tao = sum(e.daily_income for e in earnings)
            total_usd = sum(e.daily_income_usd for e in earnings)

            # Format the list of earnings
            daily_reports = "\n".join(
                f"> `TAO {e.daily_income:7.4f}` | `USD ${e.daily_income_usd:7.2f}` - *{e.date.strftime('%Y-%m-%d')}*"
                for e in earnings
            )

            earnings_summary = (
                f"💰 **Total TAO Earnings (Last {self.lookback_days} days)**\n"
                f"> **{total_tao:,.4f} TAO**\n"
                f"> **${total_usd:,.2f} USD**\n"
                "\n"
                f"### Daily Breakdown:\n"
                f"{daily_reports}"
            )
        
        # --- Alpha Balances ---
        if not alpha_balances:
            alpha_summary = "No Alpha Staking balances found."
        else:
            total_alpha_tao = sum(b.balance_as_tao for b in alpha_balances)
            
            # Format the list of balances
            balance_reports = "\n".join(
                f"> **NetUID {b.netuid:02}**: `{b.balance_as_tao:,.4f}` TAO-equivalent *({b.hotkey_name})*"
                for b in alpha_balances
            )
            
            alpha_summary = (
                f"⚛️ **Total Alpha Stake (TAO Equivalent)**\n"
                f"> **{total_alpha_tao:,.4f} TAO**\n"
                f"\n"
                f"### Subnet Balances:\n"
                f"{balance_reports}"
            )


        # --- Final Message ---
        message = (
            "## 📊 Taostats Daily Report\n"
            f"Coldkey: `{self.coldkeys[0]}`\n\n"
            f"{earnings_summary}\n\n"
            f"{alpha_summary}\n"
        )
        return message

    def post_to_discord(self, message: str) -> None:
        """Post the final report message to the Discord webhook."""
        if not DISCORD_WEBHOOK_URL:
            raise ValueError("DISCORD_WEBHOOK_URL is not set.")

        data = {"content": message}
        
        try:
            response = requests.post(DISCORD_WEBHOOK_URL, json=data, timeout=10)
            response.raise_for_status()
            print(f"✅ Message sent to Discord (status {response.status_code})")
        except requests.exceptions.HTTPError as exc:
            error_msg = f"HTTP Error {exc.response.status_code}: {exc.response.text}"
            if exc.response.status_code == 400:
                error_msg += (
                    "\n(Possible reasons: invalid content, or incorrect webhook format/permissions.)"
                )
            elif exc.response.status_code == 404:
                error_msg += "\n(Webhook not found. The webhook may have been deleted.)"
            
            raise RuntimeError(f"Failed to send Discord message: {error_msg}") from exc
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(
                f"Network error connecting to Discord: {exc}"
            ) from exc

    def run(self) -> int:
        """Main execution method.
        
        Returns:
            Exit code (0 for success, 1 for failure)
        """
        try:
            earnings = self.fetch_earnings()
            alpha_balances = self.fetch_alpha_rewards()
            # The original script had a fetch_earned_tao call, which is now a placeholder.
            # We keep the call here for execution parity with the user's run logic.
            earned_tao = self.fetch_earned_tao(MINER_ADDRESSES, self.lookback_days) 
            print("earned_tao", earned_tao)
            
            message = self.build_message(earnings, alpha_balances)
        except Exception as exc:  # noqa: BLE001
            # Format the exception message cleanly
            error_details = str(exc).split('\n')[0] # Get the first line of the error
            message = (
                "⚠️ Daily TAO Earnings — data unavailable\n"
                f"Reason: {error_details}"
            )
            print(f"Error during data fetch or message build: {exc}", file=sys.stderr)

        try:
            self.post_to_discord(message)
        except Exception as exc:  # noqa: BLE001
            print(f"Failed to send Discord message: {exc}", file=sys.stderr)
            return 1

        return 0

if __name__ == "__main__":
    # The reporter reads configuration from environment variables defined at the top
    # The actual execution happens inside the run() method.
    try:
        reporter = TaostatsReporter(
            api_key=TAOSTATS_API_KEY,
            base_url=TAOSTATS_BASE_URL,
            miner_addresses=MINER_ADDRESSES,
            lookback_days=LOOKBACK_DAYS,
        )
        sys.exit(reporter.run())
    except ValueError as exc:
        print(f"Configuration Error: {exc}", file=sys.stderr)
        sys.exit(1)