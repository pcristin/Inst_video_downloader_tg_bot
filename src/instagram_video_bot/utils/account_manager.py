"""Account manager for handling multiple Instagram accounts."""
import json
import logging
import os
import random
import tempfile
import threading
from pathlib import Path
from typing import List, Dict, Any, Optional, Set
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..config.settings import settings

logger = logging.getLogger(__name__)

REPLACEMENT_REQUIRED_PREFIX = "replacement_required:"
LEGACY_HARD_FAILURE_PREFIX = "hard_failure:"
NEW_ACCOUNT_RAMP = (
    (timedelta(hours=24), timedelta(minutes=5)),
    (timedelta(hours=72), timedelta(minutes=1)),
)


def _failure_category(reason: Optional[str]) -> str:
    """Return a stable, non-sensitive failure category for service logs."""
    text = (reason or "").lower()
    if text.startswith(REPLACEMENT_REQUIRED_PREFIX):
        return "replacement_required"
    if "rate" in text or "limit" in text or "please wait" in text:
        return "rate_limit"
    if any(token in text for token in ("challenge", "checkpoint", "verification")):
        return "challenge"
    if any(token in text for token in ("auth", "login", "credential", "unauthorized")):
        return "authentication"
    return "other"

@dataclass
class Account:
    """Represents an Instagram account with its configuration."""
    username: str
    password: str
    totp_secret: str = ""
    proxy: Optional[str] = None
    session_file: Optional[Path] = None
    is_banned: bool = False
    ban_reason: Optional[str] = None  # Reason for being marked unavailable
    banned_at: Optional[datetime] = None  # When the account was banned
    last_used: Optional[datetime] = None
    activated_at: Optional[datetime] = None
    consecutive_failures: int = 0
    last_failure_reason: Optional[str] = None
    last_failure_at: Optional[datetime] = None
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        return {
            'username': self.username,
            'is_banned': self.is_banned,
            'ban_reason': self.ban_reason,
            'banned_at': self.banned_at.isoformat() if self.banned_at else None,
            'last_used': self.last_used.isoformat() if self.last_used else None,
            'activated_at': self.activated_at.isoformat() if self.activated_at else None,
            'consecutive_failures': self.consecutive_failures,
            'last_failure_reason': self.last_failure_reason,
            'last_failure_at': self.last_failure_at.isoformat() if self.last_failure_at else None,
        }
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Account':
        """Create from dictionary (for JSON deserialization)."""
        account = cls(
            username=data['username'],
            password=data.get('password', ''),
            totp_secret=data.get('totp_secret', ''),
            proxy=data.get('proxy'),
            session_file=Path(data['session_file']) if data.get('session_file') else None,
            is_banned=data.get('is_banned', False),
            ban_reason=data.get('ban_reason'),
            consecutive_failures=data.get('consecutive_failures', 0),
            last_failure_reason=data.get('last_failure_reason'),
        )
        
        # Parse datetime fields
        if data.get('banned_at'):
            account.banned_at = datetime.fromisoformat(data['banned_at'])
        if data.get('last_used'):
            account.last_used = datetime.fromisoformat(data['last_used'])
        if data.get('activated_at'):
            account.activated_at = datetime.fromisoformat(data['activated_at'])
        if data.get('last_failure_at'):
            account.last_failure_at = datetime.fromisoformat(data['last_failure_at'])
            
        return account

@dataclass
class AccountHealthEvent:
    """Structured account health update for alerts and logs."""
    username: str
    reason: str
    consecutive_failures: int
    threshold: int
    threshold_reached: bool
    available_accounts: int
    total_accounts: int
    low_watermark: int
    should_alert_owner: bool

