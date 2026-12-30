"""黄金样例：仅演示密码错误次数与账号锁定，不是完整认证服务。"""

from dataclasses import dataclass


@dataclass
class Account:
    failed_attempts: int = 0
    locked_until: int = 0


def password_login(account: Account, password_matches: bool, now: int) -> dict:
    """账号第 5 次密码错误后锁定 900 秒；锁定边界按 now 判定。"""
    if now < account.locked_until:
        return {'ok': False, 'reason': 'locked', 'remaining_seconds': account.locked_until - now}
    if account.locked_until:
        account.locked_until = 0
        account.failed_attempts = 0
    if not password_matches:
        account.failed_attempts += 1
        if account.failed_attempts >= 5:
            account.locked_until = now + 900
        return {'ok': False, 'reason': 'bad_password'}
    account.failed_attempts = 0
    return {'ok': True}
