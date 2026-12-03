"""Lógica del superadministrador: alta de empresas y su primer administrador, vista de
todas las empresas, y gestión de cualquier usuario sin importar a qué empresa pertenezca.

Reglas que vienen del pedido de Vero:
- El superadministrador empieza una empresa creando su primer administrador; de ahí en
  adelante ese administrador gestiona su propio gestor y usuarios (sin cambios: ya existía).
- El superadministrador ve todas las empresas; un administrador normal solo ve la suya
  (eso ya lo garantiza company_id en app/api/routes/admin.py; aquí no se toca).
- La cuenta de superadministrador nunca se puede eliminar, desactivar ni degradar, ni
  siquiera por otro superadministrador o por sí misma.
- Si se elimina al único administrador de una empresa, esa empresa se queda sin nadie que
  la gestione ("flotando"): se elimina la empresa completa (áreas, módulos, retos y todos
  sus usuarios). Si la empresa todavía tiene otro administrador, solo se borra ese usuario.
"""
import re
import secrets
from sqlalchemy import select, func, case, delete, update
from sqlalchemy.orm import Session
from fastapi import HTTPException
from app.core.constants import PLATFORM_COMPANY_SLUG
from app.core.security import hash_password
from app.models.challenge import Challenge, ChallengeAttempt
from app.models.models import (
    Area, Assignment, AuditLog, AuthChallenge, Certificate, CombResponse,
    Company, LearningModule, ModuleProgress, Notification, Reflection, User,
)
from app.repositories.user_repository import get_by_email, list_by_company, normalize_email
from app.schemas.user import ROLE_LABELS, user_row
from app.services.audit_service import record_audit
from app.services.email_service import EmailDeliveryError, send_welcome_email, send_password_reset_email

SLUG_MAX_LENGTH = 80


