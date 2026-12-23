import json
import logging
from decimal import Decimal
from datetime import datetime, timezone, timedelta
from typing import Any, Dict

from flask import has_app_context
from sqlalchemy import case

from config.settings import Config
from database.enums import TradeStatus
from database.models import (
    BlockedIP,
    EquityLog,
    RuntimeSetting,
    Trade,
    TradeUpdate,
    TrustedDevice,
    User,
    db,
)

log = logging.getLogger("elara.db.repositories")


class _BaseRepository:
    def __init__(self, manager):
        self.manager = manager

    def _ctx(self):
        return self.manager._ctx()

    def _commit(self) -> bool:
        return self.manager._commit_with_retry()


class UserRepository(_BaseRepository):
    def check_user(self, email: str, password: str) -> bool:
        with self._ctx():
            try:
                try:
                    self.manager._maybe_create_all()
                except Exception as e:
                    log.warning(f"check_user create_all warning: {e}")
                user = User.query.filter_by(email=email).first()
                return bool(user and user.check_password(password))
            except Exception as e:
                log.error(f"Auth DB Error: {e}")
                return False

    def ensure_bootstrap_user(self) -> bool:
        email = (Config.ADMIN_BOOTSTRAP_EMAIL or "").strip()
        password = (Config.ADMIN_BOOTSTRAP_PASSWORD or "").strip()
        if not email or not password:
            return False
        if not self.manager.app and not has_app_context():
            return False

        with self._ctx():
            try:
                try:
                    self.manager._maybe_create_all()
                except Exception as e:
                    log.warning(f"ensure_bootstrap_user create_all warning: {e}")
                if User.query.filter_by(email=email).first():
                    return False
                user = User(
                    email=email,
                    name=Config.ADMIN_BOOTSTRAP_NAME,
                    role=Config.ADMIN_BOOTSTRAP_ROLE,
                )
                user.set_password(password)
                db.session.add(user)
                if self._commit():
                    log.warning("Bootstrap admin user created from env config.")
                    return True
                log.error("Bootstrap user commit failed.")
                return False
            except Exception as e:
                log.error(f"Bootstrap user error: {e}")
                db.session.rollback()
                return False

    def get_user_role(self, email: str):
        if not email:
            return None
        with self._ctx():
            try:
                user = User.query.filter_by(email=email).first()
                return user.role if user else None
            except Exception as e:
                log.error(f"Role lookup error: {e}")
                return None

    def get_user_profile(self, email: str) -> Dict[str, Any]:
        if not email:
            return {}
        with self._ctx():
            try:
                user = User.query.filter_by(email=email).first()
                if not user:
                    return {}
                return {
                    "id": int(user.id),
                    "email": str(user.email or ""),
                    "name": str(user.name or ""),
                    "role": str(user.role or "user"),
                }
            except Exception as e:
                log.error(f"User profile lookup error: {e}")
                return {}

    def list_users(self, limit: int = 200):
        with self._ctx():
            try:
                rows = (
                    User.query
                    .order_by(User.id.asc())
                    .limit(max(1, int(limit)))
                    .all()
                )
                out = []
                for user in rows:
                    out.append(
                        {
                            "id": int(user.id),
                            "email": str(user.email or ""),
                            "name": str(user.name or ""),
                            "role": str(user.role or "user"),
                        }
                    )
                return out
            except Exception as e:
                log.error(f"list_users error: {e}")
                return []

    def create_user(self, email: str, password: str, name: str = "", role: str = "user"):
        email_val = str(email or "").strip().lower()
        if not email_val or not password:
            return {}
        role_val = str(role or "user").strip().lower()
        if role_val not in {"user", "admin", "superuser"}:
            role_val = "user"
        with self._ctx():
            try:
                exists = User.query.filter_by(email=email_val).first()
                if exists:
                    return {}
                user = User(
                    email=email_val,
                    name=str(name or "").strip(),
                    role=role_val,
                )
                user.set_password(password)
                db.session.add(user)
                if not self._commit():
                    return {}
                return {
                    "id": int(user.id),
                    "email": str(user.email or ""),
                    "name": str(user.name or ""),
                    "role": str(user.role or "user"),
                }
            except Exception as e:
                db.session.rollback()
                log.error(f"create_user error: {e}")
                return {}

    def update_user(self, user_id: int, *, role: str = None, name: str = None, password: str = None):
        with self._ctx():
            try:
                user = User.query.get(int(user_id))
                if not user:
                    return {}
                if role is not None:
                    role_val = str(role or "").strip().lower()
                    if role_val in {"user", "admin", "superuser"}:
                        user.role = role_val
                if name is not None:
                    user.name = str(name or "").strip()
                if password is not None and str(password).strip():
                    user.set_password(str(password))
                if not self._commit():
                    return {}
                return {
                    "id": int(user.id),
                    "email": str(user.email or ""),
                    "name": str(user.name or ""),
                    "role": str(user.role or "user"),
                }
            except Exception as e:
                db.session.rollback()
                log.error(f"update_user error: {e}")
                return {}


