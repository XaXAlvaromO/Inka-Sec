from io import StringIO
import csv
import secrets
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Request, Response, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, func, or_, and_, case
from sqlalchemy.orm import Session
from app.db.session import get_db
from app.core.dependencies import client_ip, require_roles
from app.core.security import hash_password
from app.models.models import User, Area, AuditLog, Company
from app.repositories.user_repository import get_by_email, list_by_company, normalize_email
from app.services.admin_report_service import admin_report_summary
from app.services.dashboard_service import admin_dashboard
from app.services.audit_service import record_audit
from app.schemas.user import UserCreate, UserUpdate, user_row, ROLE_LABELS
from app.services.email_service import EmailDeliveryError, send_welcome_email, send_password_reset_email
from app.services.starter_content import seed_starter_content_if_empty
router=APIRouter(prefix="/admin",tags=["admin"])
# Exportar un CSV con 0 o 1 avances registrados no deja nada que analizar; se exige un mínimo.
MIN_PROGRESS_RECORDS_FOR_EXPORT = 2
AUDIT_ACTION_LABELS={"LOGIN_SUCCESS":"Inicio de sesión","LOGIN_SUCCESS_MFA":"Inicio de sesión con 2FA","LOGIN_FAILED":"Inicio de sesión fallido","MFA_FAILED":"Verificación 2FA fallida","USER_CREATED":"Usuario creado","USER_UPDATED":"Usuario actualizado","USER_DELETED":"Usuario eliminado","ROLE_CHANGED":"Rol actualizado","AREA_CREATED":"Área creada","COMPANY_DELETED":"Empresa eliminada","PASSWORD_CHANGED":"Contraseña actualizada","PASSWORD_CHANGE_FAILED":"Cambio de contraseña fallido","PASSWORD_RESET_BY_ADMIN":"Contraseña restablecida por un administrador","PASSWORD_RESET_BY_SUPERADMIN":"Contraseña restablecida por el superadministrador"}

class AreaCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=2, max_length=100)

def csv_text(value: str) -> str:
    # Evita inyección de fórmulas al abrir el CSV en Excel (los nombres los escribe un usuario).
    return "'"+value if value.startswith(("=","+","-","@","\t","\r","\n")) else value

def area_rows(db: Session, company_id: int):
    rows=db.execute(select(Area.id,Area.name,func.count(User.id),func.sum(case((User.role=="manager",1),else_=0))).outerjoin(User,and_(User.area_id==Area.id,User.company_id==company_id)).where(Area.company_id==company_id).group_by(Area.id,Area.name).order_by(Area.name)).all()
    return [{"id":area_id,"name":name,"users":users,"managers":managers or 0} for area_id,name,users,managers in rows]

def company_user(db: Session, user_id: int, admin: User) -> User:
    u=db.get(User,user_id)
    if not u or u.company_id!=admin.company_id: raise HTTPException(404,"Usuario no encontrado")
    return u

@router.get("/dashboard")
def dashboard(db:Session=Depends(get_db),user=Depends(require_roles("admin"))): return admin_dashboard(db,user)
@router.get("/users")
def users(db:Session=Depends(get_db),user=Depends(require_roles("admin"))):
    return [user_row(u) for u in list_by_company(db,user.company_id)]
@router.post("/users")
def create_user(payload:UserCreate,request:Request,db:Session=Depends(get_db),admin=Depends(require_roles("admin"))):
    email=normalize_email(payload.email)
    if get_by_email(db,email): raise HTTPException(409,"El correo ya existe")
    area_name=payload.area; area=db.scalar(select(Area).where(Area.company_id==admin.company_id,Area.name==area_name))
    if not area: area=Area(company_id=admin.company_id,name=area_name); db.add(area); db.commit(); db.refresh(area)
    role=payload.role
    temporary_password=secrets.token_urlsafe(15)
    u=User(company_id=admin.company_id,area_id=area.id,name=payload.name,email=email,password_hash=hash_password(temporary_password),role=role,is_active=True)
    db.add(u); db.commit(); db.refresh(u)
    # Nadie (ni el propio admin) ve esta contraseña: debe llegar sí o sí al correo de la persona.
    # Si el envío falla, no queda una cuenta sin nadie que conozca la contraseña: se revierte todo.
    try:
        send_welcome_email(email,name=u.name,role_label=ROLE_LABELS[role],temporary_password=temporary_password)
    except EmailDeliveryError:
        db.delete(u); db.commit()
        raise HTTPException(503,"No pudimos enviar la contraseña inicial a ese correo. Verifica el correo e intenta de nuevo.")
    starter=None
    if role=="manager":
        # Primer gestor de una empresa sin contenido propio todavía: le dejamos módulos y
        # retos de ejemplo ya publicados, para que no empiece de cero.
        company=db.get(Company,admin.company_id)
        starter=seed_starter_content_if_empty(db,company,u)
    details={"target_user_id":u.id,"role":role,"welcome_email_sent":True}
    if starter and (starter["modules"] or starter["challenges"]): details["starter_content"]=starter
    record_audit(db,action="USER_CREATED",result="success",user=admin,ip=client_ip(request),details=details)
    return {**user_row(u),"email_sent":True}
