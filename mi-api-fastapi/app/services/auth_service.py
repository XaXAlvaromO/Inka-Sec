import secrets
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from uuid import uuid4
from sqlalchemy import and_, select, update
from sqlalchemy.orm import Session
from fastapi import HTTPException, status
from app.models.models import User, AuthChallenge
from app.core.security import hash_password, verify_password, create_access_token, new_email_code, hash_email_code, verify_email_code
from app.services.audit_service import record_audit
from app.services.email_service import EmailDeliveryError, mask_email, send_login_code
from app.repositories.user_repository import get_by_email, normalize_email

LOCK_MINUTES = 15
MAX_FAILED_ATTEMPTS = 3
CHALLENGE_MINUTES = 5
ROLES_WITH_2FA = {"admin", "manager", "superadmin"}
# Pedido de Vero: administrador, gestor y trabajador cambian su contraseña al primer ingreso
# (password_changed_at en None) y luego cada 90 días. El superadministrador queda fuera: su
# cuenta no la crea esta API con una contraseña temporal, sino app/bootstrap_admin.py.
ROLES_WITH_PASSWORD_POLICY = {"admin", "manager", "worker"}
PASSWORD_ROTATION_DAYS = 90

def _normalize_dt(value):
    if value is None: return None
    if value.tzinfo is None: return value.replace(tzinfo=timezone.utc)
    return value

@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return hash_password(secrets.token_urlsafe(16))

def _is_locked(user: User, now: datetime) -> bool:
    locked_until = _normalize_dt(user.locked_until)
    return bool(locked_until and locked_until > now)

def _register_failure(db: Session, user: User, now: datetime):
    """Contraseña o código 2FA incorrecto: suma al mismo contador y bloquea al llegar al límite."""
    user.failed_login_attempts += 1
    if user.failed_login_attempts >= MAX_FAILED_ATTEMPTS:
        user.locked_until = now + timedelta(minutes=LOCK_MINUTES)
        user.failed_login_attempts = 0
    db.commit()

def _clear_failures(user: User):
    user.failed_login_attempts = 0
    user.locked_until = None

def login(db: Session, *, email: str, password: str, ip: str | None, user_agent: str | None):
    user = get_by_email(db, email)
    now = datetime.now(timezone.utc)
    if not user:
        # El mensaje ahora sí distingue este caso (pedido explícito, documentado en el informe
        # como una reducción deliberada de la protección contra enumeración de usuarios). Se
        # sigue calculando un hash de relleno para no regalar además la pista de la velocidad.
        verify_password(password, _dummy_hash())
        record_audit(db, action="LOGIN_FAILED", result="denied", ip=ip, user_agent=user_agent, details={"email": normalize_email(email), "reason": "unknown_email"})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Usuario no encontrado")
    if _is_locked(user, now):
        raise HTTPException(status_code=423, detail="Cuenta bloqueada temporalmente")
    if not verify_password(password, user.password_hash):
        _register_failure(db, user, now)
        record_audit(db, action="LOGIN_FAILED", result="denied", user=user, ip=ip, user_agent=user_agent)
        raise HTTPException(status_code=401, detail="Credenciales inválidas")
    if not user.is_active:
        # Solo se informa a quien ya conoce la contraseña.
        record_audit(db, action="LOGIN_FAILED", result="denied", user=user, ip=ip, user_agent=user_agent, details={"reason":"inactive"})
        raise HTTPException(status_code=403, detail="Cuenta desactivada")
    if user.role in ROLES_WITH_2FA:
        # El contador de fallos no se limpia aquí, sino al superar el 2FA. Si no, volver
        # a iniciar sesión daría intentos ilimitados para adivinar el código.
        challenge_id = uuid4().hex
        code = new_email_code()
        db.add(AuthChallenge(challenge_id=challenge_id, user_id=user.id, expires_at=now + timedelta(minutes=CHALLENGE_MINUTES),
                             code_hash=hash_email_code(challenge_id, code)))
        try:
            send_login_code(user.email, code)
        except EmailDeliveryError:
            # Sin correo no hay segundo factor: no se deja un desafío que nadie puede usar.
            db.rollback()
            raise HTTPException(status_code=503, detail="No pudimos enviar el código a tu correo. Intenta de nuevo en unos minutos.")
        db.commit()
        return {"requires_2fa": True, "challenge_id": challenge_id, "email_hint": mask_email(user.email)}, None
    _clear_failures(user)
    db.commit()
    token = create_access_token(user_id=user.id, role=user.role, company_id=user.company_id)
    record_audit(db, action="LOGIN_SUCCESS", result="success", user=user, ip=ip, user_agent=user_agent)
    return {"requires_2fa": False, "user": public_user(db, user)}, token