class AccountManager:
    """Manages multiple Instagram accounts with rotation and health tracking."""
    
    def __init__(self, accounts_file: Path = Path('accounts.txt'), 
                 state_file: Path = Path('accounts_state.json')):
        """Initialize account manager."""
        self.accounts_file = accounts_file
        self.state_file = state_file
        self.accounts: List[Account] = []
        self.current_account: Optional[Account] = None
        self.sessions_dir = Path('sessions')
        self.sessions_dir.mkdir(exist_ok=True)
        self._leased_accounts: set[str] = set()
        self._lock = threading.RLock()
        self._last_low_pool_alert_at: Optional[datetime] = None
        
        # Get available proxies
        self.proxies = settings.get_proxy_list()
        if self.proxies:
            logger.info(f"Loaded {len(self.proxies)} proxies for rotation")
        
        # Load accounts and state
        self._load_state()
    
    def _load_accounts(self) -> None:
        """Load accounts from file."""
        if not self.accounts_file.exists():
            logger.warning(f"No accounts file found: {self.accounts_file}")
            return
        if self.accounts_file.is_dir():
            logger.error(
                "Accounts file path %s is a directory. Remove or rename it so the bot can load accounts.",
                self.accounts_file,
            )
            return
        
        logger.info(f"Loading accounts from {self.accounts_file}")
        
        with open(self.accounts_file, 'r') as f:
            for line_num, line in enumerate(f, 1):
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                
                try:
                    # Format: username|password|totp_secret
                    parts = line.split('|')
                    if len(parts) >= 3:
                        username = parts[0].strip() if parts[0] else ""
                        password = parts[1].strip() if parts[1] else ""
                        totp_secret = parts[2].strip() if parts[2] else ""
                        
                        # Skip accounts with missing essential data
                        if not username or not password:
                            logger.warning(f"Skipping account on line {line_num}: missing username or password")
                            continue
                        
                        # Assign proxy (round-robin through available proxies)
                        proxy = None
                        if self.proxies:
                            proxy_index = (len(self.accounts)) % len(self.proxies)
                            proxy = self.proxies[proxy_index]
                        
                        # Set session file path
                        session_file = self.sessions_dir / f"{username}.json"
                        
                        account = Account(
                            username=username,
                            password=password,
                            totp_secret=totp_secret,
                            proxy=proxy,
                            session_file=session_file
                        )
                        self.accounts.append(account)
                    else:
                        logger.warning(f"Invalid format on line {line_num}: Expected username|password|totp_secret")
                        
                except Exception as error:
                    logger.error(
                        "Error parsing account line %d (type=%s)",
                        line_num,
                        type(error).__name__,
                    )
        
        logger.info(f"Loaded {len(self.accounts)} accounts total")
    
    def _load_state(self) -> None:
        """Load account state from JSON file."""
        if not self.state_file.exists():
            self._load_accounts()  # Load accounts from file if no state exists
            return
        if self.state_file.is_dir():
            logger.error(
                "Account state path %s is a directory. Remove or rename it so the bot can save state.",
                self.state_file,
            )
            self._load_accounts()
            return
        
        try:
            with open(self.state_file, 'r') as f:
                state = json.load(f)
            
            # First load accounts from file
            self._load_accounts()
            
            # Update accounts with saved state
            for saved_account in state.get('accounts', []):
                for account in self.accounts:
                    if account.username == saved_account['username']:
                        account.last_used = datetime.fromisoformat(saved_account['last_used']) if saved_account.get('last_used') else None
                        account.activated_at = datetime.fromisoformat(saved_account['activated_at']) if saved_account.get('activated_at') else None
                        account.is_banned = saved_account.get('is_banned', False)
                        account.ban_reason = saved_account.get('ban_reason')
                        account.banned_at = datetime.fromisoformat(saved_account['banned_at']) if saved_account.get('banned_at') else None
                        account.consecutive_failures = saved_account.get('consecutive_failures', 0)
                        account.last_failure_reason = saved_account.get('last_failure_reason')
                        account.last_failure_at = datetime.fromisoformat(saved_account['last_failure_at']) if saved_account.get('last_failure_at') else None
                        # Update proxy if changed
                        if saved_account.get('proxy'):
                            account.proxy = saved_account['proxy']
                        break
            if any(
                isinstance(saved_account, dict)
                and any(key in saved_account for key in ('password', 'totp_secret', 'proxy'))
                for saved_account in state.get('accounts', [])
            ):
                self._save_state()
                        
        except Exception as error:
            logger.error("Failed to load state (type=%s)", type(error).__name__)
            # Fallback to loading accounts from file
            self._load_accounts()
    
    def _save_state(self) -> None:
        """Save account state to JSON file."""
        if self.state_file.exists() and self.state_file.is_dir():
            logger.error(
                "Account state path %s is a directory. Skipping state save.",
                self.state_file,
            )
            return
        temporary_path: Path | None = None
        try:
            state = {
                'accounts': [acc.to_dict() for acc in self.accounts],
                'last_updated': datetime.now().isoformat()
            }
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.state_file.parent,
                prefix=f".{self.state_file.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                json.dump(state, temporary, indent=2)
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, self.state_file)
            temporary_path = None
            directory_fd = os.open(self.state_file.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except Exception as error:
            logger.error("Failed to save state (type=%s)", type(error).__name__)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
    
    def get_available_accounts(self) -> List[Account]:
        """Get list of available (non-banned) accounts."""
        return [
            acc for acc in self.accounts 
            if not acc.is_banned and acc.password and acc.totp_secret
        ]

    def get_eligible_account_count(self, excluded_usernames: Optional[Set[str]] = None) -> int:
        """Count healthy accounts, including leases and ramp cooldowns that may soon clear."""
        excluded_usernames = excluded_usernames or set()
        with self._lock:
            return sum(
                1
                for account in self.get_available_accounts()
                if account.username not in excluded_usernames
            )

    def get_leasable_account_count(self, excluded_usernames: Optional[Set[str]] = None) -> int:
        """Return how many healthy accounts are not currently leased."""
        excluded_usernames = excluded_usernames or set()
        with self._lock:
            return sum(
                1
                for account in self.get_available_accounts()
                if account.username not in self._leased_accounts
                and account.username not in excluded_usernames
                and self._ramp_allows(account)
            )

    @staticmethod
    def _ramp_wait_seconds(account: Account, now: Optional[datetime] = None) -> float:
        """Seconds until a newly activated account can take another lease."""
        if account.activated_at is None or account.last_used is None:
            return 0.0
        now = now or datetime.now()
        age = now - account.activated_at
        for until, interval in NEW_ACCOUNT_RAMP:
            if age < until:
                return max(0.0, (interval - (now - account.last_used)).total_seconds())
        return 0.0

    @classmethod
    def _ramp_allows(cls, account: Account) -> bool:
        return cls._ramp_wait_seconds(account) == 0.0

    def next_account_ready_in(self, excluded_usernames: Optional[Set[str]] = None) -> Optional[float]:
        """Return the next ramp delay, or None if a lease may release sooner."""
        excluded_usernames = excluded_usernames or set()
        with self._lock:
            available = [
                account for account in self.get_available_accounts()
                if account.username not in excluded_usernames
            ]
            if any(account.username in self._leased_accounts for account in available):
                return None
            return min((self._ramp_wait_seconds(account) for account in available), default=0.0)
    
    def get_next_account(self, excluded_usernames: Optional[Set[str]] = None) -> Optional[Account]:
        """Get the next available account for rotation."""
        excluded_usernames = excluded_usernames or set()
        available = [
            acc for acc in self.get_available_accounts()
            if acc.username not in self._leased_accounts
            and acc.username not in excluded_usernames
            and self._ramp_allows(acc)
        ]
        
        if not available:
            logger.error("No available accounts for rotation")
            return None
        
        # Sort by last used time (oldest first)
        available.sort(key=lambda acc: acc.last_used or datetime.min)
        
        # Add some randomness if multiple accounts haven't been used recently
        if len(available) > 1:
            # If top account was used recently, add randomness
            top_account = available[0]
            if top_account.last_used and (datetime.now() - top_account.last_used) < timedelta(hours=1):
                # Choose from top 3 least recently used
                candidates = available[:min(3, len(available))]
                return random.choice(candidates)
        
        return available[0]

    def acquire_account(self, excluded_usernames: Optional[Set[str]] = None) -> Optional[Account]:
        """Lease an available account for one concurrent job."""
        with self._lock:
            account = self.get_next_account(excluded_usernames=excluded_usernames)
            if not account:
                return None
            self._leased_accounts.add(account.username)
            account.last_used = datetime.now()
            self._save_state()
            return account

    def release_account(self, account: Optional[Account]) -> None:
        """Release a previously leased account."""
        if not account:
            return
        with self._lock:
            self._leased_accounts.discard(account.username)

    def record_account_success(self, account: Account) -> None:
        """Reset sequential failure tracking after a successful account use."""
        with self._lock:
            account.consecutive_failures = 0
            account.last_failure_reason = None
            account.last_failure_at = None
            self._save_state()

    @staticmethod
    def _is_hard_account_failure_reason(reason: str) -> bool:
        """Return true when an account should be quarantined after one failure."""
        text = reason.lower()
        hard_tokens = (
            "account_suspended",
            "auth_challenge",
            "challenge_required",
            "manual_verification",
            "manual verification",
            "checkpoint",
            "ufac",
            "web bloks",
            "unresolved_challenge",
            "challenge resolver",
            "unknown step_name",
            "invalid_credentials",
            "invalid username or password",
            "login_required",
            "login required",
            "auth_failed",
            "unauthorized",
            "401",
            "rate_limited",
            "rate limit",
            "please wait",
        )
        return any(token in text for token in hard_tokens)

    @staticmethod
    def _is_replacement_required_ban_reason(reason: Optional[str]) -> bool:
        """Return true for accounts that should stay out of rotation until replaced."""
        if not reason:
            return False
        if reason.startswith(REPLACEMENT_REQUIRED_PREFIX):
            return True
        if reason.startswith(LEGACY_HARD_FAILURE_PREFIX):
            legacy_reason = reason.removeprefix(LEGACY_HARD_FAILURE_PREFIX)
            return AccountManager._requires_replacement_for_failure_reason(legacy_reason)
        return AccountManager._requires_replacement_for_failure_reason(reason)

    @staticmethod
    def _requires_replacement_for_failure_reason(reason: str) -> bool:
        """Return true when a hard failure indicates the account should be replaced."""
        text = reason.lower()
        temporary_hard_tokens = (
            "rate_limited",
            "rate limit",
            "please wait",
        )
        if any(token in text for token in temporary_hard_tokens):
            return False
        return AccountManager._is_hard_account_failure_reason(reason)

    @staticmethod
    def _replacement_required_reason(reason: str) -> str:
        """Build the persistent ban tag for accounts that should be replaced."""
        return f"{REPLACEMENT_REQUIRED_PREFIX}{reason}"

    @staticmethod
    def _temporary_hard_failure_reason(reason: str) -> str:
        """Build the resettable hard-failure tag for temporary account cooldowns."""
        return f"{LEGACY_HARD_FAILURE_PREFIX}{reason}"

    def record_account_failure(self, account: Account, reason: str) -> AccountHealthEvent:
        """Persist a sequential failure and quarantine accounts at threshold."""
        with self._lock:
            configured_threshold = max(1, settings.ACCOUNT_FAILURE_THRESHOLD)
            hard_failure = self._is_hard_account_failure_reason(reason)
            threshold = 1 if hard_failure else configured_threshold
            now = datetime.now()
            previous_failures = account.consecutive_failures

            account.consecutive_failures += 1
            account.last_failure_reason = reason
            account.last_failure_at = now

            threshold_reached = not account.is_banned and (
                hard_failure
                or previous_failures < threshold <= account.consecutive_failures
            )
            if threshold_reached:
                account.is_banned = True
                if hard_failure:
                    account.ban_reason = (
                        self._replacement_required_reason(reason)
                        if self._requires_replacement_for_failure_reason(reason)
                        else self._temporary_hard_failure_reason(reason)
                    )
                else:
                    account.ban_reason = f"sequential_failures:{reason}"
                account.banned_at = now
                self._leased_accounts.discard(account.username)

            self._save_state()

            return AccountHealthEvent(
                username=account.username,
                reason=reason,
                consecutive_failures=account.consecutive_failures,
                threshold=threshold,
                threshold_reached=threshold_reached,
                available_accounts=len(self.get_available_accounts()),
                total_accounts=len(self.accounts),
                low_watermark=settings.ACCOUNT_LOW_WATERMARK,
                should_alert_owner=threshold_reached and self.should_alert_low_pool(),
            )

    def mark_account_unavailable(self, account: Account, reason: str) -> None:
        """Mark an account unavailable and remove any active lease."""
        with self._lock:
            account.is_banned = True
            account.ban_reason = reason
            account.banned_at = datetime.now()
            self._leased_accounts.discard(account.username)
            logger.warning(
                "Account marked unavailable (category=%s)",
                _failure_category(reason),
            )
            self._save_state()

    def should_alert_low_pool(self) -> bool:
        """Alert at or below the watermark once the cooldown has elapsed."""
        with self._lock:
            low_watermark = settings.ACCOUNT_LOW_WATERMARK
            if low_watermark <= 0:
                return False
            if len(self.get_available_accounts()) > low_watermark:
                return False

            now = datetime.now()
            cooldown = max(0, settings.ACCOUNT_ALERT_COOLDOWN_SECONDS)
            if (
                self._last_low_pool_alert_at
                and (now - self._last_low_pool_alert_at).total_seconds() < cooldown
            ):
                return False

            self._last_low_pool_alert_at = now
            return True
    
    def setup_account(self, account: Account) -> bool:
        """Setup an account for use with instagrapi."""
        logger.info("Setting up Instagram account")
        
        try:
            from ..services.instagram_client import InstagramClient
            
            # Create Instagram client with account's proxy and TOTP secret
            client = InstagramClient(
                username=account.username,
                password=account.password,
                session_file=account.session_file,
                proxy=account.proxy,
                totp_secret=account.totp_secret
            )
            
            # Attempt login
            if client.login():
                account.last_used = datetime.now()
                self.current_account = account
                self._save_state()
                logger.info("Instagram account login succeeded")
                return True
            else:
                logger.error("Instagram account login failed (category=authentication)")
                # Mark account as temporarily unavailable due to login failure
                self._mark_account_temporarily_unavailable(account, "login_failed")
                return False
                    
        except Exception as error:
            error_str = str(error).lower()
            category = _failure_category(error_str)
            logger.error(
                "Instagram account setup failed (category=%s, type=%s)",
                category,
                type(error).__name__,
            )
            
            # Handle specific Instagram errors
            if error_str == "account_suspended":
                self.record_account_failure(account, "account_suspended")
            elif 'challenge_required' in error_str:
                logger.warning("Account requires challenge; marking unavailable")
                self._mark_account_temporarily_unavailable(account, "challenge_required")
            elif 'login_required' in error_str or 'authentication' in error_str:
                logger.warning("Account authentication failed; marking unavailable")
                self._mark_account_temporarily_unavailable(account, "auth_failed")
            elif 'rate' in error_str or 'limit' in error_str:
                logger.warning("Account is rate limited; marking unavailable")
                self._mark_account_temporarily_unavailable(account, "rate_limited")
            else:
                logger.warning("Account setup failed; marking unavailable")
                self._mark_account_temporarily_unavailable(account, "unknown_error")
            
            return False
    
    def _mark_account_temporarily_unavailable(self, account: Account, reason: str) -> None:
        """Mark an account as temporarily unavailable with a reason."""
        self.mark_account_unavailable(account, reason)
    
    def rotate_account(self) -> bool:
        """Rotate to the next available account, trying multiple accounts if needed."""
        max_attempts = min(5, len(self.accounts))  # Try up to 5 accounts or all available
        attempts = 0
        
        while attempts < max_attempts:
            attempts += 1
            next_account = self.get_next_account()
            
            if not next_account:
                if attempts == 1:
                    logger.error("No accounts available for rotation")
                else:
                    logger.error(f"No more accounts available after {attempts-1} failed attempts")
                return False
            
            if next_account == self.current_account:
                logger.info("Already using the best available account")
                return True
            
            logger.info("Rotating Instagram account (attempt=%d)", attempts)
            
            # Try to setup the account
            if self.setup_account(next_account):
                logger.info("Instagram account rotation succeeded")
                return True
            else:
                logger.warning("Instagram account setup failed; trying next account")
                # The account is already marked as unavailable by setup_account()
                continue
        
        logger.error(f"Failed to setup any account after {attempts} attempts")
        return False
    
    def mark_account_banned(self, account: Account) -> None:
        """Mark an account as banned and try to rotate."""
        logger.warning("Marking Instagram account as banned")
        account.is_banned = True
        self._leased_accounts.discard(account.username)
        self._save_state()
        
        # Try to rotate to next account
        if self.rotate_account():
            logger.info("Successfully rotated to next account")
        else:
            logger.error("No accounts available after marking as banned")
    
    def reset_banned_accounts(self) -> None:
        """Reset banned status for all accounts."""
        with self._lock:
            reset_count = 0
            for account in self.accounts:
                if account.is_banned:
                    account.is_banned = False
                    account.ban_reason = None
                    account.banned_at = None
                    account.consecutive_failures = 0
                    account.last_failure_reason = None
                    account.last_failure_at = None
                    reset_count += 1

            self._save_state()
            logger.info(f"Reset {reset_count} banned accounts")
    
    def reset_old_banned_accounts(self, hours: int = 24) -> None:
        """Reset accounts that have been banned for more than the specified hours."""
        with self._lock:
            reset_count = 0
            replacement_required_count = 0
            cutoff_time = datetime.now() - timedelta(hours=hours)

            for account in self.accounts:
                if account.is_banned and account.banned_at and account.banned_at < cutoff_time:
                    if self._is_replacement_required_ban_reason(account.ban_reason):
                        replacement_required_count += 1
                        continue
                    account.is_banned = False
                    account.ban_reason = None
                    account.banned_at = None
                    account.consecutive_failures = 0
                    account.last_failure_reason = None
                    account.last_failure_at = None
                    reset_count += 1

            if reset_count > 0:
                self._save_state()
                logger.info(f"Reset {reset_count} accounts that were banned for more than {hours} hours")
            else:
                logger.info(f"No accounts to reset (banned for more than {hours} hours)")
            if replacement_required_count > 0:
                logger.info(
                    "Kept %d accounts unavailable because replacement is required",
                    replacement_required_count,
                )
    
    def get_status(self) -> Dict[str, Any]:
        """Get status of all accounts."""
        total = len(self.accounts)
        available = len(self.get_available_accounts())
        banned = sum(1 for acc in self.accounts if acc.is_banned)
        
        return {
            'total_accounts': total,
            'available_accounts': available,
            'banned_accounts': banned,
            'current_account': self.current_account.username if self.current_account else None,
            'accounts': [
                {
                    'username': acc.username,
                    'is_banned': acc.is_banned,
                    'ban_reason': acc.ban_reason,
                    'banned_at': acc.banned_at.isoformat() if acc.banned_at else None,
                    'proxy': acc.proxy or 'None',
                    'last_used': acc.last_used.isoformat() if acc.last_used else None,
                    'has_session': acc.session_file and acc.session_file.exists() if acc.session_file else False
                }
                for acc in self.accounts
            ]
        }

    def get_detailed_status(self) -> str:
        """Get a detailed status report for debugging."""
        status = self.get_status()
        
        report = [
            f"Account Status Summary:",
            f"  Total: {status['total_accounts']}",
            f"  Available: {status['available_accounts']}",
            f"  Banned: {status['banned_accounts']}",
            f"  Current: {status['current_account'] or 'None'}",
            "",
            "Detailed Account List:"
        ]
        
        for acc_info in status['accounts']:
            status_icon = "❌" if acc_info['is_banned'] else "✅"
            ban_info = f" ({acc_info['ban_reason']})" if acc_info['ban_reason'] else ""
            last_used = acc_info['last_used'][:19] if acc_info['last_used'] else "Never"
            
            report.append(f"  {status_icon} {acc_info['username']}: Last used: {last_used}{ban_info}")
        
        return "\n".join(report)

# Global instance
_account_manager: Optional[AccountManager] = None


def account_pool_counts() -> tuple[int, int] | None:
    """Inspect the startup roster without loading credentials on public requests."""
    manager = _account_manager
    if manager is None:
        return None
    return manager.get_eligible_account_count(), len(manager.accounts)


def get_account_manager() -> Optional[AccountManager]:
    """Get or create the global account manager instance."""
    global _account_manager
    
    if _account_manager is None:
        accounts_file = Path('accounts.txt')
        
        if accounts_file.is_file():
            _account_manager = AccountManager(
                accounts_file=accounts_file,
                state_file=settings.ACCOUNT_STATE_FILE,
            )
            logger.info("Using multi-account mode with instagrapi")
        else:
            logger.info("No accounts file found - using single account mode")
            return None
    
    return _account_manager 