@router.patch("/users/{user_id}")
def update_user(user_id:int,payload:UserUpdate,request:Request,db:Session=Depends(get_db),admin=Depends(require_roles("admin"))):
    u=company_user(db,user_id,admin)
    # Un administrador no puede quitarse el rol ni desactivarse: dejaría la empresa sin administración.
    if u.id==admin.id and ((payload.role is not None and payload.role!=u.role) or payload.is_active is False):
        raise HTTPException(400,"No puedes cambiar tu propio rol ni desactivar tu cuenta")
    old_role=u.role
    if payload.role is not None:
        u.role=payload.role
    if payload.is_active is not None: u.is_active=payload.is_active
    db.commit(); record_audit(db,action="ROLE_CHANGED" if old_role!=u.role else "USER_UPDATED",result="success",user=admin,ip=client_ip(request),details={"target_user_id":u.id,"old_role":old_role,"new_role":u.role})
    return {"ok":True}
@router.delete("/users/{user_id}")
def delete_user(user_id:int,request:Request,db:Session=Depends(get_db),admin=Depends(require_roles("admin"))):
    u=company_user(db,user_id,admin)
    if u.id==admin.id: raise HTTPException(400,"No puedes eliminar tu propia cuenta")
    target=u.id; db.delete(u); db.commit(); record_audit(db,action="USER_DELETED",result="success",user=admin,ip=client_ip(request),details={"target_user_id":target}); return {"ok":True}

@router.post("/users/{user_id}/reset-password")
def reset_user_password(user_id:int,request:Request,db:Session=Depends(get_db),admin=Depends(require_roles("admin"))):
    """Para cuando un gestor o un trabajador olvida su contraseña: el administrador le genera
    una nueva (temporal), que solo llega por correo, igual que al crear la cuenta."""
    u=company_user(db,user_id,admin)
    if u.id==admin.id: raise HTTPException(400,"No puedes restablecer tu propia contraseña por aquí; usa cambiar contraseña")
    if u.role not in ("manager","worker"): raise HTTPException(400,"Solo puedes restablecer la contraseña de un gestor o un trabajador")
    temporary_password=secrets.token_urlsafe(15)
    # Se envía primero: si el correo falla, la contraseña de la persona no cambia (no se queda
    # con una contraseña nueva que nadie conoce).
    try:
        send_password_reset_email(u.email,name=u.name,role_label=ROLE_LABELS[u.role],temporary_password=temporary_password)
    except EmailDeliveryError:
        raise HTTPException(503,"No pudimos enviar la nueva contraseña a ese correo. Intenta de nuevo en unos minutos.")
    u.password_hash=hash_password(temporary_password); u.password_changed_at=None; u.failed_login_attempts=0; u.locked_until=None
    db.commit()
    record_audit(db,action="PASSWORD_RESET_BY_ADMIN",result="success",user=admin,ip=client_ip(request),details={"target_user_id":u.id})
    return {"ok":True,"email_sent":True}

@router.get("/areas")
def areas(db:Session=Depends(get_db),admin=Depends(require_roles("admin"))):
    return area_rows(db,admin.company_id)