def _slugify(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return (base or "empresa")[:SLUG_MAX_LENGTH]


def _unique_slug(db: Session, name: str) -> str:
    base = _slugify(name)
    slug, suffix = base, 2
    while db.scalar(select(Company).where(Company.slug == slug)):
        slug = f"{base}-{suffix}"[:SLUG_MAX_LENGTH]
        suffix += 1
    return slug


def list_companies(db: Session) -> list[dict]:
    """Todas las empresas cliente (la empresa interna de la plataforma no se lista: no es
    una empresa que el superadministrador deba "gestionar", es donde vive su propia cuenta)."""
    rows = db.execute(
        select(
            Company.id, Company.name, Company.slug, Company.created_at,
            func.count(User.id),
            func.sum(case((User.role == "admin", 1), else_=0)),
        )
        .outerjoin(User, User.company_id == Company.id)
        .where(Company.slug != PLATFORM_COMPANY_SLUG)
        .group_by(Company.id, Company.name, Company.slug, Company.created_at)
        .order_by(Company.name)
    ).all()
    return [
        {"id": cid, "name": name, "slug": slug, "created_at": created.isoformat(), "users": total or 0, "admins": admins or 0}
        for cid, name, slug, created, total, admins in rows
    ]


def create_company(db: Session, *, actor: User, company_name: str, admin_name: str, admin_email: str, ip: str | None) -> dict:
    email = normalize_email(admin_email)
    if get_by_email(db, email):
        raise HTTPException(409, "El correo ya existe")
    if db.scalar(select(Company).where(func.lower(Company.name) == company_name.strip().lower())):
        raise HTTPException(409, "Ya existe una empresa con ese nombre")
    company = Company(name=company_name.strip(), slug=_unique_slug(db, company_name))
    db.add(company)
    db.commit()
    db.refresh(company)
    # Sin área todavía: el propio administrador crea sus áreas al entrar (como ya podía hacer).
    temporary_password = secrets.token_urlsafe(15)
    admin = User(company_id=company.id, area_id=None, name=admin_name.strip(), email=email, password_hash=hash_password(temporary_password), role="admin", is_active=True)
    db.add(admin)
    db.commit()
    db.refresh(admin)
    # Nadie ve esta contraseña: debe llegar sí o sí al correo del administrador. Si el envío
    # falla, no queda una empresa sin nadie que conozca la contraseña de su único administrador:
    # se revierte la empresa completa (no solo la cuenta) para no dejarla a medio crear.
    try:
        send_welcome_email(email, name=admin.name, role_label=ROLE_LABELS["admin"], temporary_password=temporary_password)
    except EmailDeliveryError:
        db.delete(admin)
        db.delete(company)
        db.commit()
        raise HTTPException(503, "No pudimos enviar la contraseña inicial a ese correo. Verifica el correo e intenta de nuevo.")
    record_audit(db, action="COMPANY_CREATED", result="success", user=actor, ip=ip, company_id=company.id,
                 details={"company_id": company.id, "company_name": company.name, "admin_user_id": admin.id, "welcome_email_sent": True})
    return {"company": {"id": company.id, "name": company.name, "slug": company.slug}, **user_row(admin), "email_sent": True}


def _client_company_or_404(db: Session, company_id: int) -> Company:
    company = db.get(Company, company_id)
    if not company or company.slug == PLATFORM_COMPANY_SLUG:
        raise HTTPException(404, "Empresa no encontrada")
    return company


def list_company_users(db: Session, company_id: int) -> list[dict]:
    _client_company_or_404(db, company_id)
    return [user_row(u) for u in list_by_company(db, company_id)]


def _any_user_or_404(db: Session, user_id: int) -> User:
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(404, "Usuario no encontrado")
    return u


def _ensure_not_superadmin(u: User):
    # Protege a cualquier cuenta de superadministrador, no solo a la del que llama: así
    # ni siquiera otro superadministrador futuro podría eliminar o degradar a este.
    if u.role == "superadmin":
        raise HTTPException(403, "La cuenta de superadministrador no se puede modificar ni eliminar")


def update_any_user(db: Session, *, actor: User, user_id: int, payload, ip: str | None) -> dict:
    u = _any_user_or_404(db, user_id)
    _ensure_not_superadmin(u)
    if u.id == actor.id:
        raise HTTPException(400, "No puedes cambiar tu propio rol ni desactivar tu cuenta")
    old_role = u.role
    if payload.role is not None:
        u.role = payload.role
    if payload.is_active is not None:
        u.is_active = payload.is_active
    db.commit()
    record_audit(db, action="ROLE_CHANGED" if old_role != u.role else "USER_UPDATED", result="success", user=actor, ip=ip, company_id=u.company_id,
                 details={"target_user_id": u.id, "old_role": old_role, "new_role": u.role, "by_superadmin": True})
    return {"ok": True}


def reset_admin_password(db: Session, *, actor: User, user_id: int, ip: str | None) -> dict:
    """Para cuando un administrador olvida su contraseña: el superadministrador le genera una
    nueva (temporal), que solo llega por correo, igual que al crear la cuenta."""
    u = _any_user_or_404(db, user_id)
    _ensure_not_superadmin(u)
    if u.id == actor.id:
        raise HTTPException(400, "No puedes restablecer tu propia contraseña por aquí")
    if u.role != "admin":
        raise HTTPException(400, "Solo puedes restablecer la contraseña de un administrador")
    temporary_password = secrets.token_urlsafe(15)
    # Se envía primero: si el correo falla, la contraseña del administrador no cambia.
    try:
        send_password_reset_email(u.email, name=u.name, role_label=ROLE_LABELS["admin"], temporary_password=temporary_password)
    except EmailDeliveryError:
        raise HTTPException(503, "No pudimos enviar la nueva contraseña a ese correo. Intenta de nuevo en unos minutos.")
    u.password_hash = hash_password(temporary_password)
    u.password_changed_at = None
    u.failed_login_attempts = 0
    u.locked_until = None
    db.commit()
    record_audit(db, action="PASSWORD_RESET_BY_SUPERADMIN", result="success", user=actor, ip=ip, company_id=u.company_id,
                 details={"target_user_id": u.id, "by_superadmin": True})
    return {"ok": True, "email_sent": True}


def _delete_company_cascade(db: Session, *, company_id: int) -> dict:
    """Borra una empresa completa y todo lo que depende de ella: áreas, módulos, retos y
    cada uno de sus usuarios, junto con el progreso/certificados/notificaciones de esos
    usuarios. No se hace con un solo `db.delete(company)`: las pruebas corren sobre SQLite,
    que no aplica ON DELETE CASCADE aunque el modelo lo declare, así que cada tabla se borra
    explícitamente aquí (y así el comportamiento es el mismo en SQLite y en Postgres).
    Los registros de auditoría no se borran (quedan como historial), pero pierden la
    referencia a la empresa y a los usuarios borrados.
    """
    user_ids = list(db.scalars(select(User.id).where(User.company_id == company_id)))
    module_ids = list(db.scalars(select(LearningModule.id).where(LearningModule.company_id == company_id)))
    challenge_ids = list(db.scalars(select(Challenge.id).where(Challenge.company_id == company_id)))

    db.execute(delete(ChallengeAttempt).where(
        ChallengeAttempt.user_id.in_(user_ids) | ChallengeAttempt.challenge_id.in_(challenge_ids)))
    db.execute(delete(Assignment).where(
        Assignment.user_id.in_(user_ids) | Assignment.module_id.in_(module_ids) | Assignment.challenge_id.in_(challenge_ids)))
    db.execute(delete(ModuleProgress).where(ModuleProgress.user_id.in_(user_ids) | ModuleProgress.module_id.in_(module_ids)))
    db.execute(delete(CombResponse).where(CombResponse.user_id.in_(user_ids) | CombResponse.module_id.in_(module_ids)))
    db.execute(delete(Reflection).where(Reflection.user_id.in_(user_ids) | Reflection.module_id.in_(module_ids)))
    db.execute(delete(Notification).where(Notification.user_id.in_(user_ids)))
    db.execute(delete(AuthChallenge).where(AuthChallenge.user_id.in_(user_ids)))
    db.execute(delete(Certificate).where(Certificate.company_id == company_id))
    db.execute(update(AuditLog).where(AuditLog.company_id == company_id).values(company_id=None))
    if user_ids:
        db.execute(update(AuditLog).where(AuditLog.user_id.in_(user_ids)).values(user_id=None))
    db.execute(delete(Challenge).where(Challenge.company_id == company_id))
    db.execute(delete(LearningModule).where(LearningModule.company_id == company_id))
    db.execute(delete(User).where(User.company_id == company_id))
    db.execute(delete(Area).where(Area.company_id == company_id))
    db.execute(delete(Company).where(Company.id == company_id))
    return {"deleted_users": len(user_ids), "deleted_modules": len(module_ids), "deleted_challenges": len(challenge_ids)}


def delete_any_user(db: Session, *, actor: User, user_id: int, ip: str | None) -> dict:
    u = _any_user_or_404(db, user_id)
    _ensure_not_superadmin(u)
    if u.id == actor.id:
        raise HTTPException(400, "No puedes eliminar tu propia cuenta")
    target_company_id, target_user_id = u.company_id, u.id

    if u.role == "admin":
        remaining_admins = db.scalar(
            select(func.count(User.id)).where(User.company_id == target_company_id, User.role == "admin", User.id != target_user_id)
        ) or 0
        if remaining_admins == 0:
            # Sin ningún administrador, la empresa queda flotando (nadie puede gestionarla):
            # se elimina la empresa completa, no solo esta cuenta.
            company = db.get(Company, target_company_id)
            company_name = company.name if company else None
            counts = _delete_company_cascade(db, company_id=target_company_id)
            db.commit()
            record_audit(db, action="COMPANY_DELETED", result="success", user=actor, ip=ip, company_id=None,
                         details={"company_id": target_company_id, "company_name": company_name,
                                  "deleted_admin_user_id": target_user_id, "reason": "last_admin_deleted", **counts})
            return {"ok": True, "company_deleted": True}

    db.delete(u)
    db.commit()
    record_audit(db, action="USER_DELETED", result="success", user=actor, ip=ip, company_id=target_company_id,
                 details={"target_user_id": target_user_id, "by_superadmin": True})
    return {"ok": True, "company_deleted": False}