def _burn(db: Session, challenge: AuthChallenge, now: datetime) -> bool:
    """Marca el desafío como usado de forma atómica. False si otra petición ya lo usó."""
    result = db.execute(update(AuthChallenge).where(AuthChallenge.id == challenge.id, AuthChallenge.used_at.is_(None)).values(used_at=now))
    db.commit()
    return result.rowcount == 1

def verify_second_factor(db: Session, *, challenge_id: str, code: str, ip: str | None, user_agent: str | None):
    now = datetime.now(timezone.utc)
    invalid = HTTPException(status_code=401, detail="Desafío 2FA inválido o expirado")
    challenge = db.scalar(select(AuthChallenge).where(AuthChallenge.challenge_id == challenge_id))
    if not challenge or challenge.used_at is not None or _normalize_dt(challenge.expires_at) < now:
        raise invalid
    user = db.get(User, challenge.user_id)
    if not user or not user.is_active:
        _burn(db, challenge, now)
        raise invalid
    if _is_locked(user, now):
        _burn(db, challenge, now)
        raise HTTPException(status_code=423, detail="Cuenta bloqueada temporalmente")
    if not verify_email_code(challenge.challenge_id, code, challenge.code_hash):
        _register_failure(db, user, now)
        if _is_locked(user, now):
            _burn(db, challenge, now)
        record_audit(db, action="MFA_FAILED", result="denied", user=user, ip=ip, user_agent=user_agent)
        raise HTTPException(status_code=401, detail="Código 2FA inválido")
    if not _burn(db, challenge, now):
        raise invalid
    _clear_failures(user)
    db.commit()
    token = create_access_token(user_id=user.id, role=user.role, company_id=user.company_id)
    record_audit(db, action="LOGIN_SUCCESS_MFA", result="success", user=user, ip=ip, user_agent=user_agent)
    return {"user": public_user(db, user)}, token

def password_needs_change(user: User, now: datetime | None = None) -> bool:
    """True si debe cambiar su contraseña antes de seguir: nunca la cambió (sigue con la
    temporal que se le entregó) o ya pasaron 90 días desde el último cambio."""
    if user.role not in ROLES_WITH_PASSWORD_POLICY:
        return False
    changed_at = _normalize_dt(user.password_changed_at)
    if changed_at is None:
        return True
    now = now or datetime.now(timezone.utc)
    return now - changed_at >= timedelta(days=PASSWORD_ROTATION_DAYS)


def password_reset_contacts(db: Session, user: User) -> list[dict]:
    """A quién debe escribirle esta persona si olvida su contraseña, para que sepa a quién
    pedirle que se la restablezca (ver reset-password en app/api/routes/admin.py y
    app/api/routes/superadmin.py). Un gestor o trabajador ve a los administradores activos de
    su propia empresa; un administrador ve a los superadministradores activos de la plataforma.
    El superadministrador no tiene a quién pedírselo (su contraseña se define en el servidor)."""
    if user.role in ("worker", "manager"):
        condition = and_(User.role == "admin", User.company_id == user.company_id, User.is_active.is_(True))
    elif user.role == "admin":
        condition = and_(User.role == "superadmin", User.is_active.is_(True))
    else:
        return []
    rows = db.execute(select(User.name, User.email).where(condition).order_by(User.name)).all()
    return [{"name": name, "email": email} for name, email in rows]


def public_user(db: Session, user: User) -> dict:
    return {"id":user.id,"name":user.name,"email":user.email,"role":user.role,"area":user.area.name if user.area else None,"company_id":user.company_id,"must_change_password":password_needs_change(user),"password_reset_contacts":password_reset_contacts(db, user)}


def change_password(db: Session, *, user: User, current_password: str, new_password: str, ip: str | None, user_agent: str | None) -> dict:
    """Cambio de contraseña por la propia persona: al primer ingreso (contraseña temporal) o
    cada 90 días. Exige la contraseña actual para evitar que alguien con la sesión abierta
    (pero sin la contraseña) se adueñe de la cuenta cambiándola."""
    if not verify_password(current_password, user.password_hash):
        record_audit(db, action="PASSWORD_CHANGE_FAILED", result="denied", user=user, ip=ip, user_agent=user_agent)
        raise HTTPException(status_code=401, detail="La contraseña actual no es correcta")
    if verify_password(new_password, user.password_hash):
        raise HTTPException(status_code=400, detail="La nueva contraseña debe ser distinta a la actual")
    user.password_hash = hash_password(new_password)
    user.password_changed_at = datetime.now(timezone.utc)
    _clear_failures(user)
    db.commit()
    record_audit(db, action="PASSWORD_CHANGED", result="success", user=user, ip=ip, user_agent=user_agent)
    return public_user(db, user)