@router.post("/areas",status_code=201)
def create_area(payload:AreaCreate,request:Request,db:Session=Depends(get_db),admin=Depends(require_roles("admin"))):
    name=payload.name
    existing=db.scalar(select(Area).where(Area.company_id==admin.company_id,func.lower(Area.name)==name.lower()))
    if existing: raise HTTPException(409,"El área ya existe")
    area=Area(company_id=admin.company_id,name=name)
    db.add(area); db.commit(); db.refresh(area)
    record_audit(db,action="AREA_CREATED",result="success",user=admin,ip=client_ip(request),details={"area_id":area.id,"name":name})
    return {"id":area.id,"name":area.name,"users":0,"managers":0}

@router.get("/audit")
def audit(limit:int=Query(20,ge=1,le=100),offset:int=Query(0,ge=0),q:str=Query("",max_length=100),db:Session=Depends(get_db),admin=Depends(require_roles("admin"))):
    rows=select(AuditLog,User.name).outerjoin(User,User.id==AuditLog.user_id).where(AuditLog.company_id==admin.company_id)
    count=select(func.count(AuditLog.id)).outerjoin(User,User.id==AuditLog.user_id).where(AuditLog.company_id==admin.company_id)
    if q.strip():
        pattern=f"%{q.strip()}%"
        matching_actions=[action for action,label in AUDIT_ACTION_LABELS.items() if q.strip().lower() in label.lower()]
        predicate=or_(AuditLog.action.ilike(pattern),AuditLog.action.in_(matching_actions),AuditLog.ip_address.ilike(pattern),User.name.ilike(pattern))
        rows=rows.where(predicate); count=count.where(predicate)
    total=db.scalar(count) or 0
    page=db.execute(rows.order_by(AuditLog.created_at.desc(),AuditLog.id.desc()).offset(offset).limit(limit)).all()
    return {"items":[{"id":a.id,"type":"danger" if a.result!="success" else "success","action":a.action,"actor":actor or "Usuario eliminado o desconocido","ip":a.ip_address,"time":a.created_at.isoformat()} for a,actor in page],"total":total,"limit":limit,"offset":offset}

@router.get("/reports/summary")
def report_summary(db:Session=Depends(get_db),admin=Depends(require_roles("admin"))):
    return admin_report_summary(db,admin.company_id)

def _percent_or(value, fallback: str) -> str:
    return f"{value}%" if value is not None else fallback

@router.get("/reports/export")
def export_report(db:Session=Depends(get_db),admin=Depends(require_roles("admin"))):
    report=admin_report_summary(db,admin.company_id)
    if report["progress_records"] < MIN_PROGRESS_RECORDS_FOR_EXPORT:
        raise HTTPException(status_code=409, detail=f"Se necesitan al menos {MIN_PROGRESS_RECORDS_FOR_EXPORT} avances de módulo registrados para exportar el reporte.")
    company=db.get(Company,admin.company_id)
    generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    sio=StringIO(); w=csv.writer(sio)
    w.writerow(["InkaSec — Reporte de seguridad y progreso de capacitación"])
    w.writerow(["Empresa",csv_text(company.name if company else "—")])
    w.writerow(["Generado por",csv_text(f"{admin.name} ({admin.email})")])
    w.writerow(["Generado el",generated_at])
    w.writerow(["Alcance","Toda la empresa (todas las áreas)"])
    w.writerow([])
    w.writerow(["Indicador","Valor"])
    w.writerow(["Usuarios registrados",report["total_users"]])
    w.writerow(["Usuarios activos",report["active_users"]])
    w.writerow(["Avance promedio registrado",_percent_or(report["average_progress"],"Sin registros")])
    w.writerow(["Módulos completados (100%)",report["completed_modules"]])
    w.writerow(["Áreas registradas",len(report["areas"])])
    w.writerow([])
    w.writerow(["Área","Usuarios","Usuarios activos","Avance promedio registrado","Módulos completados"])
    for area in report["areas"]:
        w.writerow([csv_text(area["name"]),area["users"],area["active_users"],_percent_or(area["average_progress"],"Sin registros"),area["completed_modules"]])
    w.writerow([])
    w.writerow(["Nota","El avance promedio considera únicamente módulos con progreso registrado; no representa el cumplimiento de todas las asignaciones."])
    filename=f"inkasec-reporte-{datetime.now(timezone.utc).strftime('%Y-%m-%d')}.csv"
    return Response(sio.getvalue(),media_type="text/csv",headers={"Content-Disposition":f"attachment; filename={filename}"})
