import time
import hmac
import hashlib
import threading
from fastapi import Request, HTTPException
from config import ADMIN_PASSWORD, SECRET_KEY, COOKIE_NAME, SESSION_TTL


class SecurityManager:
    def __init__(self, max_attempts: int = 5, lockout_seconds: int = 300):
        self._attempts: dict[str, list] = {}
        self._lock = threading.Lock()
        self.max_attempts = max_attempts
        self.lockout_seconds = lockout_seconds

    def check_rate_limit(self, ip: str) -> None:
        now = time.time()
        with self._lock:
            record = self._attempts.get(ip)
            if record and record[1] > now:
                remain = int(record[1] - now)
                raise HTTPException(
                    status_code=429,
                    detail=f"Thử sai quá nhiều lần. Vui lòng đợi {remain}s."
                )

    def record_failure(self, ip: str) -> None:
        now = time.time()
        with self._lock:
            count, _ = self._attempts.get(ip, [0, 0])
            count += 1
            lock_until = (now + self.lockout_seconds) if count >= self.max_attempts else 0
            self._attempts[ip] = [count, lock_until]

    def clear_failure(self, ip: str) -> None:
        with self._lock:
            self._attempts.pop(ip, None)

    @staticmethod
    def verify_password(password: str) -> bool:
        return hmac.compare_digest(password, ADMIN_PASSWORD)

    @staticmethod
    def create_session_token() -> str:
        expires_at = str(int(time.time()) + SESSION_TTL)
        sig = hmac.new(
            SECRET_KEY.encode(),
            f"admin:{expires_at}".encode(),
            hashlib.sha256
        ).hexdigest()
        return f"{expires_at}.{sig}"

    @staticmethod
    def is_admin(request: Request) -> bool:
        token = request.cookies.get(COOKIE_NAME)
        if not token or "." not in token:
            return False
        expires_at, sig = token.split(".", 1)
        if not expires_at.isdigit() or int(expires_at) < int(time.time()):
            return False
        expected_sig = hmac.new(
            SECRET_KEY.encode(),
            f"admin:{expires_at}".encode(),
            hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(sig, expected_sig)


security = SecurityManager()


def require_admin(request: Request) -> None:
    if request.headers.get("X-Requested-With") != "XMLHttpRequest":
        raise HTTPException(status_code=403, detail="Invalid CSRF header")
    if not security.is_admin(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