class TradingMetricsRepository(_BaseRepository):
    @staticmethod
    def _to_decimal(value, default: Decimal = Decimal("0")) -> Decimal:
        try:
            if value is None:
                return Decimal(default)
            return Decimal(str(value))
        except Exception:
            return Decimal(default)

    def get_trading_metrics(self) -> Dict[str, Any]:
        if not self.manager.app and not has_app_context():
            return self._empty_metrics()

        with self._ctx():
            try:
                break_even_eps = abs(Decimal(str(getattr(Config, "TRADING_BREAKEVEN_EPSILON", "1e-9"))))
                metrics_lookback_days = max(0, int(getattr(Config, "TRADING_METRICS_LOOKBACK_DAYS", 0) or 0))
                # Order submissions and syncs carry no realized result. Aggregate partial
                # closes per trade, including a genuine zero P&L in the denominator.
                trade_update_q = db.session.query(
                    TradeUpdate.trade_id.label("trade_id"),
                    db.func.sum(TradeUpdate.pnl).label("trade_pnl"),
                ).filter(TradeUpdate.pnl.isnot(None))
                if metrics_lookback_days > 0:
                    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=metrics_lookback_days)
                    trade_update_q = trade_update_q.filter(TradeUpdate.timestamp >= cutoff)
                trade_pnl_subq = trade_update_q.group_by(TradeUpdate.trade_id).subquery()

                open_positions = (
                    db.session.query(db.func.count(Trade.id))
                    .filter(
                        Trade.status == TradeStatus.OPEN.value,
                        db.func.coalesce(Trade.current_size, Trade.initial_size) > 0,
                    )
                    .scalar_subquery()
                )
                pnl = trade_pnl_subq.c.trade_pnl
                stats = db.session.query(
                    db.func.count(trade_pnl_subq.c.trade_id).label("trade_count"),
                    db.func.sum(pnl).label("total"),
                    db.func.count(case((pnl > break_even_eps, 1))).label("wins"),
                    db.func.count(case((db.func.abs(pnl) <= break_even_eps, 1))).label("break_even"),
                    open_positions.label("open_positions"),
                ).one()

                # Retain the latest balance even when the chart is disabled. Equal
                # timestamps are common in replay, so insertion ID breaks ties.
                limit = max(0, int(getattr(Config, "TRADING_METRICS_EQUITY_HISTORY_LIMIT", 50)))
                rows = (
                    db.session.query(EquityLog.timestamp, EquityLog.equity, EquityLog.cash)
                    .order_by(EquityLog.timestamp.desc(), EquityLog.id.desc())
                    .limit(max(1, limit))
                    .all()
                )
                equity = self._to_decimal(rows[0].equity) if rows else Decimal("0")
                cash = self._to_decimal(rows[0].cash) if rows else Decimal("0")
                equity_history = []
                pnl_history = []
                if rows and limit:
                    base = rows[-1].equity
                    for row in reversed(rows):
                        equity_history.append({"ts": row.timestamp.isoformat(), "equity": float(row.equity)})
                        pnl_history.append(row.equity - base)

                return {
                    "total_net_pnl": self._to_decimal(stats.total),
                    "win_rate": stats.wins / stats.trade_count if stats.trade_count else 0.0,
                    "trade_count": stats.trade_count,
                    "wins": stats.wins,
                    "break_even": stats.break_even,
                    "losses": stats.trade_count - stats.wins - stats.break_even,
                    "open_positions": stats.open_positions,
                    "equity": equity,
                    "equity_available": bool(rows),
                    "cash": cash,
                    # Legacy EquityLog writers defaulted omitted cash to zero. A
                    # confirmed zero cannot be distinguished from this sentinel.
                    "cash_available": bool(cash),
                    "equity_history": equity_history,
                    "pnl_history": pnl_history,
                }
            except Exception as e:
                log.error(f"DB Error (get_trading_metrics): {e}")
                return self._empty_metrics()

    @staticmethod
    def _empty_metrics() -> Dict[str, Any]:
        return {
            "total_net_pnl": Decimal("0"),
            "win_rate": 0.0,
            "trade_count": 0,
            "wins": 0,
            "break_even": 0,
            "losses": 0,
            "open_positions": 0,
            "equity": Decimal("0"),
            "equity_available": False,
            "cash": Decimal("0"),
            "cash_available": False,
            "equity_history": [],
            "pnl_history": [],
        }


class SecurityRepository(_BaseRepository):
    def block_ip(self, ip: str, reason: str = "Suspicious Activity"):
        ip_text = str(ip or "").strip()
        if not ip_text:
            return
        with self._ctx():
            try:
                entry = BlockedIP.query.filter_by(ip_address=ip_text).first()
                if not entry:
                    entry = BlockedIP(ip_address=ip_text, reason=reason)
                    try:
                        entry.is_deleted = False
                        entry.deleted_at = None
                    except Exception:
                        pass
                    db.session.add(entry)
                else:
                    entry.reason = reason
                    try:
                        entry.is_deleted = False
                        entry.deleted_at = None
                    except Exception:
                        pass
                self._commit()
                log.info(f"IP Blocked: {ip_text}")
            except Exception as e:
                db.session.rollback()
                log.error(f"block_ip failed for {ip_text}: {e}")

    def is_ip_blocked(self, ip: str) -> bool:
        with self._ctx():
            try:
                return (
                    BlockedIP.query
                    .filter_by(ip_address=ip, is_deleted=False)
                    .first()
                    is not None
                )
            except Exception:
                # Backward compatibility for DBs without soft-delete columns.
                return BlockedIP.query.filter_by(ip_address=ip).first() is not None

    def get_trusted_devices(self):
        with self._ctx():
            return {d.ip_address: d.name for d in TrustedDevice.query.all()}

    def add_trusted_device(self, ip: str, name: str):
        ip_text = str(ip or "").strip()
        name_text = str(name or "").strip() or "trusted-device"
        if not ip_text:
            return
        with self._ctx():
            try:
                dev = TrustedDevice.query.filter_by(ip_address=ip_text).first()
                if not dev:
                    dev = TrustedDevice(ip_address=ip_text, name=name_text)
                    db.session.add(dev)
                else:
                    dev.name = name_text
                self._commit()
            except Exception as e:
                db.session.rollback()
                log.error(f"add_trusted_device failed for {ip_text}: {e}")

    def get_blocked_ips(self):
        with self._ctx():
            try:
                rows = (
                    BlockedIP.query
                    .filter_by(is_deleted=False)
                    .order_by(BlockedIP.blocked_at.desc())
                    .all()
                )
            except Exception:
                rows = BlockedIP.query.order_by(BlockedIP.blocked_at.desc()).all()
            return [{"ip_address": b.ip_address, "reason": b.reason} for b in rows]

    def unblock_ip(self, ip: str):
        ip_text = str(ip or "").strip()
        if not ip_text:
            return
        with self._ctx():
            try:
                b = BlockedIP.query.filter_by(ip_address=ip_text).first()
                if b:
                    try:
                        b.is_deleted = True
                        b.deleted_at = datetime.now(timezone.utc)
                    except Exception:
                        db.session.delete(b)
                    self._commit()
            except Exception as e:
                db.session.rollback()
                log.error(f"unblock_ip failed for {ip_text}: {e}")


class RuntimeSettingsRepository(_BaseRepository):
    def set_runtime_setting(self, key: str, value, scope: str = "trading", updated_by: str = "system"):
        key_norm = str(key or "").strip().lower()
        scope_norm = str(scope or "trading").strip().lower()
        if not key_norm:
            return False
        try:
            if isinstance(value, bool):
                value_type = "bool"
            elif isinstance(value, int):
                value_type = "int"
            elif isinstance(value, float):
                value_type = "float"
            elif isinstance(value, Decimal):
                value_type = "str"
                value = format(value, "f")
            elif isinstance(value, (dict, list)):
                value_type = "json"
            else:
                value_type = "str"
            value_raw = json.dumps(value) if value_type == "json" else str(value)
        except Exception:
            value_type = "str"
            value_raw = str(value)

        with self._ctx():
            try:
                row = RuntimeSetting.query.filter_by(scope=scope_norm, key=key_norm).first()
                if not row:
                    row = RuntimeSetting(scope=scope_norm, key=key_norm)
                    db.session.add(row)
                row.value = value_raw
                row.value_type = value_type
                row.updated_by = str(updated_by or "system")
                return self._commit()
            except Exception as e:
                db.session.rollback()
                log.error(f"set_runtime_setting failed: {e}")
                return False

    def get_runtime_settings(self, scope: str = "trading"):
        scope_norm = str(scope or "trading").strip().lower()
        out = {}
        with self._ctx():
            try:
                rows = RuntimeSetting.query.filter_by(scope=scope_norm).all()
                for row in rows:
                    raw = row.value
                    vtype = str(row.value_type or "str").lower()
                    parsed = raw
                    try:
                        if vtype == "bool":
                            parsed = str(raw).strip().lower() in {"1", "true", "yes", "on"}
                        elif vtype == "int":
                            parsed = int(raw)
                        elif vtype == "float":
                            parsed = float(raw)
                        elif vtype == "json":
                            parsed = json.loads(raw)
                    except Exception:
                        parsed = raw
                    out[row.key] = parsed
                return out
            except Exception as e:
                log.error(f"get_runtime_settings failed: {e}")
                return {}

